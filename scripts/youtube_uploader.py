
import json
import os
import time
import argparse
from datetime import datetime, timezone
from pathlib import Path
from io import BytesIO

from PIL import Image, ImageOps
from story_data import get_story_files

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload
from googleapiclient.errors import HttpError

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
CONFIG_DIR = BASE_DIR / "config"

CLIENT_SECRET_FILE = CONFIG_DIR / "client_secret.json"
TOKEN_FILE = CONFIG_DIR / "coldcase_token.json"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly"
]

PRIVACY_STATUS = os.getenv("YOUTUBE_PRIVACY_STATUS", "public")
CHUNK_SIZE = 8 * 1024 * 1024
MAX_UPLOADS_PER_RUN = 1
PROCESSING_POLL_INTERVAL = 10
MAX_PROCESSING_WAIT_SECONDS = 600
MAX_THUMBNAIL_BYTES = 1_900_000  # Keep safely below YouTube's 2 MB limit.
THUMBNAIL_MAX_SIZE = (1280, 720)

CATEGORY_IDS = {
    "film": "1",
    "autos": "2",
    "music": "10",
    "sports": "17",
    "travel": "19",
    "gaming": "20",
    "people": "22",
    "comedy": "23",
    "entertainment": "24",
    "mystery": "24",
    "news": "25",
    "politics": "25",
    "education": "27",
    "science": "28",
    "technology": "28",
    "howto": "26"
}


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    temp_path = path.with_suffix(".tmp")

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    temp_path.replace(path)


def get_credentials():
    try:
        token_json = os.getenv("YOUTUBE_TOKEN_JSON")

        if token_json:
            credentials = Credentials.from_authorized_user_info(
                json.loads(token_json),
                SCOPES
            )

        elif TOKEN_FILE.exists():
            credentials = Credentials.from_authorized_user_file(
                str(TOKEN_FILE),
                SCOPES
            )

        else:
            print(
                "[AUTH ERROR] YouTube token not found. Provide "
                "YOUTUBE_TOKEN_JSON or config/coldcase_token.json."
            )
            return None

        if credentials.expired:
            if not credentials.refresh_token:
                print(
                    "[AUTH ERROR] YouTube token expired and has no refresh "
                    "token. Generate a valid token manually."
                )
                return None

            credentials.refresh(Request())

            if not token_json:
                with open(TOKEN_FILE, "w", encoding="utf-8") as f:
                    f.write(credentials.to_json())

            print("[AUTH] YouTube token refreshed.")

        if not credentials.valid:
            print("[AUTH ERROR] YouTube credentials are invalid.")
            return None

        return credentials
    except Exception as e:
        print(f"[AUTH ERROR] Could not load YouTube credentials: {e}")
        return None


def get_youtube_service():
    credentials = get_credentials()

    if credentials is None:
        return None

    try:
        return build(
            "youtube",
            "v3",
            credentials=credentials,
            cache_discovery=False
        )
    except Exception as e:
        print(f"[AUTH ERROR] Could not initialize YouTube API: {e}")
        return None


def get_category_id(data):
    custom_category = data.get("youtube_category_id")

    if custom_category:
        return str(custom_category)

    category = str(data.get("category", "entertainment")).lower().strip()

    return CATEGORY_IDS.get(category, "24")


def prepare_tags(tags):
    if not isinstance(tags, list):
        return []

    result = []
    remaining = 500

    for tag in tags:
        tag = str(tag).strip()

        if not tag:
            continue

        separator_length = 1 if result else 0
        available = remaining - separator_length

        if available <= 0:
            break

        tag = tag[:available]
        result.append(tag)
        remaining -= len(tag) + separator_length

    return result


def find_thumbnail(story_output):
    for filename in ("thumbnail.png", "thumbnail.jpg", "thumbnail.jpeg"):
        thumbnail_path = story_output / filename
        if thumbnail_path.is_file():
            return thumbnail_path

    return None


