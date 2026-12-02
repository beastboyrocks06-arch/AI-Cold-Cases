from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"


def get_story_files(filename=None, video_type=None):
    search_dir = DATA_DIR / video_type if video_type else DATA_DIR

    if filename:
        requested = Path(filename)
        path = requested if requested.is_absolute() else search_dir / requested

        if path.exists():
            return [path]

        matches = sorted(search_dir.rglob(requested.name))
        return matches[:1] if matches else [path]

    return sorted(search_dir.rglob("*.json"))


def find_story_file(video_id):
    filename = f"{video_id}.json"
    path = DATA_DIR / filename

    if path.exists():
        return path

    return next(iter(sorted(DATA_DIR.rglob(filename))), None)
