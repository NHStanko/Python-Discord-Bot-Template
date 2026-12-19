"""Forsen Reacts stream image compositor and YouTube frame extractor."""

from __future__ import annotations

import io
import json
import random
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yt_dlp
from PIL import Image, ImageDraw, ImageFont, ImageOps

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = REPO_ROOT / "assets" / "forsen_reacts"
TEMPLATES_DIR = ASSETS_DIR / "templates"
REACTIONS_DIR = ASSETS_DIR / "reactions"
RECOMMENDED_DIR = ASSETS_DIR / "recommended"
RECOMMENDED_JSON = RECOMMENDED_DIR / "recommended.json"
RECOMMENDED_THUMBS_DIR = RECOMMENDED_DIR / "thumbs"

FONT_BOLD_PATH = REPO_ROOT / "helpers" / "Inter-Bold.ttf"
FONT_REGULAR_PATH = REPO_ROOT / "helpers" / "InterVariable.ttf"
FALLBACK_BOLD_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
FALLBACK_REGULAR_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")

# Crisp 16:9 stream canvas built from the lossless YouTube header in youtube_base.png
YOUTUBE_CANVAS_SIZE = (1024, 576)
HEADER_HEIGHT = 54
PLAYER_BOX = (12, 54, 711, 447)  # 699 x 393 (exact 16:9)
WEBCAM_BOX = (724, 0, 1024, 194)  # 300 x 194 (top-right)


@dataclass
class YouTubeVideoInfo:
    video_id: str
    title: str
    channel: str
    duration: float
    timestamp: float
    frame_path: Path
    url: str


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = (
        [FONT_BOLD_PATH, FALLBACK_BOLD_FONT]
        if bold
        else [FONT_REGULAR_PATH, FALLBACK_REGULAR_FONT]
    )
    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _truncate_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int
) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "..."
    ell_w = draw.textlength(ellipsis, font=font)
    out = text
    while out and draw.textlength(out, font=font) + ell_w > max_width:
        out = out[:-1]
    return out.rstrip() + ellipsis


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> List[str]:
    words = text.split()
    if not words:
        return []
    lines: List[str] = []
    current = ""
    for idx, word in enumerate(words):
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            if not current:
                lines.append(_truncate_text(draw, word, font, max_width))
                current = ""
            else:
                lines.append(current)
                current = word
            if len(lines) == max_lines - 1:
                remaining = " ".join([current] + words[idx + 1 :]).strip()
                if remaining:
                    lines.append(_truncate_text(draw, remaining, font, max_width))
                return lines
    if current and len(lines) < max_lines:
        lines.append(_truncate_text(draw, current, font, max_width))
    return lines


def load_recommended_pool() -> List[Dict[str, Any]]:
    if not RECOMMENDED_JSON.exists():
        return []
    data = json.loads(RECOMMENDED_JSON.read_text(encoding="utf-8"))
    return list(data.get("videos", []))


def sample_recommended_videos(
    count: int = 5,
    *,
    exclude_id: Optional[str] = None,
    seed: Optional[int] = None,
) -> List[Dict[str, Any]]:
    pool = [v for v in load_recommended_pool() if v.get("id") != exclude_id]
    if not pool:
        return []
    rng = random.Random(seed) if seed is not None else random
    if len(pool) <= count:
        selected = list(pool)
        rng.shuffle(selected)
        return selected
    return rng.sample(pool, count)