def prepare_thumbnail(thumbnail_path):
    """Convert a thumbnail to JPEG and compress it below YouTube's 2 MB limit."""
    try:
        with Image.open(thumbnail_path) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")

        # Keep the original aspect ratio and fit within YouTube's recommended size.
        image.thumbnail(THUMBNAIL_MAX_SIZE, Image.Resampling.LANCZOS)

        # Try progressively lower JPEG quality first.
        for quality in (90, 85, 80, 75, 70, 65, 60, 55, 50, 45):
            buffer = BytesIO()
            image.save(
                buffer,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True
            )
            size = buffer.tell()
            if size <= MAX_THUMBNAIL_BYTES:
                buffer.seek(0)
                print(
                    f"[THUMBNAIL] Compressed {thumbnail_path.name}: "
                    f"{size / 1024:.1f} KB (JPEG quality {quality})."
                )
                return buffer

        # If quality reduction is not enough, reduce dimensions and retry.
        while max(image.size) > 640:
            new_size = (
                max(1, int(image.width * 0.85)),
                max(1, int(image.height * 0.85))
            )
            image = image.resize(new_size, Image.Resampling.LANCZOS)

            for quality in (75, 65, 55, 45):
                buffer = BytesIO()
                image.save(
                    buffer,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                    progressive=True
                )
                size = buffer.tell()
                if size <= MAX_THUMBNAIL_BYTES:
                    buffer.seek(0)
                    print(
                        f"[THUMBNAIL] Resized and compressed thumbnail: "
                        f"{image.width}x{image.height}, {size / 1024:.1f} KB."
                    )
                    return buffer

        raise ValueError("Could not compress thumbnail below the 1.9 MB safety limit.")

    except Exception as e:
        raise RuntimeError(f"Thumbnail preparation failed: {e}") from e


def upload_thumbnail(youtube, video_id, thumbnail_path):
    try:
        if not thumbnail_path.is_file():
            print(f"[THUMBNAIL ERROR] File not found: {thumbnail_path}")
            return False

        thumbnail_buffer = prepare_thumbnail(thumbnail_path)
        media = MediaIoBaseUpload(
            thumbnail_buffer,
            mimetype="image/jpeg",
            resumable=False
        )

        youtube.thumbnails().set(
            videoId=video_id,
            media_body=media
        ).execute()

        print(f"[THUMBNAIL] YouTube accepted thumbnail for {video_id}.")
        return True

    except HttpError as e:
        print(f"[THUMBNAIL ERROR] YouTube rejected thumbnail for {video_id}: {e}")
        return False
    except Exception as e:
        print(f"[THUMBNAIL ERROR] Could not upload thumbnail for {video_id}: {e}")
        return False


def wait_for_video_processing(youtube, video_id):
    deadline = time.monotonic() + MAX_PROCESSING_WAIT_SECONDS

    while True:
        try:
            response = youtube.videos().list(
                part="processingDetails",
                id=video_id
            ).execute()
            videos = response.get("items", [])
        except Exception as e:
            print(
                f"[THUMBNAIL ERROR] Could not check processing status "
                f"for {video_id}: {e}"
            )
            return False

        if not videos:
            print(
                f"[THUMBNAIL ERROR] YouTube video {video_id} was not found "
                "while waiting for processing."
            )
            return False

        try:
            status = videos[0].get(
                "processingDetails", {}
            ).get("processingStatus")
        except Exception as e:
            print(
                f"[THUMBNAIL ERROR] Could not read processing status "
                f"for {video_id}: {e}"
            )
            return False

        if status == "succeeded":
            return True

        if status in ("failed", "terminated"):
            print(
                f"[THUMBNAIL ERROR] YouTube video processing ended with "
                f"status: {status}."
            )
            return False

        if status != "processing":
            print(
                f"[THUMBNAIL ERROR] Unexpected YouTube video processing "
                f"status: {status!r}."
            )
            return False

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            print(
                f"[THUMBNAIL ERROR] YouTube video {video_id} was still "
                f"processing after {MAX_PROCESSING_WAIT_SECONDS} seconds."
            )
            return False

        try:
            time.sleep(min(PROCESSING_POLL_INTERVAL, remaining))
        except Exception as e:
            print(
                f"[THUMBNAIL ERROR] Waiting for video processing failed: "
                f"{e}"
            )
            return False


