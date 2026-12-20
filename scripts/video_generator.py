import hashlib
import json
import math
import random
import re
import subprocess
import sys
from pathlib import Path
from story_data import get_story_files

from caption_generator import compute_fingerprint, generate_caption_data

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
MUSIC_DIR = BASE_DIR / "assets" / "music"
FONTS_DIR = BASE_DIR / "fonts"

SHORTS_WIDTH = 1080
SHORTS_HEIGHT = 1920

DOCUMENTARY_WIDTH = 1920
DOCUMENTARY_HEIGHT = 1080

FPS = 30

BASE_TRANSITION = 0.75
MUSIC_VOLUME = 0.11

# 0.92 slows narration ~8% so pacing is calm and clear while keeping voiceover/captions in sync.
DEFAULT_PACE_FACTOR = 0.92

VIDEO_CRF = 22
VIDEO_PRESET = "medium"

MAX_VIDEOS_PER_RUN = 1

CAPTION_FORMAT_MARKER = "; ColdCaseCaptionFormat: steady-karaoke-v6"

MUSIC_EXTENSIONS = {
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"
}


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
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ])

    try:
        duration = float(result.stdout.strip())
    except (ValueError, TypeError):
        result = run_command([
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ])
        duration = float(result.stdout.strip())

    if duration <= 0:
        raise RuntimeError("Voiceover has an invalid duration.")

    return duration


def get_video_duration(video_path):
    result = run_command([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ])
    return float(result.stdout.strip())


def has_audio_stream(video_path):
    result = run_command([
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_type",
        "-of", "csv=p=0",
        str(video_path),
    ])
    return "audio" in result.stdout.lower()


def get_music_files():
    if not MUSIC_DIR.exists():
        return []
    return [
        path for path in MUSIC_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in MUSIC_EXTENSIONS
    ]


def get_scene_images(scenes, story_output):
    images = []

    for scene in scenes:
        scene_id = scene.get("scene_id")
        if scene_id is None:
            raise ValueError("A scene is missing its scene_id.")

        image_path = story_output / f"scene_{int(scene_id):02d}.jpg"

        if not scene.get("image_generated"):
            raise RuntimeError(f"Scene {scene_id} is not marked as image_generated.")

        if not image_path.exists() or image_path.stat().st_size == 0:
            raise FileNotFoundError(f"Scene image is missing: {image_path}")

        images.append(image_path)

    if not images:
        raise RuntimeError("No scene images found.")

    return images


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
                    {
                        **item,
                        "start": float(item["start"]) * factor,
                        "end": float(item["end"]) * factor,
                    }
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
        print("[WARNING] Using narration word-count estimates.")
        return [
            effective_audio_duration * count / max(total_words, 1)
            for count in word_counts
        ]

    boundaries = [0.0]
    cumulative_words = 0

    for count in word_counts[:-1]:
        cumulative_words += count
        index = round(cumulative_words / total_words * len(timings))
        index = min(max(index, 0), len(timings) - 1)

        try:
            boundary = float(timings[index]["start"])
        except (KeyError, TypeError, ValueError):
            boundary = effective_audio_duration * cumulative_words / total_words

        boundary = min(max(boundary, boundaries[-1] + 0.1), effective_audio_duration)
        boundaries.append(boundary)

    boundaries.append(effective_audio_duration)

    durations = [boundaries[i + 1] - boundaries[i] for i in range(len(scenes))]

    if any(duration <= 0 for duration in durations):
        raise RuntimeError("Invalid scene durations calculated.")

    duration_sum = sum(durations)
    return [duration * effective_audio_duration / duration_sum for duration in durations]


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

    red = int(color[0:2], 16)
    green = int(color[2:4], 16)
    blue = int(color[4:6], 16)
    alpha = round((1 - max(0.0, min(1.0, opacity))) * 255)

    return f"&H{alpha:02X}{blue:02X}{green:02X}{red:02X}"


def escape_ass_text(text):
    text = str(text)
    return (
        text.replace("\\", "\\\\")
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\n", " ")
    )


