import hashlib
import json
import math
import os
import traceback
import random
import re
import shutil
import subprocess
from io import BytesIO
from pathlib import Path

import requests
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from caption_generator import compute_fingerprint, generate_caption_data
from story_data import get_story_files

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
MUSIC_DIR = BASE_DIR / "assets" / "music"
FONTS_DIR = BASE_DIR / "fonts"
MAPS_CACHE_DIR = BASE_DIR / "assets" / "maps"
TIMELINES_CACHE_DIR = BASE_DIR / "assets" / "timelines"

SHORTS_WIDTH = 1080
SHORTS_HEIGHT = 1920

DOCUMENTARY_WIDTH = 1920
DOCUMENTARY_HEIGHT = 1080

FPS = 30

BASE_TRANSITION = 0.75
MUSIC_VOLUME = 0.11

# 0.92 slows narration ~8% so pacing is calm and clear while keeping voiceover/captions in sync.
DEFAULT_PACE_FACTOR = 0.92

VIDEO_CRF = 18
VIDEO_PRESET = "medium"

MAX_VIDEOS_PER_RUN = 1

CAPTION_FORMAT_MARKER = "; ColdCaseCaptionFormat: steady-karaoke-v8"

MUSIC_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi"}

CARTO_TILE_SIZE = 256
CARTO_SUBDOMAINS = ("a", "b", "c", "d")
CARTO_MAX_TILES = 64

# ---------------------------------------------------------------------------
# Long-form (16:9) layout.  Every value was measured from the approved
# reference frame and is expressed for a 1920x1080 canvas.
# ---------------------------------------------------------------------------
# Main visual: opaque media_path photos fill the whole frame ("cover" fit).
# If a photo's shape is further than this from 16:9 it is letter-boxed on a
# blurred copy of itself instead of being cropped hard.
LANDSCAPE_FULL_BLEED_TOLERANCE = 0.35

# Map card (top-right, vertically centred).
LANDSCAPE_MAP_CENTER = (0.7896, 0.500)          # card centre, fraction of frame
LANDSCAPE_MAP_SIZE = 0.563                     # card height, fraction of frame height
LANDSCAPE_MAP_BORDER = 7                       # cream frame width in px @1080p
LANDSCAPE_MAP_BORDER_COLOR = (244, 242, 230)
LANDSCAPE_MAP_CARD_REF_PX = 608                # card side in px @1080p (pin sizing)
LANDSCAPE_MAP_WINDOW_PX = 3 * CARTO_TILE_SIZE - 32   # map area shown in the card, in tile px
MAP_PIN_COLOR = (50, 62, 69)

# Captions (bottom-left, two lines, plain white).
LANDSCAPE_CAPTION_LEFT = 194                   # left edge of the text
LANDSCAPE_CAPTION_WIDTH = 840                  # wrap width of the text block
LANDSCAPE_CAPTION_BOTTOM = 102                 # gap under the last line
LANDSCAPE_CAPTION_FONT_SIZE = 60               # ASS size (Lato em ~ 50px)
LANDSCAPE_CAPTION_LINE_STEP = 61               # line pitch in px
LANDSCAPE_CAPTION_MAX_LINES = 2
LANDSCAPE_CAPTION_OUTLINE = 1.2
LANDSCAPE_CAPTION_SHADOW = 2
# The reference shows plain white text.  Set to True to bring back the
# coloured karaoke highlight (style["highlight_color"]) on long videos.
LANDSCAPE_KARAOKE_HIGHLIGHT = False

# ---------------------------------------------------------------------------
# Portrait Shorts (9:16) layout.  Long-form (16:9) does not use these values.
# ---------------------------------------------------------------------------
# media_path cutouts (real photos / PNG cutouts) are scaled UP or DOWN so their
# width is always this share of the frame: 0.80 => 10% free space on the left
# and 10% on the right, whatever the source resolution is.
SHORTS_CUTOUT_WIDTH_RATIO = 0.80
# Tall images would run off the frame at 80% width, so they are limited by height.
SHORTS_CUTOUT_MAX_HEIGHT_RATIO = 0.86
# True  : the AI background drifts (zoom/pan) while the cutout stays put, so the
#         10% side margins are exact on every frame (same as map and timeline).
# False : old behaviour, the cutout is baked into the background and drifts with
#         it (its margins then swing between ~5% and ~10%).
SHORTS_CUTOUT_STATIC = True

# Timeline card: 5% free space on the left and on the right.
SHORTS_TIMELINE_WIDTH_RATIO = 0.90

# Captions: big and bold.  Bangers ships no bold face, so libass fakes the weight.
# These win over whatever an older captions.json says, so no --force is needed.
SHORTS_CAPTION_BOLD = True
SHORTS_CAPTION_FONT_SIZE = 180           # ASS size; never rendered smaller than this
SHORTS_CAPTION_SCALE_Y = 100             # 100 = natural glyph height (85 looked squashed)
SHORTS_CAPTION_OUTLINE = 10
SHORTS_CAPTION_SHADOW = 5
SHORTS_CAPTION_LINE_FACTOR = 0.95        # line pitch = font size * this
SHORTS_CAPTION_SIDE_MARGIN = 0.05        # a caption line never goes closer than 5% to a side


def get_video_dimensions(data):
    aspect_ratio = str(data.get("aspect_ratio", "9:16")).strip()
    if aspect_ratio == "16:9":
        return DOCUMENTARY_WIDTH, DOCUMENTARY_HEIGHT
    return SHORTS_WIDTH, SHORTS_HEIGHT


def get_pace_factor(data):
    raw = data.get("pace_factor", DEFAULT_PACE_FACTOR)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = DEFAULT_PACE_FACTOR
    return max(0.75, min(1.15, val))


def build_atempo_filter(pace_factor):
    if abs(pace_factor - 1.0) < 1e-4:
        return None
    return f"atempo={pace_factor:.4f}"


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    temp_path = path.with_suffix(".tmp")
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    temp_path.replace(path)


def is_already_done(data, final_path):
    if data.get("uploaded") is True:
        return True
    if data.get("video_generated") is True and final_path.exists() and final_path.stat().st_size > 0:
        return True
    return False


def run_command(command):
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-5000:])
    return result


def get_audio_duration(audio_path):
    result = run_command([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=duration", "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ])
    try:
        duration = float(result.stdout.strip())
    except (ValueError, TypeError):
        result = run_command([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
        ])
        duration = float(result.stdout.strip())
    if duration <= 0:
        raise RuntimeError("Voiceover has an invalid duration.")
    return duration


def get_video_duration(video_path):
    result = run_command([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(video_path),
    ])
    return float(result.stdout.strip())


def has_audio_stream(video_path):
    result = run_command([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(video_path),
    ])
    return "audio" in result.stdout.lower()


def get_music_files():
    if not MUSIC_DIR.exists():
        return []
    return [
        path for path in MUSIC_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in MUSIC_EXTENSIONS
    ]


def load_pil_font(size):
    candidates = [
        FONTS_DIR / "Montserrat-Bold.ttf",
        FONTS_DIR / "Lato-Bold.ttf",
        FONTS_DIR / "dejavu-sans-bold.ttf",
    ]
    if FONTS_DIR.exists():
        candidates.extend(sorted(FONTS_DIR.glob("*.ttf")))
    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def resolve_media_path(raw_path):
    if not raw_path:
        return None
    p = Path(str(raw_path))
    if p.is_absolute():
        return p if p.exists() else None
    for candidate in (BASE_DIR / p, Path.cwd() / p):
        if candidate.exists():
            return candidate
    return None


def normalize_scene_media_paths(scene):
    raw = scene.get("media_path")
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    resolved = []
    for item in items:
        path = resolve_media_path(item)
        if path and path.stat().st_size > 0:
            resolved.append(path)
    return resolved


def get_fallback_scene_image(scene, story_output):
    scene_id = scene.get("scene_id")
    if scene_id is None:
        raise ValueError("A scene is missing its scene_id.")
    image_path = story_output / f"scene_{int(scene_id):02d}.jpg"
    if not image_path.exists() or image_path.stat().st_size == 0:
        raise FileNotFoundError(f"Scene fallback image is missing: {image_path}")
    return image_path


def fit_image_with_blur_bg(img_path, target_w, target_h):
    im = Image.open(img_path).convert("RGB")
    bg = im.resize((target_w, target_h), Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(radius=24))
    bg = Image.blend(bg, Image.new("RGB", (target_w, target_h), (12, 14, 18)), 0.55)

    scale = min(target_w / im.width, target_h / im.height)
    fg_w = max(1, int(im.width * scale))
    fg_h = max(1, int(im.height * scale))
    fg = im.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

    bg.paste(fg, ((target_w - fg_w) // 2, (target_h - fg_h) // 2))
    return bg


def fit_image_cover(img_path, target_w, target_h, tolerance=LANDSCAPE_FULL_BLEED_TOLERANCE):
    """
    Fill the whole frame with the image (centre crop, no blur, no bars).
    Images whose shape is far from the frame fall back to the blurred
    letter-box so nothing important is cropped away.
    """
    im = Image.open(img_path).convert("RGB")
    shape_ratio = (im.width / im.height) / (target_w / target_h)
    if abs(shape_ratio - 1.0) > tolerance:
        return fit_image_with_blur_bg(img_path, target_w, target_h)

    scale = max(target_w / im.width, target_h / im.height)
    new_w = max(target_w, int(math.ceil(im.width * scale)))
    new_h = max(target_h, int(math.ceil(im.height * scale)))
    im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return im.crop((left, top, left + target_w, top + target_h))


def _image_has_transparency(im, min_fraction=0.01):
    """True when a meaningful part of the image is see-through (a real cutout)."""
    if im.mode in ("RGBA", "LA"):
        alpha = im.getchannel("A")
    elif im.mode == "P" and "transparency" in im.info:
        alpha = im.convert("RGBA").getchannel("A")
    else:
        return False
    hist = alpha.histogram()
    see_through = sum(hist[:250])
    return see_through / float(max(1, im.width * im.height)) >= min_fraction


def render_cutout_layer(cutout_paths, target_w, target_h, overlay_cfg=None):
    """
    Draw every media_path image onto a transparent, frame-sized RGBA layer.

    Portrait Shorts: each image is scaled so it is SHORTS_CUTOUT_WIDTH_RATIO of
    the frame wide (10% free space left and right), whether the source is tiny or
    huge, and limited by SHORTS_CUTOUT_MAX_HEIGHT_RATIO when it is very tall.
    """
    overlay_cfg = overlay_cfg if isinstance(overlay_cfg, dict) else {}
    layer = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))

    x_anchor = float(overlay_cfg.get("x", 0.50))
    y_anchor = float(overlay_cfg.get("y", 0.50))
    x_anchor = max(0.0, min(1.0, x_anchor))
    y_anchor = max(0.0, min(1.0, y_anchor))

    portrait = target_h > target_w
    default_max_w = SHORTS_CUTOUT_WIDTH_RATIO if portrait else (0.46 if target_w > target_h else 0.76)
    default_max_h = SHORTS_CUTOUT_MAX_HEIGHT_RATIO if portrait else 0.84
    max_w_ratio = float(
        overlay_cfg.get("max_width_ratio", default_max_w)
    )
    max_h_ratio = float(overlay_cfg.get("max_height_ratio", default_max_h))
    max_w_ratio = max(0.05, min(1.0, max_w_ratio))
    max_h_ratio = max(0.05, min(1.0, max_h_ratio))

    max_w = int(target_w * max_w_ratio)
    max_h = int(target_h * max_h_ratio)

    # Each media_path image is composited as a foreground layer.
    for index, cutout_path in enumerate(cutout_paths):
        try:
            cutout = Image.open(cutout_path).convert("RGBA")
        except Exception as exc:
            print(f"[MEDIA WARNING] Could not open cutout {cutout_path}: {exc}")
            continue

        if cutout.width <= 0 or cutout.height <= 0:
            continue

        if portrait:
            # Trim empty transparent borders so the visible subject, not the
            # canvas around it, gets the 80% width.
            solid_box = cutout.getchannel("A").point(
                lambda v: 255 if v > 8 else 0
            ).getbbox()
            if solid_box and solid_box != (0, 0, cutout.width, cutout.height):
                cutout = cutout.crop(solid_box)

        scale = min(max_w / cutout.width, max_h / cutout.height)
        if not portrait:
            # Long-form keeps the old behaviour: never enlarge a cutout.
            scale = min(scale, 1.0)
        new_w = max(1, int(cutout.width * scale))
        new_h = max(1, int(cutout.height * scale))
        cutout = cutout.resize(
            (new_w, new_h), Image.Resampling.LANCZOS
        )

        # Optional per-image placement list, otherwise use the common anchor.
        positions = overlay_cfg.get("positions")
        if isinstance(positions, list) and index < len(positions):
            pos = positions[index] if isinstance(positions[index], dict) else {}
            px_anchor = max(0.0, min(1.0, float(pos.get("x", x_anchor))))
            py_anchor = max(0.0, min(1.0, float(pos.get("y", y_anchor))))
        else:
            px_anchor, py_anchor = x_anchor, y_anchor

        px = int(target_w * px_anchor - new_w / 2)
        py = int(target_h * py_anchor - new_h / 2)

        # Paste on a blank full-size sheet first: clips safely when an anchor puts
        # part of the cutout outside the frame, then blend it onto the layer.
        sheet = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
        sheet.paste(cutout, (px, py))
        layer = Image.alpha_composite(layer, sheet)

    return layer