def process_thumbnail(json_path, youtube, data, video_id, story_output):
    if not isinstance(data, dict):
        print(f"[THUMBNAIL ERROR] Invalid story data for {video_id}.")
        return False

    if data.get("thumbnail_uploaded"):
        return True

    try:
        thumbnail_path = find_thumbnail(story_output)
    except Exception as e:
        print(f"[THUMBNAIL ERROR] Could not find thumbnail for {video_id}: {e}")
        return False

    if thumbnail_path is None:
        return False

    youtube_id = data.get("youtube_id")

    if not youtube_id:
        print(f"[THUMBNAIL ERROR] YouTube ID is missing for {video_id}.")
        return False

    if not wait_for_video_processing(youtube, youtube_id):
        return False

    if not upload_thumbnail(youtube, youtube_id, thumbnail_path):
        return False

    try:
        data["thumbnail_uploaded"] = True
        data["thumbnail_uploaded_at"] = datetime.now(timezone.utc).isoformat()
        save_json(json_path, data)
    except Exception as e:
        print(f"[THUMBNAIL ERROR] Could not save upload state for {video_id}: {e}")
        return False

    print(f"[THUMBNAIL] Uploaded: {thumbnail_path.name} for {video_id}")
    return True


def upload_video(youtube, video_path, data):
    try:
        if not isinstance(data, dict):
            print("[UPLOAD ERROR] Invalid story data.")
            return None

        title = str(data.get("title", "Untitled Video")).strip()
        description = str(data.get("description", "")).strip()

        if not title:
            print("[UPLOAD ERROR] Video title is empty.")
            return None

        title = title[:100]
        description = description[:5000]
        tags = prepare_tags(data.get("tags", []))

        snippet = {
            "title": title,
            "description": description,
            "categoryId": get_category_id(data)
        }

        if tags:
            snippet["tags"] = tags

        body = {
            "snippet": snippet,
            "status": {
                "privacyStatus": PRIVACY_STATUS,
                "selfDeclaredMadeForKids": False
            }
        }

        media = MediaFileUpload(
            str(video_path),
            mimetype="video/mp4",
            chunksize=CHUNK_SIZE,
            resumable=True
        )

        request = youtube.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media
        )
    except Exception as e:
        print(f"[UPLOAD ERROR] Could not prepare video upload: {e}")
        return None

    response = None
    retry_count = 0

    while response is None:
        try:
            status, response = request.next_chunk()

            if status:
                print(
                    f"[UPLOAD] Progress: "
                    f"{int(status.progress() * 100)}%"
                )

            retry_count = 0

        except HttpError as e:
            print(f"[YOUTUBE ERROR] Video upload failed: {e}")
            return None

        except Exception as e:
            retry_count += 1

            if retry_count > 5:
                print(f"[UPLOAD ERROR] Upload failed after retries: {e}")
                return None

            wait_time = min(2 ** retry_count, 60)

            print(
                f"[WARNING] Upload interrupted: {e}. "
                f"Retrying in {wait_time} seconds..."
            )

            try:
                time.sleep(wait_time)
            except Exception as sleep_error:
                print(f"[UPLOAD ERROR] Retry wait failed: {sleep_error}")
                return None

    try:
        uploaded_id = response.get("id")
    except Exception as e:
        print(f"[UPLOAD ERROR] Could not read YouTube response: {e}")
        return None

    if not uploaded_id:
        print("[UPLOAD ERROR] YouTube did not return a video ID.")
        return None

    return uploaded_id