def split_words_into_lines(
    clean_words,
    font_size,
    width,
    margin_l=90,
    margin_r=90,
    max_lines=2,
):
    safe_width = max(320, width - margin_l - margin_r)
    effective_font_size = max(32, int(font_size))
    max_chars_per_line = max(12, int(safe_width / (effective_font_size * 0.48)))

    lines = []
    current_line = []
    current_len = 0

    for word in clean_words:
        token = word["text"]
        added_len = len(token) if not current_line else len(token) + 1

        if current_line and (current_len + added_len > max_chars_per_line):
            lines.append(current_line)
            current_line = [word]
            current_len = len(token)
        else:
            current_line.append(word)
            current_len += added_len

    if current_line:
        lines.append(current_line)

    if len(lines) > max_lines:
        overflow_words = [w for group in lines[max_lines - 1 :] for w in group]
        lines = lines[: max_lines - 1] + [overflow_words]

    return lines


def compute_ass_fingerprint(caption_data, width, height):
    fp = caption_data.get("fingerprint") or compute_fingerprint(caption_data)
    return hashlib.sha256(
        f"{fp}:{width}x{height}:{CAPTION_FORMAT_MARKER}".encode("utf-8")
    ).hexdigest()[:16]


def resolve_font_file(font_filename):
    if font_filename:
        candidate = FONTS_DIR / font_filename
        if candidate.is_file():
            return candidate

    available = sorted(FONTS_DIR.glob("*.ttf")) if FONTS_DIR.exists() else []
    if available:
        print(f"[WARNING] Missing font '{font_filename}', using '{available[0].name}'.")
        return available[0]

    raise FileNotFoundError(f"Caption font missing: {FONTS_DIR / (font_filename or 'unknown.ttf')}")


