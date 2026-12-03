"""Async and sync Playwright HTML-to-PNG renderers for Forsen Reacts."""

from __future__ import annotations

import asyncio
import base64
import html
import ipaddress
import json
import mimetypes
import random
import re
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from helpers.forsen_reacts import (
    REACTIONS_DIR,
    RECOMMENDED_THUMBS_DIR,
    TEMPLATES_DIR,
    _format_timestamp,
    sample_recommended_videos,
)

REACTIONS_JSON = REACTIONS_DIR / "reactions.json"
DESKTOP_BG_PATH = TEMPLATES_DIR / "desktop_base.jpg"
ROBOTO_CSS_PATH = TEMPLATES_DIR.parent / "fonts" / "roboto.css"

YOUTUBE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?[^\s]*v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
REDDIT_URL_RE = re.compile(
    r"https?://(?:(?:www\.|old\.|new\.|m\.)?reddit\.com/r/\w+/(?:comments|s)/\w+[^\s<>()\"']*|redd\.it/[A-Za-z0-9]+)"
)
GENERIC_URL_RE = re.compile(r"https?://[^\s<>()\"']+")
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".mkv")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico")
SKIP_SCREENSHOT_HOSTS = {
    "x.com",
    "www.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "new.reddit.com",
    "m.reddit.com",
    "redd.it",
    "discord.com",
    "cdn.discordapp.com",
    "media.discordapp.net",
    "tenor.com",
    "giphy.com",
}

BLOCKED_PAGE_TITLE_MARKERS = (
    "prove your humanity",
    "just a moment",
    "attention required",
    "access denied",
    "verify you are human",
    "are you a robot",
    "security check",
    "robot or human",
    "pardon our interruption",
)


def find_youtube_url(text: str) -> Optional[str]:
    if not text:
        return None
    m = YOUTUBE_URL_RE.search(text)
    if not m:
        return None
    return f"https://www.youtube.com/watch?v={m.group(1)}"


def find_reddit_url(text: str) -> Optional[str]:
    if not text:
        return None
    m = REDDIT_URL_RE.search(text)
    if not m:
        return None
    return m.group(0).rstrip(".,!?;:]\"'")


def _format_compact_count(raw: Optional[str], default: str = "1.2K") -> str:
    if not raw:
        return default
    try:
        n = int(str(raw).replace(",", "").strip())
    except ValueError:
        return str(raw)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1_000:.1f}K".replace(".0K", "K")
    return str(n)


