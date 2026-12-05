#!/usr/bin/env python3
"""
Instagram Reels -> YouTube auto-uploader, with a daily backfill.

Two ways this runs (both call this same file):

1. Normal sync (every 20 minutes, see .github/workflows/sync.yml):
   - Looks at your most recent Reels.
   - Uploads any that are new since the baseline (the first time this was
     ever turned on) straight to YouTube, same caption + a footer.
   - Does NOT touch your older backlog of Reels that existed before the
     baseline - those are only handled by the daily backfill below.

2. Daily backfill (once a day at 10:00 IST, see .github/workflows/backfill.yml):
   - If nothing new got uploaded to YouTube today (yet), picks ONE Reel
     from your old backlog (oldest first) that isn't on YouTube yet and
     uploads it, so the channel doesn't go quiet on days you don't post.
   - Never uploads something that's already on YouTube, and never posts
     more than once a day this way.

Some Reels - usually ones with trending/licensed audio from Instagram's
music library - don't expose a downloadable video file at all (Meta
restricts this to stop the audio being redistributed off-platform).
Those are detected and permanently skipped (tracked in
processed_ids.json as "unavailable") instead of being retried forever.
"""

import datetime
import json
import os
import sys
import time
import requests

# ---------------------------------------------------------------------------
# Config you can tweak
# ---------------------------------------------------------------------------

# Appended to every YouTube description, after the Instagram caption.
DEFAULT_DESCRIPTION_FOOTER = "\n\nOriginally posted on Instagram."

# YouTube title has a hard 100 character limit.
YT_TITLE_MAX_LEN = 95

# Marks the video as made-for-kids or not. Almost always False.
MADE_FOR_KIDS = False

# "private", "unlisted", or "public"
PRIVACY_STATUS = "public"

STATE_FILE = "processed_ids.json"

# How many recent items the normal (every-20-min) sync looks at.
RECENT_FETCH_LIMIT = 25

# IANA-ish fixed offset for "today" in the backfill: IST is UTC+5:30.
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)

# ---------------------------------------------------------------------------
# Secrets (come from environment variables / GitHub Actions secrets)
# ---------------------------------------------------------------------------

IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]
IG_USER_ID = os.environ["IG_USER_ID"]

YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]

GRAPH_API_VERSION = "v21.0"

# Set by the backfill workflow; anything else runs the normal sync.
BACKFILL_MODE = os.environ.get("SYNC_MODE", "normal") == "backfill"


def today_ist():
    return (datetime.datetime.utcnow() + IST_OFFSET).date().isoformat()


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            data = json.load(f)
    else:
        data = {}

    # Fill in any fields an older version of this file might be missing.
    data.setdefault("uploaded_ids", [])
    data.setdefault("unavailable_ids", [])
    data.setdefault("backlog_ids", [])
    data.setdefault("first_run_done", False)
    data.setdefault("last_upload_date", None)
    return data


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def get_recent_instagram_media(limit=RECENT_FETCH_LIMIT):
    """Return a list of dicts for recent IG media, newest first."""
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{IG_USER_ID}/media"
    params = {
        "fields": "id,caption,media_type,media_product_type,"
                  "permalink,timestamp,thumbnail_url",
        "access_token": IG_ACCESS_TOKEN,
        "limit": limit,
    }
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json().get("data", [])


def get_media_url(media_id):
    """Fetch just the media_url for one item. Returns None if IG doesn't
    expose it (common for Reels using licensed/trending audio)."""
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}"
    params = {"fields": "media_url", "access_token": IG_ACCESS_TOKEN}
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json().get("media_url")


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
        title = first_line[: YT_TITLE_MAX_LEN - 1].rstrip() + "â¦"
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


def upload_one_reel(item, state, youtube):
    """Try to upload a single Reel (dict from the IG API) to YouTube.
    Returns True on success, False if it couldn't be uploaded (and marks
    it unavailable if the reason was a missing media_url)."""
    media_id = item["id"]
    caption = item.get("caption", "")

    media_url = get_media_url(media_id)
    if not media_url:
        print(f"Skipping {media_id}: Instagram isn't exposing a video file "
              f"for it (common for Reels with licensed/trending audio). "
              f"Marking as permanently unavailable.")
        state["unavailable_ids"].append(media_id)
        save_state(state)
        return False

    title, description = build_title_and_description(caption)
    video_path = f"/tmp/{media_id}.mp4"

    try:
        print(f"Downloading reel {media_id}...")
        download_video(media_url, video_path)

        print(f"Uploading '{title}' to YouTube...")
        result = upload_to_youtube(youtube, video_path, title, description)
        print(f"Uploaded: https://youtube.com/watch?v={result['id']}")

        state["uploaded_ids"].append(media_id)
        state["last_upload_date"] = today_ist()
        save_state(state)
        return True
    except Exception as e:
        print(f"Failed on {media_id}: {e}", file=sys.stderr)
        # Don't mark as uploaded or unavailable, so we retry next time.
        return False
    finally:
        if os.path.exists(video_path):
            os.remove(video_path)
        time.sleep(1)


def run_normal_sync(state):
    media_items = get_recent_instagram_media()
    reels = [m for m in media_items if is_reel(m)]
    # Oldest first, so if there's a backlog they land on YouTube in order.
    reels.reverse()

    handled = set(state["uploaded_ids"]) | set(state["unavailable_ids"]) | set(state["backlog_ids"])

    if not state["first_run_done"]:
        # First run ever: record everything that currently exists as the
        # "backlog" - it's not uploaded automatically here, but it's
        # exactly what the daily backfill draws from later.
        state["backlog_ids"] = [item["id"] for item in reels]
        state["first_run_done"] = True
        save_state(state)
        print(f"First run: recorded {len(reels)} existing reel(s) as backlog. "
              f"Nothing uploaded. New reels from now on sync automatically, "
              f"and the daily backfill can draw from the backlog on quiet days.")
        return

    new_reels = [m for m in reels if m["id"] not in handled]

    if not new_reels:
        print("No new reels found.")
        return

    youtube = get_youtube_client()
    for item in new_reels:
        upload_one_reel(item, state, youtube)


def run_backfill(state):
    if state.get("last_upload_date") == today_ist():
        print(f"Already uploaded something today ({today_ist()}). Nothing to backfill.")
        return

    candidates = [
        media_id for media_id in state["backlog_ids"]
        if media_id not in state["uploaded_ids"] and media_id not in state["unavailable_ids"]
    ]
    # backlog_ids was recorded newest-first (same order the IG API returns);
    # reverse so backfill works through the oldest backlog item first.
    candidates.reverse()

    if not candidates:
        print("Backlog is empty (everything's either uploaded or unavailable). Nothing to backfill.")
        return

    youtube = get_youtube_client()
    for media_id in candidates:
        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}"
        params = {
            "fields": "id,caption,media_type,media_product_type,permalink,timestamp",
            "access_token": IG_ACCESS_TOKEN,
        }
        resp = requests.get(url, params=params, timeout=30)
        if resp.status_code != 200:
            print(f"Couldn't fetch {media_id} ({resp.status_code}), trying next backlog item.")
            continue
        item = resp.json()

        print(f"Backfill candidate: {media_id}")
        if upload_one_reel(item, state, youtube):
            print("Backfill done for today.")
            return
        # If it failed (e.g. unavailable), loop continues to the next candidate.

    print("Went through the whole backlog - nothing could be uploaded today.")


def main():
    state = load_state()
    if BACKFILL_MODE:
        run_backfill(state)
    else:
        run_normal_sync(state)


if __name__ == "__main__":
    main()