def generate_ass_file(caption_data, ass_path, width, height):
    style = caption_data.get("style", {})
    captions = caption_data.get("captions", [])

    if not captions:
        raise ValueError("No captions found.")

    font_info = caption_data.get("font", {})
    requested_filename = font_info.get("filename", "")
    font_path = resolve_font_file(requested_filename)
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
    uppercase = bool(style.get("uppercase", width < height))

    is_landscape = width > height

    print(f"[CAPTION FONT] File: {font_filename}")
    print(f"[CAPTION FONT] ASS family: {font_name}")
    print(f"[CAPTION FONT] Exists: {font_path.exists()}")

    if is_landscape:
        alignment = 1
        margin_l = 120
        margin_r = 360
        margin_v = 115
        outline_width = max(3, int(style.get("outline_width", 3)))
        shadow = max(2, int(style.get("shadow", 2)))
    else:
        alignment = 2
        margin_l = 65
        margin_r = 65
        margin_v = 560  # Raises Shorts captions slightly
        outline_width = max(8, int(style.get("outline_width", 10)))
        shadow = max(4, int(style.get("shadow", 5)))

    base_col = ass_color(style.get("base_color", "#FFFFFF"))
    highlight_col = ass_color(style.get("highlight_color", "#FFD21F"))
    outline_col = ass_color("#05070A")
    ass_fp = compute_ass_fingerprint(caption_data, width, height)

    script = [
        "[Script Info]",
        "Title: Cold Case Captions",
        CAPTION_FORMAT_MARKER,
        f"; DataFingerprint: {ass_fp}",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, "
        "SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        (
            f"Style: Caption,{font_name},{font_size},"
            f"{base_col},{highlight_col},{outline_col},&H80000000,"
            f"{bold_flag},{italic_flag},0,0,100,85,0,0,"
            f"1,{outline_width},{shadow},{alignment},"
            f"{margin_l},{margin_r},{margin_v},1"
        ),  
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, "
        "MarginR, MarginV, Effect, Text",
    ]

    for caption in captions:
        words = caption.get("words", [])
        if not words:
            continue

        try:
            cap_start = float(caption["start"])
            cap_end = float(caption["end"])
        except (KeyError, TypeError, ValueError):
            continue

        clean_words = []
        for word in words:
            try:
                w_start = float(word["start"])
                w_end = float(word["end"])
                raw_text = str(word.get("text", "")).strip()
                text = raw_text.upper() if uppercase else raw_text
            except (KeyError, TypeError, ValueError):
                continue

            if text and w_end > w_start:
                clean_words.append({
                    "text": text,
                    "start": w_start,
                    "end": w_end,
                })

        if not clean_words:
            continue

        start = min(cap_start, clean_words[0]["start"])
        end = max(cap_end, clean_words[-1]["end"])
        if end <= start:
            continue

        line_groups = split_words_into_lines(
            clean_words,
            font_size=font_size,
            width=width,
            margin_l=margin_l,
            margin_r=margin_r,
            max_lines=2,
        )


        if width < height:
            # Shorts: position each caption line independently
            line_count = len(line_groups)
            font_size = int(style.get("font_size", 55))
            line_step = max(1, int(font_size * 0.78))
            bottom_line_y = height - margin_v - int(font_size * 0.55)

            for line_idx, line_words in enumerate(line_groups):
                karaoke_parts = []
                line_cursor = start

                for w in line_words:
                    w_start = max(line_cursor, w["start"])
                    w_end = max(w_start + 0.02, w["end"])

                    gap_cs = max(0, round((w_start - line_cursor) * 100))

                    # Always preserve a visible space between consecutive words
                    karaoke_parts.append(f"{{\\k{gap_cs}}} ")
                    dur_cs = max(1, round((w_end - w_start) * 100))
                    escaped = escape_ass_text(w["text"])
                    karaoke_parts.append(f"{{\\k{dur_cs}}}{escaped}")

                    line_cursor = w_end

                line_y = bottom_line_y - (
                    (line_count - 1 - line_idx) * line_step
                )

                positioned_text = (
                    f"{{\\an5\\pos({width // 2},{line_y})}}"
                    + "".join(karaoke_parts)
                )

                script.append(
                    f"Dialogue: 0,{ass_time(start)},{ass_time(end)},"
                    f"Caption,,0,0,0,,{positioned_text}"
                )

        else:
            # Keep existing documentary caption layout
            karaoke_parts = []
            cursor = start

            for line_idx, line_words in enumerate(line_groups):
                if line_idx > 0:
                    karaoke_parts.append(r"\N")

                for w_idx, w in enumerate(line_words):
                    w_start = max(cursor, w["start"])
                    w_end = max(w_start + 0.02, w["end"])

                    if w_idx > 0:
                        gap_cs = max(0, round((w_start - cursor) * 100))
                        karaoke_parts.append(f"{{\\k{gap_cs}}} ")

                    dur_cs = max(1, round((w_end - w_start) * 100))
                    escaped = escape_ass_text(w["text"])
                    karaoke_parts.append(f"{{\\k{dur_cs}}}{escaped}")

                    cursor = w_end

            script.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(end)},"
                f"Caption,,0,0,0,,{''.join(karaoke_parts)}"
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
    path = path.replace(":", r"\:")
    path = path.replace("'", r"\'")
    path = path.replace(",", r"\,")
    return path