def parse_reddit_post_text(text: str, url: str) -> Dict[str, str]:
    """Parse structured fields out of helpers.reddit.get_reddit_post() output."""
    sub_match = re.search(r"r/(\w+)", text) or re.search(r"/r/(\w+)", url)
    subreddit = f"r/{sub_match.group(1)}" if sub_match else "r/reddit"

    author_match = re.search(r"by (u/[^\s]+)", text)
    author = author_match.group(1) if author_match else "u/redditor"

    up_match = re.search(r"with ([\d,]+) upvotes", text)
    com_match = re.search(r"and ([\d,]+) comments", text)
    upvotes = _format_compact_count(up_match.group(1) if up_match else None, "2.4K")
    comments = _format_compact_count(com_match.group(1) if com_match else None, "184")

    title = ""
    body_lines: List[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("Title:") and not title:
            title = s[len("Title:") :].strip()
        elif s.startswith("Posted in r/"):
            continue
        else:
            body_lines.append(s)

    return {
        "title": title or "Reddit Post",
        "subreddit": subreddit,
        "author": author,
        "upvotes": upvotes,
        "comments": comments,
        "body": "\n".join(body_lines),
    }


def find_website_url(text: str) -> Optional[str]:
    """Return the first non-YouTube, non-direct-media http(s) URL in text."""
    if not text:
        return None
    for match in GENERIC_URL_RE.finditer(text):
        candidate = match.group(0).rstrip(".,!?;:]\"'")
        if YOUTUBE_URL_RE.search(candidate):
            continue
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        if not host or host in SKIP_SCREENSHOT_HOSTS:
            continue
        path_lower = parsed.path.lower()
        if path_lower.endswith(IMAGE_EXTENSIONS) or path_lower.endswith(VIDEO_EXTENSIONS):
            continue
        return candidate
    return None


def is_public_http_url(url: str) -> bool:
    """Reject non-http(s) URLs and private/loopback/link-local/reserved IP targets (SSRF protection)."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


AD_BLOCK_DOMAINS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "adservice.google.com",
    "2mdn.net",
    "imasdk.googleapis.com",
    "amazon-adsystem.com",
    "adnxs.com",
    "taboola.com",
    "outbrain.com",
    "criteo.com",
    "criteo.net",
    "pubmatic.com",
    "rubiconproject.com",
    "openx.net",
    "casalemedia.com",
    "adsrvr.org",
    "mediavine.com",
    "adthrive.com",
    "raptive.com",
    "ezoic.net",
    "mgid.com",
    "revcontent.com",
    "sharethrough.com",
    "bidswitch.net",
    "moatads.com",
    "scorecardresearch.com",
    "quantserve.com",
    "popads.net",
    "propellerads.com",
)

AD_AND_COOKIE_HIDE_CSS = """
ins.adsbygoogle,
[id*="google_ads"],
[id*="ad-container"],
[id*="ad_container"],
[class*="adsbygoogle"],
[class*="ad-banner"],
[class*="ad-slot"],
[class*="ad-wrapper"],
[data-ad-slot],
[data-ad-client],
iframe[src*="doubleclick"],
iframe[src*="googlesyndication"],
#onetrust-consent-sdk,
#onetrust-banner-sdk,
.onetrust-pc-dark-filter,
.fc-consent-root,
#qc-cmp2-container,
.sp_message_container,
[id*="sp_message_container"],
[id*="cookie-banner"],
[id*="cookie_banner"],
[class*="cookie-banner"],
[class*="cookie-consent"],
[class*="consent-banner"] {
  display: none !important;
  visibility: hidden !important;
  opacity: 0 !important;
  pointer-events: none !important;
}
html, body {
  overflow: auto !important;
}
"""


async def capture_website_screenshot_async(
    url: str,
    out_path: Path,
    *,
    timeout_ms: int = 8000,
) -> Optional[Tuple[Path, str]]:
    """Capture a 796x540 screenshot of a public website for Forsen's Chrome window.

    Blocks common ad networks and hides cookie/consent overlays.
    Returns (out_path, page_title) on success, or None if blocked/failed/unsafe.
    """
    is_safe = await asyncio.to_thread(is_public_http_url, url)
    if not is_safe:
        return None

    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(
                    viewport={"width": 796, "height": 540},
                    locale="en-US",
                    color_scheme="light",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/130.0.0.0 Safari/537.36"
                    ),
                )
                page = await context.new_page()

                async def _block_ads(route) -> None:
                    req_host = (urlparse(route.request.url).hostname or "").lower()
                    if any(
                        req_host == d or req_host.endswith("." + d)
                        for d in AD_BLOCK_DOMAINS
                    ):
                        await route.abort()
                    else:
                        await route.continue_()

                await page.route("**/*", _block_ads)

                resp = await page.goto(
                    url, wait_until="domcontentloaded", timeout=timeout_ms
                )
                if resp is not None and resp.status >= 400:
                    return None
                # Also verify final redirected URL is still public
                if page.url and page.url != url:
                    if not await asyncio.to_thread(is_public_http_url, page.url):
                        return None
                await page.wait_for_timeout(1200)
                try:
                    await page.add_style_tag(content=AD_AND_COOKIE_HIDE_CSS)
                except Exception:
                    pass
                title = (await page.title() or "").strip()
                title_lower = title.lower()
                if any(marker in title_lower for marker in BLOCKED_PAGE_TITLE_MARKERS):
                    return None
                await page.screenshot(path=str(out_path), type="png")
                return out_path, title or urlparse(url).hostname or "Webpage"
            finally:
                await browser.close()
    except Exception:
        return None


def load_reactions_manifest() -> List[Dict[str, Any]]:
    if not REACTIONS_JSON.exists():
        return []
    data = json.loads(REACTIONS_JSON.read_text(encoding="utf-8"))
    reactions: List[Dict[str, Any]] = []
    for entry in data.get("reactions", []):
        file_name = entry.get("file")
        if not file_name:
            continue
        file_path = REACTIONS_DIR / file_name
        if file_path.exists():
            try:
                chance = float(entry.get("chance", 1.0))
            except (TypeError, ValueError):
                chance = 1.0
            reactions.append(
                {
                    "id": str(entry.get("id") or file_path.stem),
                    "file": file_name,
                    "path": str(file_path),
                    "description": str(entry.get("description") or ""),
                    "chance": max(0.0, min(1.0, chance)),
                }
            )
    return reactions


def roll_reaction_candidates(
    reactions: Sequence[Dict[str, Any]],
    *,
    rng: Optional[random.Random] = None,
) -> List[Dict[str, Any]]:
    """Filter reactions by their configured `chance` (0.0-1.0) so rare reactions appear less often."""
    r = rng if rng is not None else random
    rolled = [
        entry
        for entry in reactions
        if float(entry.get("chance", 1.0)) >= 1.0
        or r.random() <= float(entry.get("chance", 1.0))
    ]
    if not rolled and reactions:
        return list(reactions)
    return rolled


def resolve_reaction_image(reaction_id: Optional[str]) -> Path:
    reactions = load_reactions_manifest()
    if reaction_id:
        for entry in reactions:
            if entry["id"].lower() == reaction_id.strip().lower():
                return Path(entry["path"])
    if reactions:
        return Path(random.choice(reactions)["path"])
    # Fallback: pick any image file in REACTIONS_DIR
    for ext in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
        matches = sorted(REACTIONS_DIR.glob(ext))
        if matches:
            return matches[0]
    raise FileNotFoundError(f"No Forsen reaction images found in {REACTIONS_DIR}")


def probe_video_duration(video_path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        return max(0.0, float(out.decode("utf-8").strip()))
    except Exception:
        return 0.0


def extract_local_video_frame(
    video_path: Path,
    out_frame_path: Path,
    *,
    timestamp_mode: str = "random",
) -> Tuple[Path, float, float]:
    """Extract a frame from a local video file via ffmpeg. Returns (frame_path, timestamp, duration)."""
    duration = probe_video_duration(video_path)
    if duration > 4:
        ts = (
            duration * 0.5
            if timestamp_mode == "middle"
            else random.uniform(duration * 0.15, duration * 0.85)
        )
    else:
        ts = 0.0

    out_frame_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{ts:.2f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(out_frame_path),
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    if res.returncode != 0 or not out_frame_path.exists():
        # Retry at 0s in case seeking past a short keyframe failed
        cmd[3] = "0.00"
        res = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30
        )
        if res.returncode != 0 or not out_frame_path.exists():
            raise RuntimeError(f"Failed to extract video frame from {video_path}")
        ts = 0.0

    return out_frame_path, ts, duration


def _to_data_uri(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    mime = mime or "image/jpeg"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _load_roboto_css() -> str:
    return ROBOTO_CSS_PATH.read_text(encoding="utf-8") if ROBOTO_CSS_PATH.exists() else ""


def _build_scrubber_html(timestamp: float, duration: float) -> str:
    if duration <= 0:
        return ""
    pct = max(2.0, min(98.0, (timestamp / duration) * 100.0))
    loaded = min(100.0, pct + 14.0)
    ts_str = f"{_format_timestamp(timestamp)} / {_format_timestamp(duration)}"
    return f"""
    <div class="scrubber-overlay">
      <div class="progress-track">
        <div class="progress-loaded" style="width: {loaded:.1f}%;"></div>
        <div class="progress-fill" style="width: {pct:.1f}%;"></div>
        <div class="progress-dot" style="left: {pct:.1f}%;"></div>
      </div>
      <div class="controls-row">
        <div class="controls-left">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="#ffffff"><path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/></svg>
          <svg viewBox="0 0 24 24" width="20" height="20" fill="#ffffff"><path d="M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z"/></svg>
          <svg viewBox="0 0 24 24" width="20" height="20" fill="#ffffff"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"/></svg>
          <span class="time-display">{html.escape(ts_str)}</span>
        </div>
        <div class="controls-right">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="#ffffff"><path d="M19 4H5c-1.11 0-2 .9-2 2v12c0 1.1.89 2 2 2h14c1.1 0 2-.9 2-2V6c0-1.1-.9-2-2-2zm-8 7H9.5v-.5h-2v3h2V13H11v1c0 .55-.45 1-1 1H7c-.55 0-1-.45-1-1v-4c0-.55.45-1 1-1h3c.55 0 1 .45 1 1v1zm7 0h-1.5v-.5h-2v3h2V13H18v1c0 .55-.45 1-1 1h-3c-.55 0-1-.45-1-1v-4c0-.55.45-1 1-1h3c.55 0 1 .45 1 1v1z"/></svg>
          <svg viewBox="0 0 24 24" width="20" height="20" fill="#ffffff"><path d="M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.49.49 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.49.49 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z"/></svg>
          <svg viewBox="0 0 24 24" width="20" height="20" fill="#ffffff"><path d="M7 14H5v5h5v-2H7v-3zm-2-4h2V7h3V5H5v5zm12 7h-3v2h5v-5h-2v3zM14 5v2h3v3h2V5h-5z"/></svg>
        </div>
      </div>
    </div>
    """


def _build_recommended_html(recs: Sequence[Dict[str, Any]]) -> str:
    cards = []
    for rec in recs[:5]:
        thumb_path = RECOMMENDED_THUMBS_DIR / rec.get("thumbnail", "")
        thumb_uri = _to_data_uri(thumb_path) if thumb_path.exists() else ""
        title = html.escape(rec.get("title", ""))
        channel = html.escape(rec.get("channel", ""))
        meta = html.escape(
            f"{rec.get('views', '')} • {rec.get('age', '')}".strip(" •")
        )
        dur = html.escape(rec.get("duration", ""))
        dur_html = f'<span class="rec-dur">{dur}</span>' if dur else ""
        cards.append(
            f"""
            <div class="rec-card">
              <div class="rec-thumb-wrap">
                <img src="{thumb_uri}" alt="" />
                {dur_html}
              </div>
              <div class="rec-info">
                <div class="rec-title">{title}</div>
                <div class="rec-channel">{channel}</div>
                <div class="rec-meta">{meta}</div>
                <div class="rec-dots">
                  <svg viewBox="0 0 24 24" width="18" height="18" fill="#0f0f0f"><path d="M12 16.5c.83 0 1.5.67 1.5 1.5s-.67 1.5-1.5 1.5-1.5-.67-1.5-1.5.67-1.5 1.5-1.5zM10.5 12c0 .83.67 1.5 1.5 1.5s1.5-.67 1.5-1.5-.67-1.5-1.5-1.5-1.5.67-1.5 1.5zm0-6c0 .83.67 1.5 1.5 1.5s1.5-.67 1.5-1.5-.67-1.5-1.5-1.5-1.5.67-1.5 1.5z"/></svg>
                </div>
              </div>
            </div>
            """
        )
    return "\n".join(cards)


async def _render_html_to_png_async(html_content: str, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 720})
            await page.set_content(html_content, wait_until="load")
            await page.screenshot(path=str(output_path), type="png")
        finally:
            await browser.close()
    return output_path


def build_youtube_html(
    *,
    video_frame_path: Path,
    video_title: str,
    channel_name: str,
    reaction_image_path: Path,
    recommended_videos: Optional[Sequence[Dict[str, Any]]] = None,
    timestamp: float = 0.0,
    duration: float = 0.0,
    show_scrubber: bool = True,
    sub_count: str = "124K subscribers",
    like_count: str = "1.2K",
    video_views: str = "48K views",
    video_age: str = "3 days ago",
) -> str:
    template_html = (TEMPLATES_DIR / "youtube.html").read_text(encoding="utf-8")
    recs = (
        list(recommended_videos)
        if recommended_videos is not None
        else sample_recommended_videos(5)
    )
    scrubber_html = (
        _build_scrubber_html(timestamp, duration) if show_scrubber else ""
    )
    return (
        template_html.replace("{{ROBOTO_CSS}}", _load_roboto_css())
        .replace("{{VIDEO_FRAME_URI}}", _to_data_uri(video_frame_path))
        .replace("{{SCRUBBER_HTML}}", scrubber_html)
        .replace("{{VIDEO_TITLE}}", html.escape(video_title))
        .replace("{{CHANNEL_INITIAL}}", html.escape((channel_name[:1] or "Y").upper()))
        .replace("{{CHANNEL_NAME}}", html.escape(channel_name))
        .replace("{{SUB_COUNT}}", html.escape(sub_count))
        .replace("{{LIKE_COUNT}}", html.escape(like_count))
        .replace("{{VIDEO_VIEWS}}", html.escape(video_views))
        .replace("{{VIDEO_AGE}}", html.escape(video_age))
        .replace("{{RECOMMENDED_HTML}}", _build_recommended_html(recs))
        .replace("{{FORSEN_CAM_URI}}", _to_data_uri(reaction_image_path))
    )


def build_desktop_image_html(
    *,
    image_path: Path,
    reaction_image_path: Path,
    tab_title: Optional[str] = None,
    image_url: Optional[str] = None,
    is_webpage: bool = False,
) -> str:
    template_html = (TEMPLATES_DIR / "desktop_image.html").read_text(encoding="utf-8")
    clean_tab = tab_title or image_path.name
    clean_url = (
        (image_url or f"cdn.discordapp.com/attachments/{image_path.name}")
        .replace("https://", "")
        .replace("http://", "")
    )
    return (
        template_html.replace("{{ROBOTO_CSS}}", _load_roboto_css())
        .replace("{{DESKTOP_BG_URI}}", _to_data_uri(DESKTOP_BG_PATH))
        .replace("{{TAB_TITLE}}", html.escape(clean_tab))
        .replace("{{IMAGE_URL}}", html.escape(clean_url))
        .replace("{{VIEWPORT_CLASS}}", "webpage" if is_webpage else "")
        .replace("{{CONTENT_IMAGE_URI}}", _to_data_uri(image_path))
        .replace("{{FORSEN_CAM_URI}}", _to_data_uri(reaction_image_path))
    )


def build_desktop_discord_html(
    *,
    author_name: str,
    message_text: str,
    reaction_image_path: Path,
    channel_name: str = "general",
    timestamp: str = "Today at 7:35 PM",
    author_color: str = "#f2f3f5",
    avatar_path: Optional[Path] = None,
    reply_author: Optional[str] = None,
    reply_snippet: Optional[str] = None,
    embed_author: Optional[str] = None,
    embed_author_icon_path: Optional[Path] = None,
    embed_color: str = "#5865f2",
    embed_title: Optional[str] = None,
    embed_description: Optional[str] = None,
    embed_fields: Optional[Sequence[Tuple[str, str]]] = None,
    embed_image_path: Optional[Path] = None,
) -> str:
    template_html = (TEMPLATES_DIR / "desktop_discord.html").read_text(encoding="utf-8")

    if avatar_path and avatar_path.exists():
        avatar_html = f'<img src="{_to_data_uri(avatar_path)}" alt="" />'
    else:
        avatar_html = html.escape((author_name[:1] or "?").upper())

    reply_html = ""
    if reply_author and reply_snippet:
        reply_html = (
            '<div class="reply-row">'
            '<div class="reply-spine"></div>'
            f'<span class="reply-author">@{html.escape(reply_author)}</span>'
            f'<span class="reply-snippet">{html.escape(reply_snippet)}</span>'
            "</div>"
        )

    embed_html = ""
    has_embed = any(
        [
            embed_author,
            embed_title,
            embed_description,
            embed_fields,
            embed_image_path and embed_image_path.exists(),
        ]
    )
    if has_embed:
        safe_color = html.escape(embed_color or "#5865f2")
        parts = [f'<div class="embed-card" style="border-left-color: {safe_color};">']
        if embed_author:
            icon_tag = (
                f'<img src="{_to_data_uri(embed_author_icon_path)}" alt="" />'
                if embed_author_icon_path and embed_author_icon_path.exists()
                else ""
            )
            parts.append(
                f'<div class="embed-author">{icon_tag}<span>{html.escape(embed_author)}</span></div>'
            )
        if embed_title:
            parts.append(f'<div class="embed-title">{html.escape(embed_title)}</div>')
        if embed_description:
            parts.append(
                f'<div class="embed-desc">{html.escape(embed_description)}</div>'
            )
        if embed_fields:
            parts.append('<div class="embed-fields">')
            for fname, fval in list(embed_fields)[:4]:
                parts.append(
                    "<div>"
                    f'<div class="embed-field-name">{html.escape(fname)}</div>'
                    f'<div class="embed-field-val">{html.escape(fval)}</div>'
                    "</div>"
                )
            parts.append("</div>")
        if embed_image_path and embed_image_path.exists():
            parts.append(
                f'<img class="embed-image" src="{_to_data_uri(embed_image_path)}" alt="" />'
            )
        parts.append("</div>")
        embed_html = "".join(parts)

    return (
        template_html.replace("{{ROBOTO_CSS}}", _load_roboto_css())
        .replace("{{DESKTOP_BG_URI}}", _to_data_uri(DESKTOP_BG_PATH))
        .replace("{{CHANNEL_NAME}}", html.escape(channel_name))
        .replace("{{REPLY_HTML}}", reply_html)
        .replace("{{AVATAR_HTML}}", avatar_html)
        .replace("{{AUTHOR_COLOR}}", html.escape(author_color))
        .replace("{{AUTHOR_NAME}}", html.escape(author_name))
        .replace("{{TIMESTAMP}}", html.escape(timestamp))
        .replace("{{MESSAGE_TEXT}}", html.escape(message_text))
        .replace("{{EMBED_HTML}}", embed_html)
        .replace("{{FORSEN_CAM_URI}}", _to_data_uri(reaction_image_path))
    )


async def render_youtube_playwright_async(
    *,
    video_frame_path: Path,
    video_title: str,
    channel_name: str,
    reaction_image_path: Path,
    output_path: Path,
    recommended_videos: Optional[Sequence[Dict[str, Any]]] = None,
    timestamp: float = 0.0,
    duration: float = 0.0,
    show_scrubber: bool = True,
    sub_count: str = "124K subscribers",
    like_count: str = "1.2K",
    video_views: str = "48K views",
    video_age: str = "3 days ago",
) -> Path:
    rendered = build_youtube_html(
        video_frame_path=video_frame_path,
        video_title=video_title,
        channel_name=channel_name,
        reaction_image_path=reaction_image_path,
        recommended_videos=recommended_videos,
        timestamp=timestamp,
        duration=duration,
        show_scrubber=show_scrubber,
        sub_count=sub_count,
        like_count=like_count,
        video_views=video_views,
        video_age=video_age,
    )
    return await _render_html_to_png_async(rendered, output_path)


async def render_desktop_image_async(
    *,
    image_path: Path,
    reaction_image_path: Path,
    output_path: Path,
    tab_title: Optional[str] = None,
    image_url: Optional[str] = None,
    is_webpage: bool = False,
) -> Path:
    rendered = build_desktop_image_html(
        image_path=image_path,
        reaction_image_path=reaction_image_path,
        tab_title=tab_title,
        image_url=image_url,
        is_webpage=is_webpage,
    )
    return await _render_html_to_png_async(rendered, output_path)


async def render_desktop_discord_async(
    *,
    author_name: str,
    message_text: str,
    reaction_image_path: Path,
    output_path: Path,
    channel_name: str = "general",
    timestamp: str = "Today at 7:35 PM",
    author_color: str = "#f2f3f5",
    avatar_path: Optional[Path] = None,
    reply_author: Optional[str] = None,
    reply_snippet: Optional[str] = None,
    embed_author: Optional[str] = None,
    embed_author_icon_path: Optional[Path] = None,
    embed_color: str = "#5865f2",
    embed_title: Optional[str] = None,
    embed_description: Optional[str] = None,
    embed_fields: Optional[Sequence[Tuple[str, str]]] = None,
    embed_image_path: Optional[Path] = None,
) -> Path:
    rendered = build_desktop_discord_html(
        author_name=author_name,
        message_text=message_text,
        reaction_image_path=reaction_image_path,
        channel_name=channel_name,
        timestamp=timestamp,
        author_color=author_color,
        avatar_path=avatar_path,
        reply_author=reply_author,
        reply_snippet=reply_snippet,
        embed_author=embed_author,
        embed_author_icon_path=embed_author_icon_path,
        embed_color=embed_color,
        embed_title=embed_title,
        embed_description=embed_description,
        embed_fields=embed_fields,
        embed_image_path=embed_image_path,
    )
    return await _render_html_to_png_async(rendered, output_path)


def build_desktop_reddit_html(
    *,
    post_title: str,
    subreddit: str,
    author: str,
    post_url: str,
    reaction_image_path: Path,
    upvotes: str = "2.4K",
    comments: str = "184",
    body_text: str = "",
    image_path: Optional[Path] = None,
) -> str:
    template_html = (TEMPLATES_DIR / "desktop_reddit.html").read_text(encoding="utf-8")
    clean_url = post_url.replace("https://", "").replace("http://", "")
    sub_short = subreddit.replace("r/", "")
    tab_title = f"{post_title} : {sub_short}"

    if image_path and image_path.exists():
        body_or_media_html = (
            f'<div class="post-media"><img src="{_to_data_uri(image_path)}" alt="" /></div>'
        )
    elif body_text.strip():
        body_or_media_html = f'<div class="post-text">{html.escape(body_text.strip())}</div>'
    else:
        body_or_media_html = '<div class="post-text" style="color:#576f76;">[Link / Media Post]</div>'

    return (
        template_html.replace("{{ROBOTO_CSS}}", _load_roboto_css())
        .replace("{{DESKTOP_BG_URI}}", _to_data_uri(DESKTOP_BG_PATH))
        .replace("{{TAB_TITLE}}", html.escape(tab_title))
        .replace("{{POST_URL}}", html.escape(clean_url))
        .replace("{{SUBREDDIT}}", html.escape(subreddit))
        .replace("{{AUTHOR}}", html.escape(author))
        .replace("{{POST_TITLE}}", html.escape(post_title))
        .replace("{{BODY_OR_MEDIA_HTML}}", body_or_media_html)
        .replace("{{UPVOTES}}", html.escape(upvotes))
        .replace("{{COMMENTS}}", html.escape(comments))
        .replace("{{FORSEN_CAM_URI}}", _to_data_uri(reaction_image_path))
    )


async def render_desktop_reddit_async(
    *,
    post_title: str,
    subreddit: str,
    author: str,
    post_url: str,
    reaction_image_path: Path,
    output_path: Path,
    upvotes: str = "2.4K",
    comments: str = "184",
    body_text: str = "",
    image_path: Optional[Path] = None,
) -> Path:
    rendered = build_desktop_reddit_html(
        post_title=post_title,
        subreddit=subreddit,
        author=author,
        post_url=post_url,
        reaction_image_path=reaction_image_path,
        upvotes=upvotes,
        comments=comments,
        body_text=body_text,
        image_path=image_path,
    )
    return await _render_html_to_png_async(rendered, output_path)


def render_youtube_playwright(**kwargs: Any) -> Path:
    return asyncio.run(render_youtube_playwright_async(**kwargs))


def render_desktop_image(**kwargs: Any) -> Path:
    return asyncio.run(render_desktop_image_async(**kwargs))


def render_desktop_discord(**kwargs: Any) -> Path:
    return asyncio.run(render_desktop_discord_async(**kwargs))


def render_desktop_reddit(**kwargs: Any) -> Path:
    return asyncio.run(render_desktop_reddit_async(**kwargs))