def compose_scene_background_with_cutouts(
    background_path,
    cutout_paths,
    target_w,
    target_h,
    scene=None,
):
    """
    Build the scene as two layers:
      1. AI-generated scene image as the background.
      2. Transparent media_path image(s) as foreground cutouts.

    PNG/WebP alpha is preserved. By default, cutouts are centred horizontally and vertically.

    Portrait Shorts (9:16): the background is ALWAYS the AI scene image and every
    media_path image is a foreground cutout.  Each cutout is scaled (up or down)
    so it is SHORTS_CUTOUT_WIDTH_RATIO of the frame wide, i.e. 10% free space on
    the left and right, whatever its source resolution.  Transparent padding of
    PNG cutouts is trimmed first so the visible subject gets that width.

    Long-form (16:9) videos: an opaque media_path photo is the main visual and
    fills the whole frame (see LANDSCAPE_FULL_BLEED_TOLERANCE).  Media with real
    transparency is still composited as a floating cutout.  Setting
    scene["media_overlay"] keeps the manual placement described below.

    Optional scene["media_overlay"] settings:
      {"x": 0.50, "y": 0.50, "max_width_ratio": 0.42,
       "max_height_ratio": 0.84}
    x/y specify the cutout centre as normalized canvas coordinates (0.0 to 1.0).
    """
    scene = scene or {}
    overlay_cfg = scene.get("media_overlay") or {}
    if not isinstance(overlay_cfg, dict):
        overlay_cfg = {}

    background = None

    # Long-form: opaque photos become the full-frame visual.
    if target_w > target_h and not overlay_cfg and cutout_paths:
        photo_paths, alpha_paths = [], []
        for path in cutout_paths:
            try:
                with Image.open(path) as probe:
                    has_alpha = _image_has_transparency(probe)
            except Exception as exc:
                print(f"[MEDIA WARNING] Could not open media {path}: {exc}")
                continue
            (alpha_paths if has_alpha else photo_paths).append(path)

        if photo_paths:
            if len(photo_paths) == 1:
                background = fit_image_cover(
                    photo_paths[0], target_w, target_h
                ).convert("RGBA")
            else:
                background = compose_multi_image_grid(
                    photo_paths, target_w, target_h
                ).convert("RGBA")
            cutout_paths = alpha_paths

    if background is None:
        background = fit_image_with_blur_bg(
            background_path, target_w, target_h
        ).convert("RGBA")

    if not cutout_paths:
        return background.convert("RGB")

    layer = render_cutout_layer(cutout_paths, target_w, target_h, overlay_cfg)
    background.alpha_composite(layer)

    return background.convert("RGB")


