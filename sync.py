#!/usr/bin/env python3
"""
Instagram Reels -> YouTube auto-uploader.

What it does, every time it runs:
  1. Asks the Instagram Graph API for your recent media.
  2. Picks out the ones that are Reels and that we haven't uploaded yet
     (tracked in processed_ids.json).
  3. Downloads each reel's video file.
  4. Uploads it to YouTube with:
       title       = first ~95 chars of the Instagram caption
       description = full Instagram caption + a default footer you set below
  5. Records the Instagram media id in processed_ids.json so it never
     gets uploaded twice.

This script is meant to be run on a schedule (see .github/workflows/sync.yml).
It does not need you to click anything once it's set up and the secrets
below are filled in.
"""

import json
import os
import sys
import time
import requests

# ---------------------------------------------------------------------------
# Config you can tweak
# ---------------------------------------------------------------------------

# How far back to look on the very first run (so it doesn't try to upload
# your entire back catalogue the first time you turn this on).
# After the first successful run, processed_ids.json takes over and this
# is ignored for anything it has already seen.
ONLY_UPLOAD_AFTER_FIRST_RUN = True

# Appended to every YouTube description, after the Instagram caption.
DEFAULT_DESCRIPTION_FOOTER = "\n\nOriginally posted on Instagram."

# YouTube title has a hard 100 character limit.
YT_TITLE_MAX_LEN = 95

# Marks the video as made-for-kids or not. Almost always False.
MADE_FOR_KIDS = False

# "private", "unlisted", or "public"
PRIVACY_STATUS = "public"

STATE_FILE = "processed_ids.json"

# ---------------------------------------------------------------------------
# Secrets (come from environment variables / GitHub Actions secrets)
# ---------------------------------------------------------------------------

IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]
IG_USER_ID = os.environ["IG_USER_ID"]

YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]

GRAPH_API_VERSION = "v21.0"


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"processed_ids": [], "first_run_done": False}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def get_recent_instagram_media():
    """Return a list of dicts for recent IG media, newest first."""
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{IG_USER_ID}/media"
    params = {
        "fields": "id,caption,media_type,media_product_type,media_url,"
                  "permalink,timestamp,thumbnail_url",
        "access_token": IG_ACCESS_TOKEN,
        "limit": 25,
    }
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json().get("data", [])


def is_reel(item):
    # Reels show up as media_type VIDEO with media_product_type REELS.
    # Some older reels or edge cases only set media_type=VIDEO, so we
    # accept both to be safe.
    if item.get("media_type") != "VIDEO":
        return False
    return item.get("media_product_type") in (None, "REELS", "VIDEO")


def download_video(media_url, dest_path):
    with requests.get(media_url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)


def build_title_and_description(caption):
    caption = caption or ""
    first_line = caption.strip().splitlines()[0] if caption.strip() else "New Reel"
    if len(first_line) > YT_TITLE_MAX_LEN:
        title = first_line[: YT_TITLE_MAX_LEN - 1].rstrip() + "…"
    else:
        title = first_line
    description = caption + DEFAULT_DESCRIPTION_FOOTER
    return title, description


def get_youtube_client():
    # Imported here so the script gives a clear IG-side error even if
    # google api libraries aren't installed in some minimal environment.
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=YT_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    return build("youtube", "v3", credentials=creds)


def upload_to_youtube(youtube, video_path, title, description):
    from googleapiclient.http import MediaFileUpload

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "22",  # People & Blogs; change if you prefer
        },
        "status": {
            "privacyStatus": PRIVACY_STATUS,
            "selfDeclaredMadeForKids": MADE_FOR_KIDS,
        },
    }
    media = MediaFileUpload(video_path, chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
    return response


def main():
    state = load_state()
    processed = set(state["processed_ids"])

    media_items = get_recent_instagram_media()
    reels = [m for m in media_items if is_reel(m)]
    # Oldest first, so if there's a backlog they land on YouTube in order.
    reels.reverse()

    if not state["first_run_done"] and ONLY_UPLOAD_AFTER_FIRST_RUN:
        # First run ever: just record everything that currently exists as
        # "already seen" so we only react to reels posted from now on.
        for item in reels:
            processed.add(item["id"])
        state["processed_ids"] = list(processed)
        state["first_run_done"] = True
        save_state(state)
        print(f"First run: baseline recorded for {len(reels)} existing reel(s). "
              f"Nothing uploaded. Future new reels will sync automatically.")
        return

    new_reels = [m for m in reels if m["id"] not in processed]

    if not new_reels:
        print("No new reels found.")
        return

    youtube = get_youtube_client()

    for item in new_reels:
        media_id = item["id"]
        media_url = item.get("media_url")
        caption = item.get("caption", "")

        if not media_url:
            print(f"Skipping {media_id}: no media_url (may not be ready yet).")
            continue

        title, description = build_title_and_description(caption)
        video_path = f"/tmp/{media_id}.mp4"

        try:
            print(f"Downloading reel {media_id}...")
            download_video(media_url, video_path)

            print(f"Uploading '{title}' to YouTube...")
            result = upload_to_youtube(youtube, video_path, title, description)
            print(f"Uploaded: https://youtube.com/watch?v={result['id']}")

            processed.add(media_id)
            state["processed_ids"] = list(processed)
            save_state(state)
        except Exception as e:
            print(f"Failed on {media_id}: {e}", file=sys.stderr)
            # Don't mark as processed, so we retry next run.
        finally:
            if os.path.exists(video_path):
                os.remove(video_path)

        time.sleep(2)


if __name__ == "__main__":
    main()
