#!/usr/bin/env python3
"""Manage the pool of recommended YouTube videos for Forsen Reacts.

Usage:
    # Add one or more YouTube videos by URL (fetches metadata + thumbnail via yt-dlp)
    python scripts/add_recommended_video.py "https://www.youtube.com/watch?v=..."

    # Add a custom meme video manually
    python scripts/add_recommended_video.py --custom \\
        --id my_meme \\
        --title "Forsen Beats The Record (REAL)" \\
        --channel "Daily Forsen Clips" \\
        --views "1.2M views" \\
        --age "1 day ago" \\
        --duration "15:28" \\
        --thumbnail /path/to/thumb.jpg

    # List or remove videos
    python scripts/add_recommended_video.py --list
    python scripts/add_recommended_video.py --remove <video_id>
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
import yt_dlp
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parent.parent
RECOMMENDED_DIR = REPO_ROOT / "assets" / "forsen_reacts" / "recommended"
RECOMMENDED_JSON = RECOMMENDED_DIR / "recommended.json"
THUMBS_DIR = RECOMMENDED_DIR / "thumbs"
THUMB_SIZE = (320, 180)


def format_views(count: Optional[int]) -> str:
    if count is None:
        return "120K views"
    if count >= 1_000_000_000:
        val = count / 1_000_000_000
        return f"{val:.1f}B views".replace(".0B", "B")
    if count >= 1_000_000:
        val = count / 1_000_000
        return f"{val:.1f}M views".replace(".0M", "M")
    if count >= 1_000:
        val = count / 1_000
        if val >= 100:
            return f"{int(val)}K views"
        return f"{val:.1f}K views".replace(".0K", "K")
    return f"{count} views"


def format_duration(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "0:00"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_age(upload_date: Optional[str]) -> str:
    if not upload_date or len(upload_date) != 8:
        return "2 weeks ago"
    try:
        dt = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return "2 weeks ago"
    days = max(0, (datetime.now(timezone.utc) - dt).days)
    if days == 0:
        return "12 hours ago"
    if days == 1:
        return "1 day ago"
    if days < 7:
        return f"{days} days ago"
    weeks = days // 7
    if weeks == 1:
        return "1 week ago"
    if days < 30:
        return f"{weeks} weeks ago"
    months = days // 30
    if months == 1:
        return "1 month ago"
    if months < 12:
        return f"{months} months ago"
    years = days // 365
    return "1 year ago" if years == 1 else f"{years} years ago"


def load_pool() -> Dict[str, Any]:
    if not RECOMMENDED_JSON.exists():
        return {"videos": []}
    return json.loads(RECOMMENDED_JSON.read_text(encoding="utf-8"))


def save_pool(data: Dict[str, Any]) -> None:
    RECOMMENDED_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    RECOMMENDED_JSON.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def save_thumbnail_image(img: Image.Image, video_id: str) -> str:
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", video_id)
    filename = f"{safe_id}.jpg"
    rgb = img.convert("RGB")
    # Crop to 16:9 and resize cleanly (removes 4:3 letterbox bars if present)
    w, h = rgb.size
    if w > 0 and h > 0 and abs((w / h) - (4 / 3)) < 0.05:
        # Classic YouTube hqdefault 480x360 has 45px black bars top/bottom
        bar = int(h * 0.125)
        rgb = rgb.crop((0, bar, w, h - bar))
    fitted = ImageOps.fit(rgb, THUMB_SIZE, method=Image.Resampling.LANCZOS)
    fitted.save(THUMBS_DIR / filename, format="JPEG", quality=92)
    return filename


def fetch_youtube_video(url: str) -> Dict[str, Any]:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "ignore_no_formats_error": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    video_id = info.get("id")
    if not video_id:
        raise ValueError(f"Could not extract video ID from {url}")

    # Prefer 16:9 high-res thumbnail URLs when available
    thumb_candidates = [
        f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        info.get("thumbnail"),
    ]
    thumb_img = None
    for thumb_url in thumb_candidates:
        if not thumb_url:
            continue
        try:
            resp = requests.get(thumb_url, timeout=15)
            if resp.status_code == 200 and resp.content:
                thumb_img = Image.open(io.BytesIO(resp.content))
                thumb_img.load()
                break
        except Exception:
            continue

    if thumb_img is None:
        raise RuntimeError(f"Failed to download thumbnail for {video_id}")

    thumb_filename = save_thumbnail_image(thumb_img, video_id)
    upload_date = info.get("upload_date")
    age = format_age(upload_date)
    badge = "New" if ("hour" in age or "day" in age) else None

    return {
        "id": video_id,
        "title": info.get("title") or "Untitled Video",
        "channel": info.get("channel") or info.get("uploader") or "Unknown Channel",
        "views": format_views(info.get("view_count")),
        "age": age,
        "duration": format_duration(info.get("duration")),
        "badge": badge,
        "thumbnail": thumb_filename,
        "source_url": info.get("webpage_url") or url,
    }


def upsert_video(pool: Dict[str, Any], entry: Dict[str, Any]) -> str:
    videos: List[Dict[str, Any]] = pool.setdefault("videos", [])
    for idx, existing in enumerate(videos):
        if existing.get("id") == entry["id"]:
            videos[idx] = entry
            return "updated"
    videos.append(entry)
    return "added"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Add or manage recommended YouTube videos for Forsen Reacts."
    )
    parser.add_argument("urls", nargs="*", help="YouTube video URLs to add.")
    parser.add_argument("--list", action="store_true", help="List videos in the pool.")
    parser.add_argument("--remove", metavar="ID", help="Remove a video by ID.")
    parser.add_argument(
        "--custom",
        action="store_true",
        help="Add a custom/meme video entry without fetching from YouTube.",
    )
    parser.add_argument("--id", dest="video_id", help="Custom video ID.")
    parser.add_argument("--title", help="Video title (overrides fetched title).")
    parser.add_argument("--channel", help="Channel name (overrides fetched channel).")
    parser.add_argument("--views", help="Views string, e.g. '1.2M views'.")
    parser.add_argument("--age", help="Age string, e.g. '3 days ago'.")
    parser.add_argument("--duration", help="Duration string, e.g. '12:34'.")
    parser.add_argument("--badge", help="Optional badge, e.g. 'New'.")
    parser.add_argument("--thumbnail", help="Local path to thumbnail image (for --custom).")

    args = parser.parse_args()
    pool = load_pool()

    if args.list:
        videos = pool.get("videos", [])
        if not videos:
            print("Recommended pool is empty.")
            return 0
        for i, v in enumerate(videos, 1):
            print(
                f"{i:2d}. [{v['id']}] {v['title']} — {v['channel']} "
                f"({v['views']} • {v['age']}, {v['duration']})"
            )
        return 0

    if args.remove:
        before = len(pool.get("videos", []))
        pool["videos"] = [v for v in pool.get("videos", []) if v.get("id") != args.remove]
        if len(pool["videos"]) == before:
            print(f"Video ID '{args.remove}' not found.", file=sys.stderr)
            return 1
        save_pool(pool)
        print(f"Removed '{args.remove}'.")
        return 0

    if args.custom:
        if not args.video_id or not args.title or not args.thumbnail:
            parser.error("--custom requires --id, --title, and --thumbnail")
        thumb_path = Path(args.thumbnail)
        if not thumb_path.exists():
            parser.error(f"Thumbnail not found: {thumb_path}")
        with Image.open(thumb_path) as img:
            thumb_filename = save_thumbnail_image(img, args.video_id)
        entry = {
            "id": args.video_id,
            "title": args.title,
            "channel": args.channel or "Forsen Clips",
            "views": args.views or "250K views",
            "age": args.age or "2 days ago",
            "duration": args.duration or "10:00",
            "badge": args.badge,
            "thumbnail": thumb_filename,
        }
        action = upsert_video(pool, entry)
        save_pool(pool)
        print(f"{action.capitalize()} custom video: [{entry['id']}] {entry['title']}")
        return 0

    if not args.urls:
        parser.print_help()
        return 1

    for url in args.urls:
        print(f"Fetching {url} ...")
        entry = fetch_youtube_video(url)
        if args.title:
            entry["title"] = args.title
        if args.channel:
            entry["channel"] = args.channel
        if args.views:
            entry["views"] = args.views
        if args.age:
            entry["age"] = args.age
        if args.duration:
            entry["duration"] = args.duration
        if args.badge:
            entry["badge"] = args.badge
        action = upsert_video(pool, entry)
        save_pool(pool)
        print(
            f"  -> {action}: [{entry['id']}] {entry['title']} "
            f"({entry['channel']}, {entry['views']}, {entry['duration']})"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