def build_video(
    images,
    durations,
    audio_path,
    output_path,
    effective_audio_duration,
    pace_factor,
    ass_path,
    width,
    height,
    music_path=None,
):
    count = len(images)
    if count != len(durations):
        raise ValueError("Image and duration counts do not match.")
    if count == 0:
        raise ValueError("No images supplied to video generator.")

    min_scene_dur = min(durations)
    transition = min(BASE_TRANSITION, max(0.25, min_scene_dur * 0.35))

    command = ["ffmpeg", "-y", "-hide_banner"]

    for index, (image_path, duration) in enumerate(zip(images, durations)):
        segment_duration = duration + (transition if index < count - 1 else 0.0)
        command.extend([
            "-loop", "1",
            "-framerate", str(FPS),
            "-t", f"{segment_duration + 0.5:.3f}",
            "-i", str(image_path),
        ])

    audio_index = count
    command.extend(["-i", str(audio_path)])

    music_index = None
    if music_path:
        music_index = count + 1
        command.extend([
            "-stream_loop", "-1",
            "-i", str(music_path),
        ])

    filters = []

    for index, duration in enumerate(durations):
        segment_duration = duration + (transition if index < count - 1 else 0.0)
        frames = max(1, math.ceil(segment_duration * FPS))

        pan_dir = -1 if (index % 2 == 1) else 1
        zoom_expr = "min(zoom+0.00022,1.05)"
        x_expr = f"max(0,min(iw-iw/zoom,(iw-iw/zoom)/2+{pan_dir}*(iw-iw/zoom)*0.12*(on/{max(frames,1)})))"
        y_expr = "(ih-ih/zoom)/2"

        filters.append(
            f"[{index}:v]"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},"
            f"zoompan="
            f"z='{zoom_expr}':"
            f"x='{x_expr}':"
            f"y='{y_expr}':"
            f"d={frames}:"
            f"s={width}x{height}:"
            f"fps={FPS},"
            f"setsar=1,"
            f"settb=AVTB,"
            f"setpts=PTS-STARTPTS"
            f"[v{index}]"
        )

    if count == 1:
        video_label = "[v0]"
    else:
        previous_label = "[v0]"
        elapsed = 0.0

        for index in range(1, count):
            output_label = f"[x{index}]"
            elapsed += durations[index - 1]

            filters.append(
                f"{previous_label}[v{index}]"
                f"xfade=transition=fade:"
                f"duration={transition:.3f}:"
                f"offset={elapsed:.3f}"
                f"{output_label}"
            )
            previous_label = output_label

        video_label = previous_label

    ass_filter_path = escape_filter_path(ass_path)
    font_directory = escape_filter_path(FONTS_DIR)

    filters.append(
        f"{video_label}"
        f"subtitles=filename='{ass_filter_path}':"
        f"fontsdir='{font_directory}',"
        f"trim=duration={effective_audio_duration:.3f},"
        f"setpts=PTS-STARTPTS,"
        f"fps={FPS},"
        f"format=yuv420p"
        f"[vout]"
    )

    atempo_filter = build_atempo_filter(pace_factor)
    voice_chain = ["aresample=44100"]
    if atempo_filter:
        voice_chain.append(atempo_filter)
    voice_chain.extend([
        f"atrim=duration={effective_audio_duration:.3f}",
        "asetpts=PTS-STARTPTS",
    ])

    if music_path:
        filters.append(
            f"[{music_index}:a]"
            f"volume={MUSIC_VOLUME},"
            f"aresample=44100,"
            f"atrim=duration={effective_audio_duration:.3f},"
            f"asetpts=PTS-STARTPTS[music]"
        )
        filters.append(
            f"[{audio_index}:a]"
            f"{','.join(voice_chain)}[voice]"
        )
        filters.append(
            "[voice][music]"
            "amix=inputs=2:duration=first:dropout_transition=2,"
            f"atrim=duration={effective_audio_duration:.3f},"
            "asetpts=PTS-STARTPTS[aout]"
        )
    else:
        filters.append(
            f"[{audio_index}:a]"
            f"{','.join(voice_chain)}[aout]"
        )

    command.extend([
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", VIDEO_PRESET,
        "-crf", str(VIDEO_CRF),
        "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-c:a", "aac",
        "-b:a", "192k",
        "-t", f"{effective_audio_duration:.3f}",
        "-movflags", "+faststart",
        str(output_path),
    ])

    run_command(command)