def process_video(json_path, youtube):
    try:
        data = load_json(json_path)
    except Exception as e:
        print(f"[ERROR] Could not read {json_path.name}: {e}")
        return

    if not isinstance(data, dict):
        print(f"[ERROR] Invalid story data in {json_path.name}.")
        return

    video_id = str(data.get("video_id", json_path.stem))

    if data.get("uploaded"):
        print(f"[SKIP] {video_id}: Already uploaded.")
        return

    if not data.get("video_generated"):
        print(f"[SKIP] {video_id}: Video is not generated.")
        return

    final_path = OUTPUT_DIR / video_id / "final_video.mp4"
    story_output = OUTPUT_DIR / video_id
    try:
        story_output.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"[ERROR] Could not create output folder for {video_id}: {e}")
        return

    try:
        if not final_path.exists() or final_path.stat().st_size == 0:
            print(f"[ERROR] {video_id}: final_video.mp4 is missing.")
            return
    except Exception as e:
        print(f"[ERROR] Could not check video file for {video_id}: {e}")
        return

    if data.get("youtube_id"):
        print(
            f"[WARNING] {video_id}: YouTube ID already exists "
            f"({data['youtube_id']}), but uploaded is false."
        )
        print("[WARNING] Check YouTube Studio before retrying.")
        return

    print(f"\n[UPLOAD] Starting: {video_id}")
    print(f"[UPLOAD] File: {final_path}")

    try:
        uploaded_id = upload_video(
            youtube,
            final_path,
            data
        )

        if not uploaded_id:
            return

        data["youtube_id"] = uploaded_id
        data["video_url"] = (
            f"https://www.youtube.com/watch?v={uploaded_id}"
        )
        data["uploaded_at"] = datetime.now(timezone.utc).isoformat()
        data["uploaded"] = True

        save_json(json_path, data)

        print(f"[SUCCESS] Uploaded: {video_id}")
        print(f"[YOUTUBE] {data['video_url']}")

        process_thumbnail(
            json_path,
            youtube,
            data,
            video_id,
            story_output
        )

    except HttpError as e:
        print(f"[YOUTUBE ERROR] {video_id}: {e}")

    except Exception as e:
        print(f"[ERROR] {video_id}: {e}")


def main(filename=None, video_type=None):
    try:
        json_files = get_story_files(filename, video_type)
    except Exception as e:
        print(f"[ERROR] Could not find story JSON files: {e}")
        return

    if not json_files:
        print("[INFO] No JSON files found.")
        return

    pending_files = []
    pending_thumbnail_files = []

    for json_path in json_files:
        try:
            if not json_path.exists():
                print(f"[ERROR] JSON file not found: {json_path}")
                continue

            data = load_json(json_path)
            if not isinstance(data, dict):
                print(f"[ERROR] Invalid story data in {json_path.name}.")
                continue

            video_id = str(data.get("video_id", json_path.stem))
            story_output = OUTPUT_DIR / video_id
            story_output.mkdir(parents=True, exist_ok=True)

            if data.get("uploaded"):
                if (
                    data.get("youtube_id")
                    and not data.get("thumbnail_uploaded")
                    and find_thumbnail(story_output)
                ):
                    pending_thumbnail_files.append(json_path)
                continue

            if not data.get("video_generated"):
                continue

            final_path = OUTPUT_DIR / video_id / "final_video.mp4"

            try:
                if not final_path.exists() or final_path.stat().st_size == 0:
                    print(f"[SKIP] {video_id}: Final video is missing.")
                    continue
            except Exception as e:
                print(f"[ERROR] Could not check video file for {video_id}: {e}")
                continue

            if data.get("youtube_id"):
                print(
                    f"[WARNING] {video_id}: Existing YouTube ID "
                    f"{data['youtube_id']}. Check YouTube Studio."
                )
                continue

            pending_files.append(json_path)

        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    selected_files = pending_files[:MAX_UPLOADS_PER_RUN]

    if not selected_files and not pending_thumbnail_files:
        print("[INFO] No pending videos ready for upload.")
        return

    if selected_files:
        print(
            f"[INFO] Uploading {len(selected_files)} videos "
            f"(maximum {MAX_UPLOADS_PER_RUN} per run)."
        )

    try:
        youtube = get_youtube_service()
    except Exception as e:
        print(f"[AUTH ERROR] Could not initialize YouTube API: {e}")
        return

    if youtube is None:
        return

    for json_path in pending_thumbnail_files:
        try:
            data = load_json(json_path)
            if not isinstance(data, dict):
                print(f"[THUMBNAIL ERROR] Invalid story data in {json_path.name}.")
                continue

            video_id = str(data.get("video_id", json_path.stem))
            process_thumbnail(
                json_path,
                youtube,
                data,
                video_id,
                OUTPUT_DIR / video_id
            )
        except HttpError as e:
            print(f"[THUMBNAIL ERROR] {json_path.name}: {e}")
        except Exception as e:
            print(f"[THUMBNAIL ERROR] {json_path.name}: {e}")

    for json_path in selected_files:
        try:
            process_video(json_path, youtube)
        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    print("\nYouTube upload process completed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("filename", nargs="?")
    parser.add_argument("--type", choices=("shorts", "long"))
    args = parser.parse_args()
    main(args.filename, video_type=args.type)
