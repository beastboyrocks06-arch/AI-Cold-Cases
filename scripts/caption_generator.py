import hashlib
import json
import re
import sys
from pathlib import Path
from story_data import find_story_file, get_story_files

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
FONTS_DIR = BASE_DIR / "fonts"

MAX_STORIES_PER_RUN = 3

SHORT_STYLE_NAMES = [
    "hormozi_retainer",
    "streamer_dynamic",
]

DEFAULT_SHORT_STYLE = "streamer_dynamic"
LONG_STYLE_NAME = "cinematic_documentary"

# Consistent caption styles
CAPTION_STYLES = {
    "streamer_dynamic": {
        "mode": "shorts",
        "base_font_size": 210,
        "uppercase": True,
        "base_color": "#FFFFFF",
        "highlight_color": "#18A0FB",
        "outline_color": "#000000",
        "outline_width": 10,
        "shadow": 5,
        "bold": True,
        "italic": False,
        "pop_effect": True,
        "position": "lower_center",
        "font_candidates": [
            "Bangers-Regular.ttf",
        ],
    },
    "hormozi_retainer": {
        "mode": "shorts",
        "base_font_size": 210,
        "uppercase": True,
        "base_color": "#FFFFFF",
        "highlight_color": "#FFD21F",
        "outline_color": "#000000",
        "outline_width": 10,
        "shadow": 5,
        "bold": True,
        "italic": False,
        "pop_effect": True,
        "position": "lower_center",
        "font_candidates": [
            "Bangers-Regular.ttf",
        ],
    },

    "cinematic_documentary": {
        "mode": "long",
        "base_font_size": 52,
        "uppercase": False,
        "base_color": "#F4F4F4",
        "highlight_color": "#F5D98E",
        "outline_color": "#0A0C10",
        "outline_width": 3,
        "shadow": 2,
        "bold": False,
        "italic": False,
        "pop_effect": False,
        "position": "lower_third",
        "font_candidates": [
            "Lato-Regular.ttf",
            "Lato-Bold.ttf",
        ],
    },
}


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(".tmp")

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    temp_path.replace(path)


def is_long_form(story_data, width=1080, height=1920):
    aspect_ratio = str(
        (story_data or {}).get("aspect_ratio", "")
    ).strip()

    return aspect_ratio == "16:9" or width > height


def select_style(story_data=None, width=1080, height=1920):
    story_data = story_data or {}

    long_video = is_long_form(
        story_data,
        width=width,
        height=height,
    )

    if long_video:
        name = LONG_STYLE_NAME
    else:
        requested = str(
            story_data.get("caption_style", DEFAULT_SHORT_STYLE)
        ).strip()

        name = (
            requested
            if requested in SHORT_STYLE_NAMES
            else DEFAULT_SHORT_STYLE
        )

    style = CAPTION_STYLES[name].copy()

    style["font_size"] = compute_caption_font_size(
        style,
        story_data,
        width,
        height,
    )

    return name, style


def compute_caption_font_size(style_cfg, story_data, width, height):
    base_size = float(style_cfg.get("base_font_size", 64))

    if is_long_form(story_data, width=width, height=height):
        return 46

    # Big, bold Shorts captions (portrait only; long-form returned above).
    return max(145, min(220, round(base_size)))

def select_font(style_cfg=None, story_data=None, width=1080, height=1920):
    candidates = list(
        (style_cfg or {}).get("font_candidates") or []
    )

    for filename in candidates:
        path = FONTS_DIR / filename

        if path.is_file():
            return path

    # Deterministic fallback: never choose a random font.
    available = sorted(FONTS_DIR.glob("*.ttf"))

    if available:
        print(
            f"[WARNING] Preferred caption fonts unavailable. "
            f"Using {available[0].name}"
        )
        return available[0]

    raise FileNotFoundError(
        f"No TTF fonts found in {FONTS_DIR}. "
        "Install Anton, Impact or Montserrat Black."
    )


def load_word_timings(path):
    timings = load_json(path)

    if not isinstance(timings, list):
        raise ValueError("timing.json must contain a list.")

    words = []
    previous_end = 0.0

    for item in timings:
        word = re.sub(
            r"\s+",
            " ",
            str(item.get("word", ""))
        ).strip()

        if not word:
            continue

        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue

        if start < 0 or end <= start:
            continue

        # Keep timings chronological without changing valid word durations.
        start = max(start, previous_end)

        if end <= start:
            continue

        words.append({
            "text": word,
            "start": round(start, 4),
            "end": round(end, 4),
        })

        previous_end = end

    if not words:
        raise ValueError("No valid word timings found.")

    return words


def create_caption(words, uppercase=True):
    phrase = " ".join(
        item["text"] for item in words
    )

    return {
        "start": round(words[0]["start"], 3),
        "end": round(words[-1]["end"], 3),
        "text": phrase.upper() if uppercase else phrase,
        "words": [
            {
                "text": (
                    item["text"].upper()
                    if uppercase
                    else item["text"]
                ),
                "start": round(item["start"], 3),
                "end": round(item["end"], 3),
            }
            for item in words
        ],
    }