def extract_youtube_frame_and_meta(
    url: str,
    out_frame_path: Path,
    *,
    timestamp_mode: str = "random",
    explicit_timestamp: Optional[float] = None,
) -> YouTubeVideoInfo:
    """Fetch YouTube metadata via yt-dlp and extract one video frame via ffmpeg."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 30,
        "retries": 2,
        "noplaylist": True,
        "ignore_no_formats_error": True,
        "format": "bestvideo[height<=720][ext=mp4]/best[height<=720]/best",
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    video_id = info.get("id") or "video"
    title = info.get("title") or "Untitled Video"
    channel = info.get("channel") or info.get("uploader") or "YouTube"
    duration = float(info.get("duration") or 0)
    stream_url = info.get("url")
    if not stream_url and info.get("requested_formats"):
        stream_url = info["requested_formats"][0].get("url")

    if explicit_timestamp is not None:
        ts = max(0.0, min(explicit_timestamp, max(0.0, duration - 1.0)))
    elif duration > 6:
        if timestamp_mode == "middle":
            ts = duration * 0.5
        else:
            ts = random.uniform(duration * 0.12, duration * 0.85)
    else:
        ts = 0.0

    out_frame_path.parent.mkdir(parents=True, exist_ok=True)
    extracted = False
    if stream_url:
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{ts:.2f}",
            "-i",
            stream_url,
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(out_frame_path),
        ]
        result = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30
        )
        extracted = result.returncode == 0 and out_frame_path.exists()

    if not extracted:
        import requests

        thumb_url = (
            f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
            if video_id
            else info.get("thumbnail")
        )
        resp = requests.get(thumb_url, timeout=15)
        if resp.status_code != 200:
            resp = requests.get(info.get("thumbnail"), timeout=15)
        resp.raise_for_status()
        Image.open(io.BytesIO(resp.content)).convert("RGB").save(out_frame_path)

    return YouTubeVideoInfo(
        video_id=video_id,
        title=title,
        channel=channel,
        duration=duration,
        timestamp=ts,
        frame_path=out_frame_path,
        url=f"youtube.com/watch?v={video_id}",
    )


def _paste_rounded(
    canvas: Image.Image,
    overlay: Image.Image,
    box: Tuple[int, int, int, int],
    radius: int = 8,
) -> None:
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    fitted = ImageOps.fit(overlay.convert("RGB"), (w, h), method=Image.Resampling.LANCZOS)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    canvas.paste(fitted, (x1, y1), mask)


def _draw_youtube_scrubber(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    timestamp: float,
    duration: float,
) -> None:
    """Draw a crisp realistic YouTube bottom gradient + red progress bar."""
    if duration <= 0:
        return
    x1, y1, x2, y2 = box
    w = x2 - x1
    grad_h = 42
    overlay = Image.new("RGBA", (w, grad_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for row in range(grad_h):
        alpha = int(175 * (row / grad_h) ** 1.4)
        odraw.line([(0, row), (w, row)], fill=(0, 0, 0, alpha))

    pad_x = 12
    bar_y = 12
    bar_h = 3
    track_w = w - pad_x * 2
    progress = max(0.02, min(0.98, timestamp / duration))
    fill_w = int(track_w * progress)
    odraw.rectangle(
        (pad_x, bar_y, pad_x + track_w, bar_y + bar_h), fill=(255, 255, 255, 85)
    )
    odraw.rectangle(
        (pad_x, bar_y, pad_x + fill_w, bar_y + bar_h), fill=(255, 0, 0, 255)
    )
    cx = pad_x + fill_w
    cy = bar_y + bar_h // 2
    odraw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=(255, 0, 0, 255))

    # Pause bars
    odraw.rectangle((pad_x + 4, 22, pad_x + 7, 33), fill=(255, 255, 255, 240))
    odraw.rectangle((pad_x + 10, 22, pad_x + 13, 33), fill=(255, 255, 255, 240))
    ts_font = _load_font(11, bold=False)
    ts_text = f"{_format_timestamp(timestamp)} / {_format_timestamp(duration)}"
    odraw.text((pad_x + 28, 21), ts_text, font=ts_font, fill=(255, 255, 255, 240))

    corner_mask = Image.new("L", (w, grad_h), 0)
    ImageDraw.Draw(corner_mask).rounded_rectangle(
        (0, -24, w - 1, grad_h - 1), radius=10, fill=255
    )

    base_rgba = canvas.convert("RGBA")
    clipped = Image.composite(
        overlay, Image.new("RGBA", (w, grad_h), (0, 0, 0, 0)), corner_mask
    )
    base_rgba.alpha_composite(clipped, (x1, y2 - grad_h))
    canvas.paste(base_rgba.convert("RGB"))


def _draw_channel_and_actions(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    channel_name: str,
    base_img: Image.Image,
) -> None:
    """Draw the crisp YouTube channel row + action pills below the video title."""
    row_y = 486
    # Channel avatar circle
    avatar_box = (12, row_y, 44, row_y + 32)
    draw.ellipse(avatar_box, fill=(45, 52, 64))
    initial_font = _load_font(14, bold=True)
    initial = (channel_name[:1] or "Y").upper()
    iw = draw.textlength(initial, font=initial_font)
    draw.text((28 - iw / 2, row_y + 7), initial, font=initial_font, fill=(255, 255, 255))

    # Channel name + subs
    ch_font = _load_font(12, bold=True)
    sub_font = _load_font(10, bold=False)
    ch_text = _truncate_text(draw, channel_name, ch_font, 155)
    draw.text((54, row_y + 2), ch_text, font=ch_font, fill=(15, 15, 15))
    draw.text((54, row_y + 18), "124K subscribers", font=sub_font, fill=(96, 96, 96))

    # Subscribe pill
    sub_x = max(145, 54 + int(draw.textlength(ch_text, font=ch_font)) + 16)
    sub_x = min(sub_x, 220)
    sub_btn_font = _load_font(11, bold=True)
    draw.rounded_rectangle((sub_x, row_y + 2, sub_x + 78, row_y + 30), radius=14, fill=(15, 15, 15))
    sw = draw.textlength("Subscribe", font=sub_btn_font)
    draw.text((sub_x + (78 - sw) / 2, row_y + 9), "Subscribe", font=sub_btn_font, fill=(255, 255, 255))

    # Right-side action pills (clean crisp pills using real icons cropped from youtube_base.png)
    pill_fill = (242, 242, 242)
    pill_font = _load_font(11, bold=True)

    # Like / Dislike pill
    like_x = 468
    draw.rounded_rectangle((like_x, row_y + 2, like_x + 104, row_y + 30), radius=14, fill=pill_fill)
    # Crop crisp thumbs-up & thumbs-down icons from youtube_base.png
    like_icon = base_img.crop((491, 622, 509, 639))
    dislike_icon = base_img.crop((563, 622, 581, 639))
    canvas.paste(like_icon, (like_x + 10, row_y + 8))
    draw.text((like_x + 31, row_y + 9), "1.2K", font=pill_font, fill=(15, 15, 15))
    draw.line([(like_x + 68, row_y + 7), (like_x + 68, row_y + 25)], fill=(210, 210, 210), width=1)
    canvas.paste(dislike_icon, (like_x + 76, row_y + 8))

    # Share pill
    share_x = 580
    draw.rounded_rectangle((share_x, row_y + 2, share_x + 76, row_y + 30), radius=14, fill=pill_fill)
    share_icon = base_img.crop((607, 622, 626, 639))
    canvas.paste(share_icon, (share_x + 9, row_y + 8))
    draw.text((share_x + 31, row_y + 9), "Share", font=pill_font, fill=(15, 15, 15))

    # More (...) circle pill
    more_x = 664
    draw.ellipse((more_x, row_y + 2, more_x + 28, row_y + 30), fill=pill_fill)
    for dx in (-5, 0, 5):
        draw.ellipse((more_x + 13 + dx, row_y + 15, more_x + 15 + dx, row_y + 17), fill=(15, 15, 15))

    # Description preview box at bottom (makes 16:9 framing feel 100% real)
    desc_y = 528
    draw.rounded_rectangle((12, desc_y, 711, 570), radius=10, fill=(242, 242, 242))
    desc_bold = _load_font(11, bold=True)
    desc_reg = _load_font(11, bold=False)
    draw.text((24, desc_y + 10), "48K views  3 days ago", font=desc_bold, fill=(15, 15, 15))
    draw.text((24, desc_y + 26), "...more", font=desc_reg, fill=(96, 96, 96))


def render_youtube_reaction(
    *,
    video_frame: Image.Image,
    video_title: str,
    video_url: str,
    channel_name: Optional[str] = None,
    reaction_image_path: Path,
    recommended_videos: Optional[Sequence[Dict[str, Any]]] = None,
    timestamp: float = 0.0,
    duration: float = 0.0,
    show_scrubber: bool = True,
    output_path: Optional[Path] = None,
) -> Image.Image:
    """Composite a crisp Forsen YouTube-watching stream screenshot (no Chrome tab bar)."""
    base_path = TEMPLATES_DIR / "youtube_base.png"
    base_img = Image.open(base_path).convert("RGB")

    # Crisp pure-white 16:9 canvas with the real lossless YouTube header pasted at top
    canvas = Image.new("RGB", YOUTUBE_CANVAS_SIZE, (255, 255, 255))
    header = base_img.crop((0, 0, YOUTUBE_CANVAS_SIZE[0], HEADER_HEIGHT))
    canvas.paste(header, (0, 0))

    draw = ImageDraw.Draw(canvas)

    # 1. Main video player frame (exact 16:9 with 10px rounded corners like YouTube)
    _paste_rounded(canvas, video_frame, PLAYER_BOX, radius=10)
    if show_scrubber and duration > 0:
        _draw_youtube_scrubber(canvas, PLAYER_BOX, timestamp, duration)
        draw = ImageDraw.Draw(canvas)

    # 2. Main video title below player
    title_font = _load_font(16, bold=True)
    main_title = _truncate_text(
        draw, video_title, title_font, PLAYER_BOX[2] - PLAYER_BOX[0] - 4
    )
    draw.text((12, 458), main_title, font=title_font, fill=(15, 15, 15))

    # 3. Channel row + Subscribe/Like/Share + description preview
    _draw_channel_and_actions(canvas, draw, channel_name or "YouTube", base_img)

    # 4. Right sidebar recommended videos (below Forsen's top-right webcam)
    recs = (
        list(recommended_videos)
        if recommended_videos is not None
        else sample_recommended_videos(5)
    )

    rec_title_font = _load_font(11, bold=True)
    rec_meta_font = _load_font(10, bold=False)
    dur_font = _load_font(9, bold=True)

    thumb_x = 724
    thumb_w = 148
    thumb_h = 83  # exact 16:9
    text_x = 880
    text_max_w = 124
    row_start_y = 202
    row_step = 91

    for idx, rec in enumerate(recs[:5]):
        ry = row_start_y + idx * row_step
        if ry >= YOUTUBE_CANVAS_SIZE[1] - 6:
            break

        thumb_bottom = min(ry + thumb_h, YOUTUBE_CANVAS_SIZE[1])
        thumb_path = RECOMMENDED_THUMBS_DIR / rec.get("thumbnail", "")
        if thumb_path.exists():
            with Image.open(thumb_path) as t_img:
                # Render full 16:9 rounded thumb first, then clip cleanly if at bottom edge
                full_t = ImageOps.fit(
                    t_img.convert("RGB"), (thumb_w, thumb_h), method=Image.Resampling.LANCZOS
                )
                mask = Image.new("L", (thumb_w, thumb_h), 0)
                ImageDraw.Draw(mask).rounded_rectangle(
                    (0, 0, thumb_w - 1, thumb_h - 1), radius=7, fill=255
                )
                vis_h = thumb_bottom - ry
                if vis_h < thumb_h:
                    full_t = full_t.crop((0, 0, thumb_w, vis_h))
                    mask = mask.crop((0, 0, thumb_w, vis_h))
                canvas.paste(full_t, (thumb_x, ry), mask)
        else:
            draw.rounded_rectangle(
                (thumb_x, ry, thumb_x + thumb_w, thumb_bottom),
                radius=7,
                fill=(30, 30, 30),
            )

        # Duration badge
        dur = rec.get("duration")
        if dur and ry + thumb_h <= YOUTUBE_CANVAS_SIZE[1] - 2:
            dw = int(draw.textlength(dur, font=dur_font))
            bx2 = thumb_x + thumb_w - 4
            by2 = ry + thumb_h - 4
            bx1 = bx2 - dw - 8
            by1 = by2 - 14
            draw.rounded_rectangle((bx1, by1, bx2, by2), radius=3, fill=(15, 15, 15))
            draw.text((bx1 + 4, by1 + 2), dur, font=dur_font, fill=(255, 255, 255))

        # Title (up to 2 lines)
        lines = _wrap_text(draw, rec.get("title", ""), rec_title_font, text_max_w, max_lines=2)
        ty = ry + 1
        for line in lines:
            if ty + 12 <= YOUTUBE_CANVAS_SIZE[1]:
                draw.text((text_x, ty), line, font=rec_title_font, fill=(15, 15, 15))
            ty += 14

        # Channel
        if ty + 11 <= YOUTUBE_CANVAS_SIZE[1]:
            ch = _truncate_text(draw, rec.get("channel", ""), rec_meta_font, text_max_w)
            draw.text((text_x, ty + 2), ch, font=rec_meta_font, fill=(96, 96, 96))
            ty += 14

        # Views • Age
        if ty + 11 <= YOUTUBE_CANVAS_SIZE[1]:
            meta = f"{rec.get('views', '')} • {rec.get('age', '')}".strip(" •")
            meta = _truncate_text(draw, meta, rec_meta_font, text_max_w)
            draw.text((text_x, ty + 1), meta, font=rec_meta_font, fill=(96, 96, 96))

        # 3-dot menu icon
        for dot_i in range(3):
            dy = ry + 4 + dot_i * 4
            if dy + 2 <= YOUTUBE_CANVAS_SIZE[1]:
                draw.ellipse((1011, dy, 1013, dy + 2), fill=(96, 96, 96))

    # 5. Forsen webcam overlay (top-right)
    with Image.open(reaction_image_path) as cam_img:
        cam_w = WEBCAM_BOX[2] - WEBCAM_BOX[0]
        cam_h = WEBCAM_BOX[3] - WEBCAM_BOX[1]
        cam_fitted = ImageOps.fit(
            cam_img.convert("RGB"), (cam_w, cam_h), method=Image.Resampling.LANCZOS
        )
        canvas.paste(cam_fitted, (WEBCAM_BOX[0], WEBCAM_BOX[1]))

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output_path)

    return canvas


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Test Forsen Reacts YouTube renderer.")
    parser.add_argument("url", help="YouTube video URL to react to.")
    parser.add_argument(
        "--reaction",
        default=str(REACTIONS_DIR / "shoe_head.jpg"),
        help="Path to Forsen webcam reaction image.",
    )
    parser.add_argument(
        "--timestamp",
        type=float,
        default=None,
        help="Explicit timestamp in seconds (default: random).",
    )
    parser.add_argument(
        "--mode",
        choices=["random", "middle"],
        default="random",
        help="Timestamp selection mode if --timestamp is not set.",
    )
    parser.add_argument(
        "--no-scrubber",
        action="store_true",
        help="Hide the YouTube bottom scrubber bar.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Random seed for reproducible recommended sidebar shuffling.",
    )
    parser.add_argument("--out", required=True, help="Output PNG path.")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmpdir:
        frame_path = Path(tmpdir) / "frame.jpg"
        info = extract_youtube_frame_and_meta(
            args.url,
            frame_path,
            timestamp_mode=args.mode,
            explicit_timestamp=args.timestamp,
        )
        recs = sample_recommended_videos(5, exclude_id=info.video_id, seed=args.seed)
        with Image.open(info.frame_path) as frame_img:
            render_youtube_reaction(
                video_frame=frame_img,
                video_title=info.title,
                video_url=info.url,
                channel_name=info.channel,
                reaction_image_path=Path(args.reaction),
                recommended_videos=recs,
                timestamp=info.timestamp,
                duration=info.duration,
                show_scrubber=not args.no_scrubber,
                output_path=Path(args.out),
            )
    print(f"Rendered: {args.out}")
    print(
        f"  Video: {info.title} ({info.channel}) @ {_format_timestamp(info.timestamp)} / {_format_timestamp(info.duration)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