def compose_multi_image_grid(img_paths, target_w, target_h, gap=16):
    canvas = Image.new("RGB", (target_w, target_h), (14, 16, 20))
    n = len(img_paths)

    if n == 2:
        boxes = [
            (gap, gap, target_w // 2 - gap // 2, target_h - gap),
            (target_w // 2 + gap // 2, gap, target_w - gap, target_h - gap),
        ]
    elif n == 3:
        col_w = (target_w - gap * 4) // 3
        boxes = [
            (gap + i * (col_w + gap), gap, gap + i * (col_w + gap) + col_w, target_h - gap)
            for i in range(3)
        ]
    else:
        cols = 2
        rows = math.ceil(n / cols)
        cell_w = (target_w - gap * (cols + 1)) // cols
        cell_h = (target_h - gap * (rows + 1)) // rows
        boxes = []
        for idx in range(n):
            r = idx // cols
            c = idx % cols
            x0 = gap + c * (cell_w + gap)
            y0 = gap + r * (cell_h + gap)
            boxes.append((x0, y0, x0 + cell_w, y0 + cell_h))

    for path, (x0, y0, x1, y1) in zip(img_paths, boxes[:n]):
        box_w = max(1, x1 - x0)
        box_h = max(1, y1 - y0)
        im = Image.open(path).convert("RGB")
        scale = max(box_w / im.width, box_h / im.height)
        rw = max(1, int(im.width * scale))
        rh = max(1, int(im.height * scale))
        resized = im.resize((rw, rh), Image.Resampling.LANCZOS)
        cropped = resized.crop(((rw - box_w) // 2, (rh - box_h) // 2, (rw + box_w) // 2, (rh + box_h) // 2))
        canvas.paste(cropped, (x0, y0))

    return canvas

def latlon_to_world_px(lat, lon, zoom):
    """Convert latitude/longitude to global Web-Mercator pixel coordinates."""
    lat = max(-85.05112878, min(85.05112878, float(lat)))
    lon = max(-180.0, min(180.0, float(lon)))

    n = 2 ** int(zoom)
    x = (lon + 180.0) / 360.0 * n * CARTO_TILE_SIZE
    lat_rad = math.radians(lat)
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n * CARTO_TILE_SIZE

    return x, y


def _valid_latlon(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None

    return {"lat": lat, "lon": lon}


def _extract_scene_map_data(scene):
    """
    Collect geographic information from:
      1. place_cues
      2. visual_spec.markers
      3. visual_spec.route

    Route arrays use [latitude, longitude].
    """
    spec = scene.get("visual_spec") or {}

    points = []
    route = []

    # 1. Location cues
    for cue in scene.get("place_cues") or []:
        point = _valid_latlon(cue.get("lat"), cue.get("lon"))

        if point:
            point.update({
                "label": str(cue.get("place") or "Location"),
                "zoom": cue.get("zoom"),
                "kind": "place",
            })
            points.append(point)

    # 2. Visual specification markers
    for marker in spec.get("markers") or []:
        if not isinstance(marker, dict):
            continue

        point = _valid_latlon(
            marker.get("lat"),
            marker.get("lon", marker.get("lng"))
        )

        if point:
            point.update({
                "label": str(
                    marker.get("label") or marker.get("place") or "Location"
                ),
                "zoom": marker.get("zoom"),
                "kind": "marker",
            })
            points.append(point)

    # 3. Visual specification route
    raw_route = spec.get("route") or []

    if isinstance(raw_route, dict):
        raw_route = (
            raw_route.get("coordinates")
            or raw_route.get("points")
            or []
        )

    for item in raw_route:
        if isinstance(item, dict):
            point = _valid_latlon(
                item.get("lat"),
                item.get("lon", item.get("lng"))
            )

        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            point = _valid_latlon(item[0], item[1])

        else:
            point = None

        if point:
            route.append(point)

    # Include route coordinates in the map boundaries.
    for index, point in enumerate(route):
        label = ""

        if index == 0:
            label = "Route start"
        elif index == len(route) - 1:
            label = "Route end"

        points.append({
            **point,
            "label": label,
            "kind": "route",
        })

    # Remove duplicate coordinates and labels.
    deduped = []
    seen = set()

    for point in points:
        key = (
            round(point["lat"], 6),
            round(point["lon"], 6),
            point.get("label", "")
        )

        if key not in seen:
            seen.add(key)
            deduped.append(point)

    return deduped, route


def _tile_bounds_for_points(points, zoom, padding=1):
    world = 2 ** int(zoom)

    pixels = [
        latlon_to_world_px(p["lat"], p["lon"], zoom)
        for p in points
    ]

    xs = [p[0] for p in pixels]
    ys = [p[1] for p in pixels]

    min_tx = max(
        0,
        int(min(xs) // CARTO_TILE_SIZE) - padding
    )

    max_tx = min(
        world - 1,
        int(max(xs) // CARTO_TILE_SIZE) + padding
    )

    min_ty = max(
        0,
        int(min(ys) // CARTO_TILE_SIZE) - padding
    )

    max_ty = min(
        world - 1,
        int(max(ys) // CARTO_TILE_SIZE) + padding
    )

    return min_tx, max_tx, min_ty, max_ty


def _split_points_into_map_groups(points, zoom):
    """
    Split geographically distant locations into map groups.
    Each group stays within CARTO_MAX_TILES.
    """
    groups = []
    current = []

    for point in points:
        candidate = current + [point]

        min_tx, max_tx, min_ty, max_ty = (
            _tile_bounds_for_points(candidate, zoom)
        )

        tile_count = (max_tx - min_tx + 1) * (max_ty - min_ty + 1)

        if current and tile_count > CARTO_MAX_TILES:
            groups.append(current)
            current = [point]
        else:
            current = candidate

    if current:
        groups.append(current)

    return groups

def _draw_pin_marker(canvas, px, py, label="", k=1.0):
    """
    Long-form map marker: a dark teardrop pin with a dark rounded label pill
    beside it.  (px, py) is the tip of the pin.  Drawn 4x supersampled so the
    edges stay clean after the map card is scaled.  `k` scales the marker so
    it keeps the same on-screen size whatever the tile canvas size is.
    """
    SS = 4
    S = k * SS

    pin_w, pin_h = 26 * S, 37 * S
    pill_h, pad_x, gap, radius = 42 * S, 18 * S, 8 * S, 9 * S
    halo = 2.2 * S
    margin = 14 * S

    font = load_pil_font(max(12, int(round(28 * S))))
    probe = ImageDraw.Draw(Image.new("L", (4, 4)))
    text_box = probe.textbbox((0, 0), label, font=font) if label else (0, 0, 0, 0)
    text_w = text_box[2] - text_box[0]
    pill_w = text_w + 2 * pad_x if label else 0

    r = pin_w / 2.0
    circle_cy = r
    tip_y = pin_h
    pill_cy = circle_cy + 2 * S
    pill_top, pill_bot = pill_cy - pill_h / 2, pill_cy + pill_h / 2

    # Put the pill on the left when it would run off the right edge.
    flip = bool(label) and (px + (r + gap + pill_w) / SS + 24 > canvas.width)
    if label and not flip:
        pill_x0 = r + gap
        pill_x1 = pill_x0 + pill_w
    elif label:
        pill_x1 = -r - gap
        pill_x0 = pill_x1 - pill_w

    min_x = min(-r, pill_x0) if label else -r
    max_x = max(r, pill_x1) if label else r
    min_y = min(0.0, pill_top) if label else 0.0
    max_y = max(tip_y, pill_bot) if label else tip_y

    W = int(math.ceil((max_x - min_x + 2 * margin) / SS)) * SS
    H = int(math.ceil((max_y - min_y + 2 * margin) / SS)) * SS
    ox = margin - min_x          # sprite x of the pin axis
    oy = margin - min_y          # sprite y of the top of the pin

    pin_mask = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(pin_mask)
    d.ellipse((ox - r, oy + circle_cy - r, ox + r, oy + circle_cy + r), fill=255)
    dist = tip_y - circle_cy
    alpha = math.acos(min(0.999, r / dist))
    tx, ty = r * math.sin(alpha), circle_cy + r * math.cos(alpha)
    d.polygon([(ox - tx, oy + ty), (ox + tx, oy + ty), (ox, oy + tip_y)], fill=255)

    pill_mask = Image.new("L", (W, H), 0)
    pill_halo = Image.new("L", (W, H), 0)
    if label:
        ImageDraw.Draw(pill_mask).rounded_rectangle(
            (ox + pill_x0, oy + pill_top, ox + pill_x1, oy + pill_bot),
            radius=radius, fill=255,
        )
        ImageDraw.Draw(pill_halo).rounded_rectangle(
            (ox + pill_x0 - halo, oy + pill_top - halo,
             ox + pill_x1 + halo, oy + pill_bot + halo),
            radius=radius + halo, fill=255,
        )

    pin_halo = pin_mask.filter(ImageFilter.GaussianBlur(radius=halo * 0.8)).point(
        lambda v: 255 if v > 24 else 0
    )

    def solid(mask, color, strength=1.0):
        layer = Image.new("RGBA", (W, H), color + (255,))
        layer.putalpha(mask.point(lambda v: int(v * strength)))
        return layer

    sprite = Image.new("RGBA", (W, H), (0, 0, 0, 0))

    union = ImageChops.lighter(pin_mask, pill_mask)
    shadow_mask = ImageChops.offset(union, 0, int(3 * S)).filter(
        ImageFilter.GaussianBlur(radius=3.2 * S)
    )
    sprite.alpha_composite(solid(shadow_mask, (0, 0, 0), 0.38))
    sprite.alpha_composite(solid(ImageChops.lighter(pin_halo, pill_halo), (255, 255, 255), 0.94))
    sprite.alpha_composite(solid(pin_mask, MAP_PIN_COLOR))
    sprite.alpha_composite(solid(pill_mask, MAP_PIN_COLOR))

    dot_r = r * 0.38
    ImageDraw.Draw(sprite).ellipse(
        (ox - dot_r, oy + circle_cy - dot_r, ox + dot_r, oy + circle_cy + dot_r),
        fill=(238, 238, 230, 255),
    )

    if label:
        cx = ox + (pill_x0 + pill_x1) / 2
        cy = oy + pill_cy
        ImageDraw.Draw(sprite).text(
            (cx - (text_box[0] + text_box[2]) / 2, cy - (text_box[1] + text_box[3]) / 2),
            label, font=font, fill=(255, 255, 255, 255),
        )

    small = sprite.resize((W // SS, H // SS), Image.Resampling.LANCZOS)
    left = int(round(px - ox / SS))
    top = int(round(py - (oy + tip_y) / SS))
    canvas.paste(small, (left, top), small)


def _frame_pin_panel(canvas, points, min_tx, min_ty, zoom, k, side):
    """
    Crop a map panel to a square window centred on its pins *and* their label
    pills, so a marker is never left hugging (or cut by) the edge of the card.
    Returns (canvas, dx, dy) where dx/dy is the crop offset.  When the markers
    are too spread out for one square, the panel is returned untouched.
    """
    boxes = []
    for point in points:
        if point.get("kind") == "route":
            continue
        wx, wy = latlon_to_world_px(point["lat"], point["lon"], zoom)
        x = wx - min_tx * CARTO_TILE_SIZE
        y = wy - min_ty * CARTO_TILE_SIZE
        label = str(point.get("label") or "").strip()
        reach = (21 + 16 * len(label) + 36) * k if label else 20 * k
        boxes.append((x - 40 * k, y - 60 * k, x + reach, y + 30 * k))

    if not boxes:
        return canvas, 0, 0

    left = min(b[0] for b in boxes)
    top = min(b[1] for b in boxes)
    right = max(b[2] for b in boxes)
    bottom = max(b[3] for b in boxes)
    if right - left > side or bottom - top > side:
        return canvas, 0, 0

    x0 = int(round((left + right) / 2 - side / 2))
    y0 = int(round((top + bottom) / 2 - side / 2))
    x0 = max(0, min(canvas.width - side, x0))
    y0 = max(0, min(canvas.height - side, y0))
    return canvas.crop((x0, y0, x0 + side, y0 + side)), x0, y0


def _fetch_carto_map_panel(points, route, style, zoom, api_key, marker_style="plus"):
    """
    Download and draw one geographically bounded CARTO map.

    marker_style "plus" is the original red plus marker (Shorts);
    "pin" is the dark teardrop pin with a label pill (long-form).
    """

    padding = 1
    if marker_style == "pin":
        # One extra ring of tiles lets the pin be centred in its frame wherever
        # it falls inside its own tile.
        wide = _tile_bounds_for_points(points, zoom, padding=2)
        if (wide[1] - wide[0] + 1) * (wide[3] - wide[2] + 1) <= CARTO_MAX_TILES:
            padding = 2

    min_tx, max_tx, min_ty, max_ty = _tile_bounds_for_points(points, zoom, padding=padding)

    tiles_x = max_tx - min_tx + 1
    tiles_y = max_ty - min_ty + 1
    tile_count = tiles_x * tiles_y

    if tile_count > CARTO_MAX_TILES:
        raise RuntimeError(
            f"Map requires {tile_count} tiles; limit is {CARTO_MAX_TILES}."
        )

    bg = (242, 239, 233) if "dark" not in style else (16, 18, 22)
    canvas = Image.new(
        "RGB",
        (tiles_x * CARTO_TILE_SIZE, tiles_y * CARTO_TILE_SIZE),
        bg,
    )

    request_index = 0
    for tx in range(min_tx, max_tx + 1):
        for ty in range(min_ty, max_ty + 1):
            subdomain = CARTO_SUBDOMAINS[request_index % len(CARTO_SUBDOMAINS)]
            request_index += 1

            url = (
                f"https://{subdomain}.basemaps.cartocdn.com/"
                f"rastertiles/{style}/{zoom}/{tx}/{ty}.png"
                f"?key={api_key}"
            )

            response = requests.get(
                url,
                headers={"User-Agent": "ColdCasesFindout/1.0"},
                timeout=25,
            )
            response.raise_for_status()

            tile = Image.open(BytesIO(response.content)).convert("RGB")
            canvas.paste(
                tile,
                ((tx - min_tx) * CARTO_TILE_SIZE, (ty - min_ty) * CARTO_TILE_SIZE),
            )

    view_dx = view_dy = 0
    marker_k = 1.0
    if marker_style == "pin":
        # Long-form: trim the attribution strip, then frame a square window
        # around the pins.  marker_k keeps the pin the same on-screen size once
        # the panel is scaled to fill the card.
        trim = min(32, max(0, canvas.height // 12))
        if canvas.height - trim > 120:
            canvas = canvas.crop((0, 0, canvas.width, canvas.height - trim))
        inner_px = float(LANDSCAPE_MAP_CARD_REF_PX - 2 * LANDSCAPE_MAP_BORDER)
        frame_side = min(canvas.width, canvas.height, LANDSCAPE_MAP_WINDOW_PX)
        canvas, view_dx, view_dy = _frame_pin_panel(
            canvas, points, min_tx, min_ty, zoom, frame_side / inner_px, frame_side
        )
        marker_k = min(canvas.width, canvas.height) / inner_px

    def local_xy(point):
        wx, wy = latlon_to_world_px(point["lat"], point["lon"], zoom)
        return (
            wx - min_tx * CARTO_TILE_SIZE - view_dx,
            wy - min_ty * CARTO_TILE_SIZE - view_dy,
        )

    draw = ImageDraw.Draw(canvas)
    font = load_pil_font(26)

    def draw_plus_marker(px, py, size=14, color=(215, 45, 40), halo=(255, 255, 255)):
        draw.line((px - size, py, px + size, py), fill=halo, width=8)
        draw.line((px, py - size, px, py + size), fill=halo, width=8)
        draw.line((px - size + 2, py, px + size - 2, py), fill=color, width=4)
        draw.line((px, py - size + 2, px, py + size - 2), fill=color, width=4)

    for a, b in zip(route, route[1:]):
        ax, ay = local_xy(a)
        bx, by = local_xy(b)
        inside_a = -20 <= ax <= canvas.width + 20 and -20 <= ay <= canvas.height + 20
        inside_b = -20 <= bx <= canvas.width + 20 and -20 <= by <= canvas.height + 20
        if inside_a and inside_b:
            draw.line((ax, ay, bx, by), fill=(205, 48, 42), width=7)
            draw_plus_marker(ax, ay, size=13)
            draw_plus_marker(bx, by, size=13)

    for pt in route:
        px, py = local_xy(pt)
        if -20 <= px <= canvas.width + 20 and -20 <= py <= canvas.height + 20:
            draw_plus_marker(px, py, size=14)

    for point in points:
        if point.get("kind") == "route":
            continue

        px, py = local_xy(point)
        if not (-30 <= px <= canvas.width + 30 and -30 <= py <= canvas.height + 30):
            continue

        label = str(point.get("label") or "").strip()

        if marker_style == "pin":
            _draw_pin_marker(canvas, px, py, label, marker_k)
            continue

        draw_plus_marker(px, py, size=14, color=(220, 55, 55))

        if label:
            bbox = draw.textbbox((0, 0), label, font=font)
            lw = bbox[2] - bbox[0]
            lh = bbox[3] - bbox[1]
            tx = max(8, min(canvas.width - lw - 16, int(px + 18)))
            ty = max(8, min(canvas.height - lh - 36, int(py - lh // 2)))

            draw.rectangle(
                (tx - 6, ty - 4, tx + lw + 6, ty + lh + 4),
                fill=(18, 20, 26),
            )
            draw.text((tx, ty), label, fill=(255, 255, 255), font=font)

    # Crop outer borders and trim the bottom attribution strip cleanly.
    # (Pin panels were already trimmed and framed before drawing.)
    if marker_style != "pin":
        gray = canvas.convert("L")
        bbox = gray.getbbox()
        if bbox:
            pad = 4
            x0 = max(0, bbox[0] - pad)
            y0 = max(0, bbox[1] - pad)
            x1 = min(canvas.width, bbox[2] + pad)
            y1 = min(canvas.height, bbox[3] + pad)
            canvas = canvas.crop((x0, y0, x1, y1))

        bottom_trim = min(32, max(0, canvas.height // 12))
        if canvas.height - bottom_trim > 120:
            canvas = canvas.crop((0, 0, canvas.width, canvas.height - bottom_trim))

    max_panel_w = 1280
    max_panel_h = 960
    scale = min(max_panel_w / canvas.width, max_panel_h / canvas.height, 1.0)
    if scale < 1.0:
        canvas = canvas.resize(
            (max(1, int(canvas.width * scale)), max(1, int(canvas.height * scale))),
            Image.Resampling.LANCZOS,
        )

    return canvas

def build_carto_scene_map(video_id, scene, style="voyager", marker_style="plus"):
    """
    Build one map image per scene.
    Distant locations become multiple map panels.
    """

    api_key = os.environ.get(
        "CARTO_API_KEY", "cb1_5sx1_1_c5ad7dbe635a0f086f58015c"
    ).strip()
    
    if not api_key:
        return None

    points, route = _extract_scene_map_data(scene)

    if not points:
        return None

    requested_zooms = []

    for point in points:
        try:
            if point.get("zoom") is not None:
                requested_zooms.append(
                    int(point["zoom"])
                )
        except (TypeError, ValueError):
            pass

    zoom = max(
        2,
        min(
            16,
            min(requested_zooms) if requested_zooms else 6
        )
    )

    min_tx, max_tx, min_ty, max_ty = (
        _tile_bounds_for_points(points, zoom)
    )

    tile_count = (
        (max_tx - min_tx + 1)
        * (max_ty - min_ty + 1)
    )

    if tile_count <= CARTO_MAX_TILES:
        groups = [points]
    else:
        groups = _split_points_into_map_groups(
            points,
            zoom
        )

    scene_id = scene.get("scene_id", "scene")

    fingerprint_payload = {
        "points": points,
        "route": route,
        "style": style,
        "zoom": zoom,
        "tile_limit": CARTO_MAX_TILES
    }

    # Only added for non-default markers so existing Shorts map caches stay valid.
    if marker_style != "plus":
        fingerprint_payload["marker_style"] = f"{marker_style}_v3"

    fingerprint = hashlib.sha256(
        json.dumps(
            fingerprint_payload,
            sort_keys=True
        ).encode("utf-8")
    ).hexdigest()[:14]

    scene_dir = MAPS_CACHE_DIR / str(video_id)
    scene_dir.mkdir(parents=True, exist_ok=True)

    output_path = (
        scene_dir
        / f"scene_{scene_id}_{fingerprint}.png"
    )

    if output_path.exists() and output_path.stat().st_size > 0:
        return output_path

    panels = []

    for group in groups:
        panels.append(
            _fetch_carto_map_panel(
                group,
                route,
                style,
                zoom,
                api_key,
                marker_style=marker_style,
            )
        )

    # One map: use it directly.
    if len(panels) == 1:
        final_map = panels[0]

    # Multiple maps: compose a split layout.
    else:
        cols = 2
        rows = math.ceil(len(panels) / cols)

        gap = 12
        cell_w = 760
        cell_h = 520

        final_map = Image.new(
            "RGB",
            (
                cols * cell_w + (cols + 1) * gap,
                rows * cell_h + (rows + 1) * gap
            ),
            (12, 14, 18)
        )

        for index, panel in enumerate(panels):

            col = index % cols
            row = index // cols

            scale = min(
                cell_w / panel.width,
                cell_h / panel.height
            )

            resized = panel.resize(
                (
                    max(1, int(panel.width * scale)),
                    max(1, int(panel.height * scale))
                ),
                Image.Resampling.LANCZOS
            )

            x = (
                gap
                + col * (cell_w + gap)
                + (cell_w - resized.width) // 2
            )

            y = (
                gap
                + row * (cell_h + gap)
                + (cell_h - resized.height) // 2
            )

            final_map.paste(resized, (x, y))

    final_map.save(output_path)

    print(
        f"[CARTO] Scene {scene_id}: "
        f"created {len(panels)} map panel(s) "
        f"at zoom {zoom}."
    )

    return output_path


def build_landscape_map_card(map_path, width, height, scene=None):
    """
    Turn a scene map into the long-form map card: a near-square map inside a
    cream frame with a soft drop shadow, returned as a transparent PNG.

    Returns (card_png_path, x, y) where x/y is the overlay's top-left corner.
    Optional scene["map_overlay"] = {"x": 0.789, "y": 0.5, "size": 0.563}
    moves/resizes the card (x/y = card centre, size = card height ratio).
    """
    cfg = (scene or {}).get("map_overlay") or {}
    if not isinstance(cfg, dict):
        cfg = {}

    def clamp(value, low, high, default):
        try:
            return max(low, min(high, float(value)))
        except (TypeError, ValueError):
            return default

    cx = clamp(cfg.get("x", LANDSCAPE_MAP_CENTER[0]), 0.0, 1.0, LANDSCAPE_MAP_CENTER[0])
    cy = clamp(cfg.get("y", LANDSCAPE_MAP_CENTER[1]), 0.0, 1.0, LANDSCAPE_MAP_CENTER[1])
    size_ratio = clamp(cfg.get("size", LANDSCAPE_MAP_SIZE), 0.2, 0.9, LANDSCAPE_MAP_SIZE)

    k = height / 1080.0
    border = max(2, int(round(LANDSCAPE_MAP_BORDER * k)))
    side = int(round(height * size_ratio))
    side -= side % 2
    inner = side - 2 * border

    src = Image.open(map_path).convert("RGB")

    # Panels are already trimmed and framed around their pins, so nothing is
    # cropped here unless the map is (almost) square already.
    aspect = src.width / src.height
    if 0.98 <= aspect <= 1.02:
        edge = min(src.width, src.height)
        left, top = (src.width - edge) // 2, (src.height - edge) // 2
        src = src.crop((left, top, left + edge, top + edge))
        inner_w = inner_h = inner
    else:
        # Wide / multi-panel maps keep their shape so no marker is cropped away.
        max_w = int(width * 0.40) - 2 * border
        scale = min(max_w / src.width, inner / src.height)
        inner_w = max(2, int(src.width * scale))
        inner_h = max(2, int(src.height * scale))
    src = src.resize((inner_w, inner_h), Image.Resampling.LANCZOS)

    outer_w, outer_h = inner_w + 2 * border, inner_h + 2 * border
    pad = int(round(48 * k))
    card = Image.new("RGBA", (outer_w + 2 * pad, outer_h + 2 * pad), (0, 0, 0, 0))

    shadow = Image.new("RGBA", card.size, (0, 0, 0, 0))
    dy = int(round(6 * k))
    ImageDraw.Draw(shadow).rectangle(
        (pad, pad + dy, pad + outer_w, pad + outer_h + dy), fill=(0, 0, 0, 120)
    )
    card.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(radius=max(2, int(round(14 * k))))))

    ImageDraw.Draw(card).rectangle(
        (pad, pad, pad + outer_w - 1, pad + outer_h - 1),
        fill=LANDSCAPE_MAP_BORDER_COLOR + (255,),
    )
    card.paste(src, (pad + border, pad + border))

    out_path = Path(map_path).with_name(f"{Path(map_path).stem}_card_{width}x{height}.png")
    card.save(out_path)

    x = int(round(width * cx - card.width / 2))
    y = int(round(height * cy - card.height / 2))
    return out_path, x, y


def build_timeline_sprite(video_id, timeline_events, output_width, height=340):
    if not timeline_events:
        return None, {}

    TIMELINES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fp = hashlib.sha256(json.dumps(timeline_events, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    cache_path = TIMELINES_CACHE_DIR / video_id / f"timeline_{fp}.png"
    meta_path = TIMELINES_CACHE_DIR / video_id / f"timeline_{fp}.json"

    count = len(timeline_events)
    side_margin = 520
    slot_spacing = max(920, int(output_width * 0.9))
    sprite_width = max(output_width * 3, side_margin * 2 + max(count - 1, 1) * slot_spacing)
    node_xs = {}

    if not cache_path.exists():
        img = Image.new("RGBA", (sprite_width, height), (14, 16, 22, 245))
        draw = ImageDraw.Draw(img)
        year_font = load_pil_font(38)
        label_font = load_pil_font(24)

        spine_y = height // 2
        draw.line(
            (side_margin - 160, spine_y, sprite_width - side_margin + 160, spine_y),
            fill=(135, 148, 172, 255),
            width=6,
        )

        step = (sprite_width - side_margin * 2) / max(count - 1, 1)
        for i, ev in enumerate(timeline_events):
            x = int(side_margin + i * step)
            year_txt = str(ev.get("year", ""))
            label_txt = str(ev.get("label", ""))[:28]
            node_xs[year_txt] = x

            above = (i % 2 == 0)
            y_node = spine_y - 52 if above else spine_y + 52
            draw.line((x, spine_y, x, y_node), fill=(225, 175, 65, 255), width=4)

            draw.line((x - 13, spine_y, x + 13, spine_y), fill=(255, 255, 255, 255), width=5)
            draw.line((x, spine_y - 13, x, spine_y + 13), fill=(255, 255, 255, 255), width=5)
            draw.ellipse((x - 18, y_node - 18, x + 18, y_node + 18), outline=(240, 190, 75, 255), width=4)

            yr_bbox = draw.textbbox((0, 0), year_txt, font=year_font)
            yr_w = yr_bbox[2] - yr_bbox[0]
            yr_h = yr_bbox[3] - yr_bbox[1]

            lb_bbox = draw.textbbox((0, 0), label_txt, font=label_font)
            lb_w = lb_bbox[2] - lb_bbox[0]
            lb_h = lb_bbox[3] - lb_bbox[1]

            if above:
                yr_y = max(14, y_node - 26 - yr_h - lb_h - 6)
                lb_y = yr_y + yr_h + 6
            else:
                # Reserve a larger bottom safe area for the year and event label.
                yr_y = min(height - yr_h - lb_h - 34, y_node + 24)
                lb_y = yr_y + yr_h + 6

            draw.text((x - yr_w // 2, yr_y), year_txt, fill=(255, 215, 105, 255), font=year_font)
            draw.text((x - lb_w // 2, lb_y), label_txt, fill=(244, 247, 252, 255), font=label_font)

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(cache_path)
        save_json(meta_path, {"width": sprite_width, "height": height, "node_xs": node_xs})
    elif meta_path.exists():
        meta = load_json(meta_path)
        sprite_width = int(meta.get("width", sprite_width))
        node_xs = meta.get("node_xs", {})

    return cache_path, {"width": sprite_width, "height": height, "node_xs": node_xs}

def render_scene_segment(
    scene,
    scene_duration,
    story_output,
    seg_path,
    width,
    height,
    scene_index,
    transition,
    is_last_scene,
    timeline_sprite_path=None,
    timeline_meta=None,
    timeline_events=None,
    map_master_path=None,
    map_pins_px=None,
):
    seg_duration = scene_duration + (transition if not is_last_scene else 0.0)
    frames = max(1, math.ceil(seg_duration * FPS))

    media_paths = normalize_scene_media_paths(scene)
    video_media = [p for p in media_paths if p.suffix.lower() in VIDEO_EXTENSIONS]
    image_media = [p for p in media_paths if p.suffix.lower() in IMAGE_EXTENSIONS]

    scene_seed = f"{scene.get('scene_id', scene_index)}:{scene.get('narration', '')}"
    motion_rng = random.Random(scene_seed)
    motion = motion_rng.choice(("zoom_in", "zoom_out", "pan_left", "pan_right"))

    progress = f"(on/{max(frames - 1, 1)})"
    if motion == "zoom_in":
        zoom_expr = "min(1.0+0.00020*on,1.055)"
        x_expr = "(iw-iw/zoom)/2"
        y_expr = "(ih-ih/zoom)/2"
    elif motion == "zoom_out":
        zoom_expr = "max(1.055-0.00020*on,1.0)"
        x_expr = "(iw-iw/zoom)/2"
        y_expr = "(ih-ih/zoom)/2"
    elif motion == "pan_left":
        zoom_expr = "1.055"
        x_expr = f"(iw-iw/zoom)*{progress}"
        y_expr = "(ih-ih/zoom)/2"
    else:
        zoom_expr = "1.055"
        x_expr = f"(iw-iw/zoom)*(1-{progress})"
        y_expr = "(ih-ih/zoom)/2"

    print(f"[MOTION] Scene {scene.get('scene_id', scene_index)}: {motion}")

    static_cutout_layer = None
    if video_media:
        vpath = video_media[0]
        v_dur = get_video_duration(vpath)
        effective_seg_dur = max(seg_duration, v_dur)
        pad_dur = max(0.0, effective_seg_dur - v_dur)
        is_landscape_seg = width > height
        if is_landscape_seg:
            vf = (
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
                f"gblur=sigma=24,eq=brightness=-0.22[vbg];"
                f"[fg]scale={int(width * 0.72)}:{int(height * 0.68)}:force_original_aspect_ratio=decrease:flags=lanczos[vfg];"
                f"[vbg][vfg]overlay=(W-w)/2:(H-h)/2-36,"
                f"tpad=stop_mode=clone:stop_duration={pad_dur:.3f},"
                f"zoompan=z='{zoom_expr}':x='{x_expr}':y='{y_expr}':d=1:s={width}x{height}:fps={FPS},"
                f"setsar=1,fps={FPS},format=yuv420p[vbase]"
            )
        else:
            vf = (
                f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x101216,"
                f"tpad=stop_mode=clone:stop_duration={pad_dur:.3f},"
                f"zoompan=z='{zoom_expr}':x='{x_expr}':y='{y_expr}':d=1:s={width}x{height}:fps={FPS},"
                f"setsar=1,fps={FPS},format=yuv420p[vbase]"
            )
        cmd = [
            "ffmpeg", "-y", "-hide_banner",
            "-i", str(vpath),
            "-filter_complex", vf,
            "-map", "[vbase]", "-an",
            "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF),
            "-pix_fmt", "yuv420p", "-t", f"{effective_seg_dur:.3f}",
            str(seg_path),
        ]
        run_command(cmd)
        actual_dur = effective_seg_dur
    else:
        prep_img = story_output / f"scene_{int(scene['scene_id']):02d}_prep.png"
        is_landscape_seg = width > height
        # media_path is a foreground cutout, NOT the scene background.
        # Always use the AI-generated scene image as the background, then
        # alpha-composite media_path on top before applying camera motion.
        fallback = get_fallback_scene_image(scene, story_output)
        static_cutout_layer = None
        if not is_landscape_seg and SHORTS_CUTOUT_STATIC and image_media:
            # Portrait Shorts: background = AI scene image only.  Cutouts go on
            # top AFTER the camera motion (see the "cutout" overlay below).
            composed = fit_image_with_blur_bg(fallback, width, height)
            overlay_cfg = scene.get("media_overlay")
            layer = render_cutout_layer(image_media, width, height, overlay_cfg)
            static_cutout_layer = story_output / f"scene_{int(scene['scene_id']):02d}_cutouts.png"
            layer.save(static_cutout_layer)
        else:
            composed = compose_scene_background_with_cutouts(
                background_path=fallback,
                cutout_paths=image_media,
                target_w=width,
                target_h=height,
                scene=scene,
            )
        composed.save(prep_img)

        base_filter = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
            if not is_landscape_seg
            else f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x0C0E12"
        )
        vf = (
            f"[0:v]{base_filter},"
            f"zoompan=z='{zoom_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={width}x{height}:fps={FPS},"
            f"setsar=1,format=yuv420p[vbase]"
        )
        cmd = [
            "ffmpeg", "-y", "-hide_banner",
            "-loop", "1", "-framerate", str(FPS), "-t", f"{seg_duration + 0.5:.3f}",
            "-i", str(prep_img),
            "-filter_complex", vf,
            "-map", "[vbase]",
            "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF),
            "-pix_fmt", "yuv420p", "-t", f"{seg_duration:.3f}",
            str(seg_path),
        ]
        run_command(cmd)
        if prep_img.exists():
            prep_img.unlink()
        actual_dur = seg_duration
    date_cues = scene.get("date_cues") or []
    place_cues = scene.get("place_cues") or []
    overlays = []

    if static_cutout_layer is not None:
        overlays.append(("cutout", 0.0, actual_dur, static_cutout_layer))

    map_points, _ = _extract_scene_map_data(scene)
    if map_master_path and map_points:
        cue_times = [
            max(0.0, float(cue.get("at_sec", 0.4)))
            for cue in place_cues
            if isinstance(cue, dict)
        ]
        cue_holds = [
            max(0.5, float(cue.get("hold_sec", 4.0)))
            for cue in place_cues
            if isinstance(cue, dict)
        ]
        start_t = min(cue_times) if cue_times else 0.4
        hold_t = max(cue_holds) if cue_holds else min(4.5, actual_dur)
        end_t = min(actual_dur, start_t + hold_t)
        if end_t > start_t:
            overlays.append(("map", start_t, end_t, map_master_path))

    if timeline_sprite_path and timeline_meta and date_cues:
        sprite_w = int(timeline_meta.get("width", width * 2))
        sprite_h = int(timeline_meta.get("height", 340))
        node_xs = timeline_meta.get("node_xs", {})
        crop_w = min(sprite_w, 680)
        max_crop_x = max(0, sprite_w - crop_w)

        for cue in date_cues:
            if not isinstance(cue, dict):
                continue
            yr = str(cue.get("year", ""))
            if yr not in node_xs:
                continue
            start_t = max(0.0, float(cue.get("at_sec", 0.0)))
            hold_t = max(0.5, float(cue.get("hold_sec", 4.0)))
            end_t = min(actual_dur, start_t + hold_t)
            if end_t <= start_t:
                continue
            zoom_factor = max(1.0, min(1.22, float(cue.get("zoom", 1.10))))
            target_x = max(0, min(max_crop_x, int(node_xs[yr]) - crop_w // 2))
            scroll_sec = max(0.4, float(cue.get("scroll_sec", 1.2)))
            overlays.append(("timeline", start_t, end_t, target_x, crop_w, sprite_h, zoom_factor, scroll_sec))

    # Map sits lower; timeline sits above it (overlapping top edge); captions render last.
    z_order = {"cutout": -1, "map": 0, "timeline": 1}
    overlays.sort(key=lambda item: (z_order.get(item[0], 9), item[1]))

    if overlays:
        ov_out = seg_path.with_suffix(".ov.mp4")
        inputs = ["-i", str(seg_path)]
        fc = []
        cur = "[0:v]"
        in_idx = 1
        is_landscape = width > height

        for item in overlays:
            kind = item[0]
            if kind == "cutout":
                _, _, _, layer_path = item
                inputs.extend(["-loop", "1", "-i", str(layer_path)])
                fc.append(f"[{in_idx}:v]format=rgba[cut{in_idx}]")
                nxt = f"[vov{in_idx}]"
                fc.append(
                    f"{cur}[cut{in_idx}]overlay=0:0[vov_tmp{in_idx}],"
                    f"[vov_tmp{in_idx}]format=yuv420p{nxt}"
                )
                cur = nxt
                in_idx += 1

            elif kind == "map":
                _, start_t, end_t, scene_map_path = item

                if is_landscape:
                    # Long-form: framed map card on the right (see reference layout).
                    card_path, card_x, card_y = build_landscape_map_card(
                        scene_map_path, width, height, scene
                    )
                    inputs.extend(["-loop", "1", "-i", str(card_path)])
                    fc.append(f"[{in_idx}:v]format=rgba[mp{in_idx}]")
                    pos_x, pos_y = str(card_x), str(card_y)
                else:
                    inputs.extend(["-loop", "1", "-i", str(scene_map_path)])

                    inset_w = width - 48
                    inset_h = int(height * 0.30)
                    inset_w -= inset_w % 2
                    inset_h -= inset_h % 2

                    fc.append(
                        f"[{in_idx}:v]"
                        f"crop=iw:ih*0.92:0:0,"
                        f"scale={inset_w}:{inset_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                        f"format=rgba[mp{in_idx}]"
                    )
                    pos_x, pos_y = "(W-w)/2", "690"

                nxt = f"[vov{in_idx}]"
                fc.append(
                    f"{cur}[mp{in_idx}]overlay={pos_x}:{pos_y}:"
                    f"enable='between(t,{start_t:.3f},{end_t:.3f})'[vov_tmp{in_idx}],"
                    f"[vov_tmp{in_idx}]format=yuv420p{nxt}"
                )
                cur = nxt
                in_idx += 1

            elif kind == "timeline":
                if len(item) == 8:
                    _, start_t, end_t, target_crop_x, crop_w, sprite_h, zoom_factor, scene_scroll_sec = item
                else:
                    _, start_t, end_t, target_crop_x, crop_w, sprite_h, zoom_factor = item
                    scene_scroll_sec = 1.2

                inputs.extend(["-loop", "1", "-i", str(timeline_sprite_path)])

                card_w = int(width * SHORTS_TIMELINE_WIDTH_RATIO) if not is_landscape else int(width * 0.46)
                card_w -= card_w % 2
                card_h = 280 if not is_landscape else 220
                radius = 28
                if is_landscape:
                    # Top-left, lined up with the caption's left edge, so it never
                    # collides with the map card (right) or the captions (bottom-left).
                    center_x = LANDSCAPE_CAPTION_LEFT + card_w // 2
                    center_y = 64 + card_h // 2
                else:
                    center_x = width // 2
                    # Keep the timeline clear of the bottom edge and caption safe area.
                    center_y = 570

                dur_span = max(0.3, end_t - start_t)
                scroll_dur = max(0.3, min(dur_span * 0.65, float(scene_scroll_sec)))
                settle_t = start_t + scroll_dur

                glide_dist = min(int(width * 0.75), max(240, target_crop_x))
                start_crop_x = max(0, target_crop_x - glide_dist)
                pan_delta = target_crop_x - start_crop_x

                u = f"if(lt(t\\,{start_t:.3f})\\,0\\,min((t-{start_t:.3f})/{scroll_dur:.3f}\\,1))"
                ease = f"(1-pow(1-{u}\\,3))"

                zoom_u = f"if(lt(t\\,{settle_t:.3f})\\,0\\,min((t-{settle_t:.3f})/{max(0.25, end_t - settle_t):.3f}\\,1))"
                z_expr = f"1+({max(1.0, zoom_factor) - 1.0:.3f})*{zoom_u}"

                fade_dur = min(0.20, dur_span / 5.0)
                fade_out_start = max(start_t, end_t - fade_dur)

                win_w = min(sprite_w, crop_w + abs(pan_delta) + 64)
                win_start = max(0, min(sprite_w - win_w, start_crop_x - 32))
                rel_start = start_crop_x - win_start

                r_expr = (
                    f"if(lt(X\\,{radius})*lt(Y\\,{radius})\\,"
                    f"lte(hypot({radius}-X\\,{radius}-Y)\\,{radius})\\,"
                    f"if(gt(X\\,W-{radius})*lt(Y\\,{radius})\\,"
                    f"lte(hypot(X-(W-{radius})\\,{radius}-Y)\\,{radius})\\,"
                    f"if(lt(X\\,{radius})*gt(Y\\,H-{radius})\\,"
                    f"lte(hypot({radius}-X\\,Y-(H-{radius}))\\,{radius})\\,"
                    f"if(gt(X\\,W-{radius})*gt(Y\\,H-{radius})\\,"
                    f"lte(hypot(X-(W-{radius})\\,Y-(H-{radius}))\\,{radius})\\,1))))"
                )

                if is_landscape:
                    fc.append(
                        f"[{in_idx}:v]crop={win_w}:{sprite_h}:{win_start}:0,"
                        f"format=rgba,"
                        f"crop={crop_w}:{sprite_h}:'{rel_start}+({pan_delta})*{ease}':0,"
                        f"scale={card_w}:{card_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                        f"pad={card_w}:{card_h}:(ow-iw)/2:(oh-ih)/2:color=0x0E1016F2,"
                        f"format=yuva420p,"
                        f"geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='alpha(X,Y)*{r_expr}',"
                        f"format=rgba,"
                        f"scale='trunc(iw*({z_expr})/2)*2':'trunc(ih*({z_expr})/2)*2':eval=frame:flags=lanczos,"
                        f"fade=t=in:st={start_t:.3f}:d={fade_dur:.3f}:alpha=1,"
                        f"fade=t=out:st={fade_out_start:.3f}:d={fade_dur:.3f}:alpha=1,"
                        f"format=rgba[tl{in_idx}]"
                    )
                else:
                    # Portrait: the card is a FIXED 90%-wide box (5% free space on each
                    # side).  The zoom happens on the content inside the box, so the
                    # card itself never grows past its side margins.
                    fc.append(
                        f"color=c=0x0E1016FF:s={card_w}x{card_h}:r={FPS},format=rgba[tlbg{in_idx}]"
                    )
                    fc.append(
                        f"[{in_idx}:v]crop={win_w}:{sprite_h}:{win_start}:0,"
                        f"format=rgba,"
                        f"crop={crop_w}:{sprite_h}:'{rel_start}+({pan_delta})*{ease}':0,"
                        f"scale={card_w}:{card_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                        f"format=rgba,"
                        f"scale='trunc(iw*({z_expr})/2)*2':'trunc(ih*({z_expr})/2)*2':eval=frame:flags=lanczos"
                        f"[tlc{in_idx}]"
                    )
                    fc.append(
                        f"[tlbg{in_idx}][tlc{in_idx}]overlay=x='(W-w)/2':y='(H-h)/2':shortest=1:format=auto,"
                        f"format=rgba,colorchannelmixer=aa=0.949,"
                        f"format=yuva420p,"
                        f"geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='alpha(X,Y)*{r_expr}',"
                        f"format=rgba,"
                        f"fade=t=in:st={start_t:.3f}:d={fade_dur:.3f}:alpha=1,"
                        f"fade=t=out:st={fade_out_start:.3f}:d={fade_dur:.3f}:alpha=1,"
                        f"format=rgba[tl{in_idx}]"
                    )
                nxt = f"[vov{in_idx}]"
                fc.append(
                    f"{cur}[tl{in_idx}]overlay="
                    f"x='{center_x}-w/2':y='{center_y}-h/2':"
                    f"enable='between(t,{start_t:.3f},{end_t:.3f})'[vov_tmp{in_idx}],"
                    f"[vov_tmp{in_idx}]format=yuv420p{nxt}"
                )
                cur = nxt
                in_idx += 1

        cmd = [
            "ffmpeg", "-y", "-hide_banner",
            *inputs,
            "-filter_complex", ";".join(fc),
            "-map", cur,
            "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF),
            "-pix_fmt", "yuv420p", "-t", f"{actual_dur:.3f}",
            str(ov_out),
        ]
        run_command(cmd)
        ov_out.replace(seg_path)

    if static_cutout_layer is not None and Path(static_cutout_layer).exists():
        Path(static_cutout_layer).unlink()

    return actual_dur

def shift_caption_data_for_scene_extensions(
    caption_data,
    scenes,
    base_durations,
    actual_durations,
    transition=0.0,
):
    shifts = []
    cumulative_video = 0.0
    cumulative_shift = 0.0

    for idx, (base_d, act_d) in enumerate(zip(base_durations, actual_durations)):
        is_last = idx == len(base_durations) - 1
        expected_seg_d = base_d + (transition if not is_last else 0.0)
        extra = max(0.0, act_d - expected_seg_d)

        seg_start = cumulative_video
        cumulative_video += base_d
        cumulative_shift += extra
        shifts.append((seg_start, cumulative_video, cumulative_shift))

    if cumulative_shift <= 0.01:
        return caption_data

    shifted = json.loads(json.dumps(caption_data))
    for cap in shifted.get("captions", []):
        start = float(cap.get("start", 0.0))
        end = float(cap.get("end", start))
        applied_offset = 0.0
        for seg_start, _, total_extra in shifts:
            if start >= seg_start - 0.05:
                applied_offset = total_extra
        cap["start"] = round(start + applied_offset, 3)
        cap["end"] = round(end + applied_offset, 3)
        for w in cap.get("words", []):
            w["start"] = round(float(w["start"]) + applied_offset, 3)
            w["end"] = round(float(w["end"]) + applied_offset, 3)

    shifted["fingerprint"] = compute_fingerprint(shifted)
    return shifted

def scale_caption_data_timing(caption_data, pace_factor):
    if abs(pace_factor - 1.0) < 1e-4:
        return caption_data

    scaled = json.loads(json.dumps(caption_data))
    factor = 1.0 / pace_factor

    for cap in scaled.get("captions", []):
        if "start" in cap:
            cap["start"] = round(float(cap["start"]) * factor, 3)
        if "end" in cap:
            cap["end"] = round(float(cap["end"]) * factor, 3)
        for w in cap.get("words", []):
            if "start" in w:
                w["start"] = round(float(w["start"]) * factor, 3)
            if "end" in w:
                w["end"] = round(float(w["end"]) * factor, 3)

    scaled["pace_factor"] = pace_factor
    scaled["fingerprint"] = compute_fingerprint(scaled)
    return scaled


def get_scene_durations(scenes, timing_path, effective_audio_duration, pace_factor=1.0):
    timings = []
    factor = 1.0 / pace_factor

    if timing_path.exists():
        try:
            raw_timings = load_json(timing_path)
            if isinstance(raw_timings, list):
                timings = [
                    {**item, "start": float(item["start"]) * factor, "end": float(item["end"]) * factor}
                    for item in raw_timings
                    if "start" in item and "end" in item
                ]
        except Exception as e:
            print(f"[WARNING] Could not read timing.json: {e}")

    word_counts = [
        len(re.findall(r"\b[\w’'-]+\b", str(scene.get("narration", ""))))
        for scene in scenes
    ]
    total_words = sum(word_counts)

    if not timings or not total_words:
        return [effective_audio_duration * count / max(total_words, 1) for count in word_counts]

    boundaries = [0.0]
    cumulative_words = 0
    for count in word_counts[:-1]:
        cumulative_words += count
        index = min(max(round(cumulative_words / total_words * len(timings)), 0), len(timings) - 1)
        try:
            boundary = float(timings[index]["start"])
        except (KeyError, TypeError, ValueError):
            boundary = effective_audio_duration * cumulative_words / total_words
        boundary = min(max(boundary, boundaries[-1] + 0.1), effective_audio_duration)
        boundaries.append(boundary)

    boundaries.append(effective_audio_duration)
    durations = [boundaries[i + 1] - boundaries[i] for i in range(len(scenes))]
    duration_sum = sum(durations)
    return [d * effective_audio_duration / duration_sum for d in durations]


def ass_time(seconds):
    seconds = max(0.0, float(seconds))
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    remaining = seconds % 60
    return f"{hours}:{minutes:02d}:{remaining:05.2f}"


def ass_color(hex_color, opacity=1.0):
    color = str(hex_color).strip().lstrip("#")
    if len(color) != 6:
        color = "FFFFFF"
    red, green, blue = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
    alpha = round((1 - max(0.0, min(1.0, opacity))) * 255)
    return f"&H{alpha:02X}{blue:02X}{green:02X}{red:02X}"


def escape_ass_text(text):
    return str(text).replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", " ")


def split_words_into_lines(
    clean_words,
    font_size,
    width,
    margin_l=110,
    margin_r=110,
    max_lines=3,
    font_filename="",
    match_libass_em=False,
):
    safe_width = max(320, width - margin_l - margin_r)
    effective_font_size = max(32, int(font_size))

    measure_font = None
    if font_filename:
        candidate = FONTS_DIR / font_filename
        if candidate.is_file():
            try:
                measure_size = effective_font_size
                if match_libass_em:
                    # An ASS font size is the line height (ascent + descent), so the
                    # real em is smaller.  Measure at that em so wrapping is exact.
                    probe = ImageFont.truetype(str(candidate), size=1000)
                    ascent, descent = probe.getmetrics()
                    measure_size = max(8, int(round(effective_font_size * 1000 / max(1, ascent + descent))))
                measure_font = ImageFont.truetype(str(candidate), size=measure_size)
            except OSError:
                measure_font = None

    def measure_text_px(text):
        if measure_font is not None:
            bbox = measure_font.getbbox(text)
            return max(1, bbox[2] - bbox[0])
        return max(1, int(len(text) * effective_font_size * 0.62))

    # Build natural lines first without collapsing overflow onto the final line
    raw_lines, current_line = [], []
    for word in clean_words:
        candidate_words = current_line + [word]
        candidate_text = " ".join(w["text"] for w in candidate_words)
        if current_line and measure_text_px(candidate_text) > safe_width:
            raw_lines.append(current_line)
            current_line = [word]
        else:
            current_line = candidate_words
    if current_line:
        raw_lines.append(current_line)

    # Chunk into pages of at most `max_lines` so the next line/chunk appears cleanly
    pages = [raw_lines[i : i + max_lines] for i in range(0, len(raw_lines), max_lines)]
    return pages

def make_libass_text_measurer(font_filename, font_size):
    """
    Return f(text) -> width in px as libass will draw it.  An ASS font size is the
    line height (ascent + descent), not the em, so measure at the real em.
    """
    candidate = FONTS_DIR / font_filename if font_filename else None
    if candidate is not None and candidate.is_file():
        try:
            probe = ImageFont.truetype(str(candidate), size=1000)
            ascent, descent = probe.getmetrics()
            em = max(8, int(round(font_size * 1000 / max(1, ascent + descent))))
            measure_font = ImageFont.truetype(str(candidate), size=em)

            def measure(text):
                box = measure_font.getbbox(text)
                return max(1, box[2] - box[0])

            return measure
        except OSError:
            pass
    return lambda text: max(1, int(len(text) * font_size * 0.55))


def compute_ass_fingerprint(caption_data, width, height):
    fp = caption_data.get("fingerprint") or compute_fingerprint(caption_data)
    return hashlib.sha256(f"{fp}:{width}x{height}:{CAPTION_FORMAT_MARKER}".encode("utf-8")).hexdigest()[:16]


def resolve_font_file(font_filename):
    if font_filename:
        candidate = FONTS_DIR / font_filename
        if candidate.is_file():
            return candidate
    available = sorted(FONTS_DIR.glob("*.ttf")) if FONTS_DIR.exists() else []
    if available:
        return available[0]
    raise FileNotFoundError(f"Caption font missing: {FONTS_DIR / (font_filename or 'unknown.ttf')}")


def generate_ass_file(caption_data, ass_path, width, height):
    style = caption_data.get("style", {})
    captions = caption_data.get("captions", [])
    if not captions:
        raise ValueError("No captions found.")

    font_cfg = caption_data.get("font") or {}
    font_path = resolve_font_file(font_cfg.get("filename", ""))
    font_filename = font_path.name
    FONT_FAMILY_MAP = {
        "Bangers-Regular.ttf": "Bangers",
        "Montserrat-Black.ttf": "Montserrat",
        "Montserrat-Bold.ttf": "Montserrat",
        "Montserrat-ExtraBold.ttf": "Montserrat",
        "Lato-Regular.ttf": "Lato",
        "Lato-Bold.ttf": "Lato",
    }
    font_name = FONT_FAMILY_MAP.get(font_filename, font_path.stem)
    font_size = int(round(int(style.get("font_size", 50)) * 1.05))
    bold_flag = -1 if style.get("bold", True) else 0
    italic_flag = -1 if style.get("italic", False) else 0
    uppercase = True if width < height else bool(style.get("uppercase", False))
    is_landscape = width > height

    if is_landscape:
        # Long-form: bottom-left, narrow two-line block, plain white (reference look).
        alignment = 1
        margin_l = LANDSCAPE_CAPTION_LEFT
        margin_r = max(0, width - LANDSCAPE_CAPTION_LEFT - LANDSCAPE_CAPTION_WIDTH)
        margin_v = LANDSCAPE_CAPTION_BOTTOM
        outline_width = LANDSCAPE_CAPTION_OUTLINE
        shadow = LANDSCAPE_CAPTION_SHADOW
        font_size = LANDSCAPE_CAPTION_FONT_SIZE
        scale_y = 100
    else:
        alignment, margin_l, margin_r, margin_v = 2, 110, 110, 360
        outline_width = max(SHORTS_CAPTION_OUTLINE, int(style.get("outline_width", 10)))
        shadow = max(SHORTS_CAPTION_SHADOW, int(style.get("shadow", 5)))
        scale_y = SHORTS_CAPTION_SCALE_Y
        font_size = SHORTS_CAPTION_FONT_SIZE
        if SHORTS_CAPTION_BOLD:
            bold_flag = -1

    base_col = ass_color(style.get("base_color", "#FFFFFF"))
    highlight_col = ass_color(style.get("highlight_color", "#FFD21F"))
    if is_landscape and not LANDSCAPE_KARAOKE_HIGHLIGHT:
        highlight_col = base_col
    outline_col = ass_color("#05070A", 0.55) if is_landscape else ass_color("#05070A")
    ass_fp = compute_ass_fingerprint(caption_data, width, height)

    script = [
        "[Script Info]", "Title: Cold Case Captions", CAPTION_FORMAT_MARKER,
        f"; DataFingerprint: {ass_fp}", "ScriptType: v4.00+",
        f"PlayResX: {width}", f"PlayResY: {height}", "WrapStyle: 2", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Caption,{font_name},{font_size},{base_col},{highlight_col},{outline_col},&H80000000,{bold_flag},{italic_flag},0,0,100,{scale_y},0,0,1,{outline_width},{shadow},{alignment},{margin_l},{margin_r},{margin_v},1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for caption in captions:
        words = caption.get("words", [])
        if not words:
            continue
        clean_words = []
        for w in words:
            try:
                ws, we = float(w["start"]), float(w["end"])
                txt = str(w.get("text", "")).strip()
                txt = txt.upper() if uppercase else txt
            except (KeyError, TypeError, ValueError):
                continue
            if txt and we > ws:
                clean_words.append({"text": txt, "start": ws, "end": we})
        if not clean_words:
            continue

        start = min(float(caption.get("start", clean_words[0]["start"])), clean_words[0]["start"])
        end = max(float(caption.get("end", clean_words[-1]["end"])), clean_words[-1]["end"])
        if end <= start:
            continue

        pages = split_words_into_lines(
            clean_words,
            font_size,
            width,
            margin_l,
            margin_r,
            max_lines=LANDSCAPE_CAPTION_MAX_LINES if is_landscape else 3,
            font_filename=font_filename,
            match_libass_em=True,
        )
        if not is_landscape:
            line_step = max(1, int(font_size * (scale_y / 100.0) * SHORTS_CAPTION_LINE_FACTOR))
            measure_px = make_libass_text_measurer(font_filename, font_size)
            # Faux-bold + outline make glyphs a little wider than the plain outline.
            max_line_px = width * (1.0 - 2 * SHORTS_CAPTION_SIDE_MARGIN) / 1.04
            bottom_line_y = min(height - 260, height - margin_v)

            for p_idx, line_groups in enumerate(pages):
                page_words = [w for line in line_groups for w in line]
                if not page_words:
                    continue
                p_start = page_words[0]["start"] if p_idx == 0 else max(start, page_words[0]["start"])
                p_end = end if p_idx == len(pages) - 1 else max(p_start + 0.15, page_words[-1]["end"])
                if p_end <= p_start:
                    continue

                line_count = len(line_groups)
                for line_idx, line_words in enumerate(line_groups):
                    parts, cursor = [], p_start
                    for w in line_words:
                        ws = max(cursor, w["start"])
                        we = max(ws + 0.02, w["end"])
                        parts.append(f"{{\\k{max(0, round((ws - cursor) * 100))}}} ")
                        parts.append(f"{{\\k{max(1, round((we - ws) * 100))}}}{escape_ass_text(w['text'])}")
                        cursor = we

                    line_y = max(160, bottom_line_y - ((line_count - 1 - line_idx) * line_step))

                    # A single very long word could still be wider than the frame:
                    # shrink only that line so it keeps its side margins.
                    line_px = measure_px(" ".join(w["text"] for w in line_words))
                    fit = min(1.0, max_line_px / float(line_px))
                    fit_tag = ""
                    if fit < 0.999:
                        fit_tag = f"\\fscx{max(40, int(100 * fit))}\\fscy{max(40, int(scale_y * fit))}"

                    script.append(
                        f"Dialogue: 0,{ass_time(p_start)},{ass_time(p_end)},Caption,,{margin_l},{margin_r},0,,"
                        f"{{\\an5\\pos({width // 2},{line_y}){fit_tag}}}{''.join(parts)}"
                    )
        else:
            for p_idx, line_groups in enumerate(pages):
                page_words = [w for line in line_groups for w in line]
                if not page_words:
                    continue
                p_start = page_words[0]["start"] if p_idx == 0 else max(start, page_words[0]["start"])
                p_end = end if p_idx == len(pages) - 1 else max(p_start + 0.15, page_words[-1]["end"])
                if p_end <= p_start:
                    continue

                # Each line is pinned to the left margin so the block stays
                # left-aligned with a fixed line pitch, growing upwards.
                line_count = len(line_groups)
                bottom_y = height - margin_v
                for line_idx, line_words in enumerate(line_groups):
                    parts, cursor = [], p_start
                    for w_idx, w in enumerate(line_words):
                        ws = max(cursor, w["start"])
                        we = max(ws + 0.02, w["end"])
                        delay = max(0, round((ws - cursor) * 100))
                        if w_idx > 0:
                            parts.append(f"{{\\k{delay}}} ")
                        elif delay:
                            parts.append(f"{{\\k{delay}}}")
                        parts.append(f"{{\\k{max(1, round((we - ws) * 100))}}}{escape_ass_text(w['text'])}")
                        cursor = we

                    line_y = bottom_y - ((line_count - 1 - line_idx) * LANDSCAPE_CAPTION_LINE_STEP)
                    script.append(
                        f"Dialogue: 0,{ass_time(p_start)},{ass_time(p_end)},Caption,,0,0,0,,"
                        f"{{\\an1\\pos({margin_l},{line_y})\\blur1}}{''.join(parts)}"
                    )
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    with open(ass_path, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(script) + "\n")
    return ass_path


def is_ass_up_to_date(ass_path, caption_data, width, height):
    if not ass_path.is_file():
        return False
    expected_fp = compute_ass_fingerprint(caption_data, width, height)
    with open(ass_path, "r", encoding="utf-8-sig") as f:
        content = f.read()
    return (CAPTION_FORMAT_MARKER in content) and (f"; DataFingerprint: {expected_fp}" in content)


def escape_filter_path(path):
    path = str(Path(path).resolve()).replace("\\", "/")
    return path.replace(":", r"\:").replace("'", r"\'").replace(",", r"\,")


def build_video_from_segments(
    segment_paths,
    segment_durations,
    audio_path,
    output_path,
    effective_audio_duration,
    pace_factor,
    ass_path,
    width,
    height,
    music_path=None,
):
    count = len(segment_paths)
    if count != len(segment_durations) or count == 0:
        raise ValueError("Invalid segment paths or durations.")

    total_video_duration = max(effective_audio_duration, sum(segment_durations))
    min_scene_dur = min(segment_durations)
    transition = min(BASE_TRANSITION, max(0.25, min_scene_dur * 0.35))

    command = ["ffmpeg", "-y", "-hide_banner"]
    for seg in segment_paths:
        command.extend(["-i", str(seg)])

    audio_index = count
    command.extend(["-i", str(audio_path)])

    music_index = None
    if music_path:
        music_index = count + 1
        command.extend(["-stream_loop", "-1", "-i", str(music_path)])

    filters = []
    if count == 1:
        video_label = "[0:v]"
    else:
        previous_label = "[0:v]"
        elapsed = 0.0
        for index in range(1, count):
            output_label = f"[x{index}]"
            elapsed += max(0.1, segment_durations[index - 1] - transition)
            filters.append(
                f"{previous_label}[{index}:v]"
                f"xfade=transition=fade:duration={transition:.3f}:offset={elapsed:.3f}"
                f"{output_label}"
            )
            previous_label = output_label
        video_label = previous_label

    ass_filter_path = escape_filter_path(ass_path)
    font_directory = escape_filter_path(FONTS_DIR)

    filters.append(
        f"{video_label}"
        f"subtitles=filename='{ass_filter_path}':fontsdir='{font_directory}',"
        f"fps={FPS},format=yuv420p[vout]"
    )

    atempo_filter = build_atempo_filter(pace_factor)
    voice_chain = ["aresample=44100"]
    if atempo_filter:
        voice_chain.append(atempo_filter)
    voice_chain.extend([
        f"apad=whole_dur={total_video_duration:.3f}",
        f"atrim=duration={total_video_duration:.3f}",
        "asetpts=PTS-STARTPTS",
    ])

    if music_path:
        filters.append(
            f"[{music_index}:a]volume={MUSIC_VOLUME},aresample=44100,"
            f"atrim=duration={total_video_duration:.3f},asetpts=PTS-STARTPTS[music]"
        )
        filters.append(f"[{audio_index}:a]{','.join(voice_chain)}[voice]")
        filters.append(
            "[voice][music]amix=inputs=2:duration=first:dropout_transition=2,"
            f"atrim=duration={total_video_duration:.3f},asetpts=PTS-STARTPTS[aout]"
        )
    else:
        filters.append(f"[{audio_index}:a]{','.join(voice_chain)}[aout]")

    command.extend([
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF),
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-b:a", "192k",
        "-t", f"{total_video_duration:.3f}",
        "-movflags", "+faststart",
        str(output_path),
    ])

    run_command(command)
    return total_video_duration


def prepare_captions(data, video_id, story_output, story_json_path, width, height, pace_factor, force_regenerate=False):
    caption_path = story_output / "captions.json"
    if force_regenerate or not caption_path.exists():
        result = generate_caption_data(video_id, story_data=data, width=width, height=height)
        if not result:
            raise RuntimeError("Caption generator returned no data.")
        data["captions_generated"] = True
        save_json(story_json_path, data)

    caption_data = load_json(caption_path)
    if not caption_data.get("captions"):
        raise RuntimeError("captions.json contains no captions.")
    data["captions_generated"] = True
    return scale_caption_data_timing(caption_data, pace_factor)


def process_story(json_path, force_rerender=False):
    data = load_json(json_path)
    video_id = data.get("video_id", json_path.stem)
    title = data.get("title", video_id)

    story_output = OUTPUT_DIR / video_id
    final_path = story_output / "final_video.mp4"
    temp_path = story_output / "final_video.tmp.mp4"

    if not force_rerender and is_already_done(data, final_path):
        print(f"[SKIP] {video_id}: Already generated or uploaded.")
        return

    width, height = get_video_dimensions(data)
    pace_factor = get_pace_factor(data)
    print(f"[VIDEO SIZE] {width}x{height} | [PACE] {pace_factor:.2f}x")

    story_output.mkdir(parents=True, exist_ok=True)
    audio_path = story_output / "voiceover.mp3"
    timing_path = story_output / "timing.json"
    ass_path = story_output / "captions.ass"

    if not data.get("slides_generated") or not data.get("voiceover_generated"):
        print(f"[SKIP] {video_id}: Slides or voiceover not ready.")
        return

    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise FileNotFoundError(f"Voiceover is missing or empty: {audio_path}")

    scenes = data.get("scenes", [])
    if not scenes:
        raise RuntimeError("No scenes found in story JSON.")

    raw_audio_duration = get_audio_duration(audio_path)
    effective_audio_duration = raw_audio_duration / pace_factor
    base_durations = get_scene_durations(scenes, timing_path, effective_audio_duration, pace_factor=pace_factor)

    timeline_events = data.get("timeline_events") or []
    timeline_sprite, timeline_meta = build_timeline_sprite(video_id, timeline_events, output_width=width)

    all_place_cues = [
        cue for sc in scenes for cue in (sc.get("place_cues") or []) if "lat" in cue and "lon" in cue
    ]
    map_style = "dark_all" if (width > height and data.get("map_style") == "dark_all") else "voyager"
    
    map_style = (
        "dark_all"
        if data.get("map_style") == "dark_all"
        else "voyager"
    )

    scene_map_paths = {}

    # Long-form maps use the label-free basemap + dark pin/pill markers.
    if width > height:
        carto_style = "dark_nolabels" if map_style == "dark_all" else "voyager_nolabels"
        carto_markers = "pin"
    else:
        carto_style = map_style
        carto_markers = "plus"

    if os.environ.get("CARTO_API_KEY", "cb1_5sx1_1_c5ad7dbe635a0f086f58015c").strip():

        for map_scene in scenes:

            map_points, map_route = _extract_scene_map_data(
                map_scene
            )

            if map_points:

                try:
                    scene_map_paths[
                        str(map_scene.get("scene_id"))
                    ] = build_carto_scene_map(
                        video_id,
                        map_scene,
                        style=carto_style,
                        marker_style=carto_markers,
                    )

                except Exception as map_error:

                    print(
                        f"[MAP WARNING] Scene "
                        f"{map_scene.get('scene_id')}: "
                        f"{map_error}"
                    )

    else:

        if any(
            _extract_scene_map_data(sc)[0]
            for sc in scenes
        ):
            print(
                "[MAP WARNING] CARTO_API_KEY is not set; "
                "map overlays will be skipped."
            )

    min_scene_dur = min(base_durations)
    transition = min(BASE_TRANSITION, max(0.25, min_scene_dur * 0.35))

    seg_dir = story_output / "segments"
    if force_rerender and seg_dir.exists():
        shutil.rmtree(seg_dir)
    seg_dir.mkdir(parents=True, exist_ok=True)

    segment_paths = []
    segment_durations = []

    for idx, (scene, dur) in enumerate(zip(scenes, base_durations)):
        sid = int(scene.get("scene_id", idx + 1))
        seg_path = seg_dir / f"scene_{sid:02d}_seg.mp4"
        actual_dur = render_scene_segment(
            scene=scene,
            scene_duration=dur,
            story_output=story_output,
            seg_path=seg_path,
            width=width,
            height=height,
            scene_index=idx,
            transition=transition,
            is_last_scene=(idx == len(scenes) - 1),
            timeline_sprite_path=timeline_sprite,
            timeline_meta=timeline_meta,
            timeline_events=timeline_events,
            map_master_path=scene_map_paths.get(
                str(scene.get("scene_id"))
            ),
            map_pins_px=None,
        )
        segment_paths.append(seg_path)
        segment_durations.append(actual_dur)

    caption_data = prepare_captions(
        data, video_id, story_output, json_path,
        width=width, height=height, pace_factor=pace_factor, force_regenerate=force_rerender,
    )
    caption_data = shift_caption_data_for_scene_extensions(
        caption_data,
        scenes,
        base_durations,
        segment_durations,
        transition=transition,
    )

    if force_rerender or not is_ass_up_to_date(ass_path, caption_data, width, height):
        generate_ass_file(caption_data, ass_path, width=width, height=height)

    music_files = get_music_files()
    music_path = random.choice(music_files) if music_files else None

    data["video_generated"] = False
    save_json(json_path, data)
    if temp_path.exists():
        temp_path.unlink()

    try:
        expected_total = build_video_from_segments(
            segment_paths=segment_paths,
            segment_durations=segment_durations,
            audio_path=audio_path,
            output_path=temp_path,
            effective_audio_duration=effective_audio_duration,
            pace_factor=pace_factor,
            ass_path=ass_path,
            width=width,
            height=height,
            music_path=music_path,
        )

        if not temp_path.exists() or temp_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not create the video.")

        video_duration = get_video_duration(temp_path)
        if video_duration <= 0 or not has_audio_stream(temp_path):
            raise RuntimeError("Final video is invalid or missing audio.")

        if abs(video_duration - expected_total) > 1.5:
            raise RuntimeError(
                f"Video duration ({video_duration:.2f}s) does not match expected ({expected_total:.2f}s)."
            )

        temp_path.replace(final_path)
        data["captions_generated"] = True
        data["video_generated"] = True
        save_json(json_path, data)
        print(f"[SUCCESS] Video generated: {final_path} ({video_duration:.2f}s)")

    except Exception:
        data["video_generated"] = False
        save_json(json_path, data)
        if temp_path.exists():
            temp_path.unlink()
        raise


def main(filename=None, force_rerender=False, video_type=None):
    json_files = (
        get_story_files(filename, video_type)
        if filename
        else get_story_files(video_type=video_type)
    )
    if not json_files:
        print("[INFO] No JSON files found.")
        return

    pending_files = []
    for json_path in json_files:
        if not json_path.exists():
            continue
        try:
            data = load_json(json_path)
            video_id = data.get("video_id", json_path.stem)
            final_path = OUTPUT_DIR / video_id / "final_video.mp4"
            if not force_rerender and is_already_done(data, final_path):
                continue
            if not data.get("slides_generated") or not data.get("voiceover_generated"):
                continue
            pending_files.append(json_path)
        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    selected_files = pending_files[:MAX_VIDEOS_PER_RUN]
    if not selected_files:
        print("[INFO] No pending videos ready for generation.")
        return

    for json_path in selected_files:
        try:
            process_story(json_path, force_rerender=force_rerender)
        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")
            traceback.print_exc()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("filename", nargs="?", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--type", choices=["long", "shorts"], default=None)
    args = parser.parse_args()

    main(filename=args.filename, force_rerender=args.force, video_type=args.type)