def build_captions(
    words,
    max_words=5,
    max_duration=2.6,
    uppercase=True,
):
    captions = []
    current = []

    for index, item in enumerate(words):
        current.append(item)

        next_word = (
            words[index + 1]
            if index + 1 < len(words)
            else None
        )

        duration = (
            current[-1]["end"] - current[0]["start"]
        )

        current_text = current[-1]["text"]
        sentence_end = current_text.endswith(
            (".", "?", "!", ";", ":")
        )

        word_limit = len(current) >= max_words

        duration_limit = (
            duration >= max_duration
            or (
                next_word is not None
                and next_word["end"] - current[0]["start"]
                > max_duration
            )
        )

        if (
            sentence_end
            or word_limit
            or duration_limit
            or next_word is None
        ):
            captions.append(
                create_caption(
                    current,
                    uppercase=uppercase,
                )
            )
            current = []

    return captions


def compute_fingerprint(payload):
    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")

    return hashlib.sha256(raw).hexdigest()[:16]


def generate_caption_data(
    video_id,
    story_data=None,
    width=1080,
    height=1920,
):
    story_dir = OUTPUT_DIR / video_id
    timing_path = story_dir / "timing.json"
    caption_path = story_dir / "captions.json"

    if not timing_path.exists():
        raise FileNotFoundError(
            f"Missing timing file: {timing_path}"
        )

    if story_data is None:
        story_json_path = find_story_file(video_id)
        story_data = (
            load_json(story_json_path)
            if story_json_path
            else {}
        )

    aspect_ratio = str(
        story_data.get("aspect_ratio", "")
    ).strip()

    if aspect_ratio == "16:9":
        width, height = 1920, 1080
    elif aspect_ratio == "9:16":
        width, height = 1080, 1920

    words = load_word_timings(timing_path)

    style_name, style = select_style(
        story_data,
        width,
        height,
    )

    font_path = select_font(
        style_cfg=style,
        story_data=story_data,
        width=width,
        height=height,
    )

    long_video = is_long_form(
        story_data,
        width=width,
        height=height,
    )

    uppercase = bool(style["uppercase"])

    # Documentary and Shorts have independent timing/grouping.
    if long_video:
        max_words = 8
        max_duration = 3.6
    else:
        max_words = 4
        max_duration = 2.2

    captions = build_captions(
        words,
        max_words=max_words,
        max_duration=max_duration,
        uppercase=uppercase,
    )

    if not captions:
        raise ValueError("No captions generated.")

    clean_style = {
        key: value
        for key, value in style.items()
        if key != "font_candidates"
    }

    fingerprint = compute_fingerprint({
        "video_id": video_id,
        "width": width,
        "height": height,
        "style_name": style_name,
        "font": font_path.name,
        "style": clean_style,
        "captions": captions,
    })

    result = {
        "video_id": video_id,
        "width": width,
        "height": height,
        "style_name": style_name,
        "font": {
            "filename": font_path.name,
            "path": str(font_path.resolve()),
        },
        "style": clean_style,
        "fingerprint": fingerprint,
        "caption_count": len(captions),
        "captions": captions,
    }

    save_json(caption_path, result)

    print(f"[STYLE] {style_name}")
    print(f"[FONT] {font_path.name}")
    print(f"[FONT SIZE] {style['font_size']}")
    print(f"[HIGHLIGHT] {style['highlight_color']}")
    print(f"[CAPTIONS] {len(captions)}")

    return result


def process_story(json_path, force=False):
    data = load_json(json_path)
    video_id = data.get("video_id", json_path.stem)

    if not data.get("voiceover_generated"):
        print(f"[SKIP] {video_id}: Voiceover not generated.")
        return

    caption_path = OUTPUT_DIR / video_id / "captions.json"

    if (
        not force
        and data.get("captions_generated")
        and caption_path.exists()
    ):
        print(f"[SKIP] {video_id}: Captions already exist.")
        return

    try:
        result = generate_caption_data(
            video_id,
            story_data=data,
        )

        data["captions_generated"] = True
        save_json(json_path, data)

        print(f"[SUCCESS] {video_id}")
        print(f"[STYLE] {result['style_name']}")
        print(f"[FONT] {result['font']['filename']}")

    except Exception as e:
        data["captions_generated"] = False
        save_json(json_path, data)
        print(f"[ERROR] {json_path.name}: {e}")


def main(filename=None, force=False):
    json_files = (
        get_story_files(filename)
        if filename
        else get_story_files()
    )

    pending = []

    for path in json_files:
        if not path.exists():
            print(f"[ERROR] Missing JSON: {path}")
            continue

        try:
            data = load_json(path)
            video_id = data.get("video_id", path.stem)

            if not data.get("voiceover_generated"):
                continue

            caption_path = (
                OUTPUT_DIR / video_id / "captions.json"
            )

            if (
                not force
                and data.get("captions_generated")
                and caption_path.exists()
            ):
                continue

            pending.append(path)

        except Exception as e:
            print(f"[ERROR] {path.name}: {e}")

    selected = pending[:MAX_STORIES_PER_RUN]

    if not selected:
        print("[INFO] No stories waiting for captions.")
        return

    print(
        f"Processing {len(selected)} stories "
        f"(maximum {MAX_STORIES_PER_RUN})."
    )

    for path in selected:
        process_story(path, force=force)

    print("\nCaption generation completed.")


if __name__ == "__main__":
    args = sys.argv[1:]

    force = "--force" in args
    filenames = [
        arg for arg in args
        if not arg.startswith("--")
    ]

    filename = filenames[0] if filenames else None

    main(filename, force=force)