def prepare_captions(data, video_id, story_output, story_json_path, width, height, pace_factor, force_regenerate=False):
    caption_path = story_output / "captions.json"

    if force_regenerate or not caption_path.exists():
        print("[CAPTIONS] Generating caption data...")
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

    if not data.get("slides_generated"):
        print(f"[SKIP] {video_id}: Slides are not generated.")
        return

    if not data.get("voiceover_generated"):
        print(f"[SKIP] {video_id}: Voiceover is not generated.")
        return

    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise FileNotFoundError(f"Voiceover is missing or empty: {audio_path}")

    scenes = data.get("scenes", [])
    if not scenes:
        raise RuntimeError("No scenes found in story JSON.")

    images = get_scene_images(scenes, story_output)

    print(f"\n[VIDEO] Processing: {title}")
    print(f"[ID] {video_id}")

    raw_audio_duration = get_audio_duration(audio_path)
    effective_audio_duration = raw_audio_duration / pace_factor
    print(
        f"[VOICE] Raw: {raw_audio_duration:.2f}s -> "
        f"Paced ({pace_factor:.2f}x): {effective_audio_duration:.2f}s"
    )

    durations = get_scene_durations(
        scenes,
        timing_path,
        effective_audio_duration,
        pace_factor=pace_factor,
    )

    caption_data = prepare_captions(
        data,
        video_id,
        story_output,
        json_path,
        width=width,
        height=height,
        pace_factor=pace_factor,
        force_regenerate=force_rerender,
    )

    ass_up_to_date = is_ass_up_to_date(ass_path, caption_data, width, height)
    if force_rerender or not ass_up_to_date:
        generate_ass_file(caption_data, ass_path, width=width, height=height)

    print(
        f"[CAPTIONS] Style: {caption_data.get('style_name', 'custom')} "
        f"(size={caption_data.get('style', {}).get('font_size')})"
    )
    print(f"[CAPTIONS] Font: {caption_data.get('font', {}).get('filename', 'Arial')}")
    print(f"[CAPTIONS] Count: {len(caption_data['captions'])}")

    music_files = get_music_files()
    music_path = random.choice(music_files) if music_files else None

    if music_path:
        print(f"[MUSIC] Selected: {music_path.relative_to(BASE_DIR)}")
    else:
        print("[MUSIC] No music found. Using narration only.")

    data["video_generated"] = False
    save_json(json_path, data)

    if temp_path.exists():
        temp_path.unlink()

    try:
        build_video(
            images=images,
            durations=durations,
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
        if video_duration <= 0:
            raise RuntimeError("Final video has invalid duration.")

        if not has_audio_stream(temp_path):
            raise RuntimeError("Final video has no audio stream.")

        if abs(video_duration - effective_audio_duration) > 1.0:
            raise RuntimeError(
                f"Video duration ({video_duration:.2f}s) does not "
                f"match paced voiceover ({effective_audio_duration:.2f}s)."
            )

        temp_path.replace(final_path)

        data["captions_generated"] = True
        data["video_generated"] = True
        save_json(json_path, data)

        print(f"[SUCCESS] Video generated: {final_path}")
        print(f"[INFO] Video duration: {video_duration:.2f}s")
        print("[INFO] Narration audio verified.")
        print("[INFO] Caption overlay rendered.")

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
            print(f"[ERROR] JSON file not found: {json_path}")
            continue

        try:
            data = load_json(json_path)
            video_id = data.get("video_id", json_path.stem)
            final_path = OUTPUT_DIR / video_id / "final_video.mp4"

            if not force_rerender and is_already_done(data, final_path):
                continue

            if not data.get("slides_generated"):
                continue

            if not data.get("voiceover_generated"):
                continue

            pending_files.append(json_path)

        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    selected_files = pending_files[:MAX_VIDEOS_PER_RUN]

    if not selected_files:
        print("[INFO] No pending videos ready for generation.")
        return

    print(
        f"Processing {len(selected_files)} videos "
        f"(maximum {MAX_VIDEOS_PER_RUN} per run, type={video_type})."
    )

    for json_path in selected_files:
        try:
            process_story(json_path, force_rerender=force_rerender)
        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    print("\nVideo generation process completed.")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("filename", nargs="?", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--type", choices=["long", "shorts"], default=None)

    args = parser.parse_args()

    main(
        filename=args.filename,
        force_rerender=args.force,
        video_type=args.type
    )
