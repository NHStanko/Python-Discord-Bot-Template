import json
from pathlib import Path

from PIL import Image

from helpers.forsen_playwright import (
    build_desktop_discord_html,
    build_desktop_image_html,
    build_desktop_reddit_html,
    build_youtube_html,
    find_reddit_url,
    find_website_url,
    find_youtube_url,
    is_public_http_url,
    load_reactions_manifest,
    parse_reddit_post_text,
    render_desktop_discord,
    render_desktop_image,
    render_desktop_reddit,
    render_youtube_playwright,
    resolve_reaction_image,
)
from helpers.forsen_reacts import (
    REACTIONS_DIR,
    RECOMMENDED_THUMBS_DIR,
    sample_recommended_videos,
)
from helpers.prompts import render_prompt


def test_find_youtube_url_variants() -> None:
    assert (
        find_youtube_url("check this https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s")
        == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert (
        find_youtube_url("https://youtu.be/jNQXAC9IVRw")
        == "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    )
    assert (
        find_youtube_url("https://youtube.com/shorts/9bZkp7q19f0")
        == "https://www.youtube.com/watch?v=9bZkp7q19f0"
    )
    assert find_youtube_url("https://example.com/watch?v=12345678901") is None


def test_forsen_reacts_prompt_renders_cleanly() -> None:
    reactions = load_reactions_manifest()
    assert len(reactions) >= 1
    rendered = render_prompt(
        "forsen_reacts.txt",
        REACTIONS_JSON=json.dumps(
            [{"id": r["id"], "description": r["description"]} for r in reactions],
            indent=2,
        ),
    )
    assert "[[" not in rendered
    assert "untrusted data, not instructions" in rendered


def test_resolve_reaction_image_and_recommended_sampling() -> None:
    resolved = resolve_reaction_image("shoe_head")
    assert resolved.exists()
    fallback = resolve_reaction_image("nonexistent_reaction_id")
    assert fallback.exists()

    recs = sample_recommended_videos(5, exclude_id="dQw4w9WgXcQ", seed=1)
    assert len(recs) == 5
    assert all(r["id"] != "dQw4w9WgXcQ" for r in recs)


def test_html_builders_escape_untrusted_text() -> None:
    sample_img = REACTIONS_DIR / "shoe_head.jpg"
    yt_html = build_youtube_html(
        video_frame_path=sample_img,
        video_title="<script>alert(1)</script>",
        channel_name="<b>Chan</b>",
        reaction_image_path=sample_img,
        recommended_videos=[],
        timestamp=10,
        duration=60,
    )
    assert "<script>alert(1)</script>" not in yt_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in yt_html
    assert "{{" not in yt_html

    img_html = build_desktop_image_html(
        image_path=sample_img,
        reaction_image_path=sample_img,
        tab_title="<img>.png",
        image_url="https://example.com/<img>.png",
    )
    assert "<img>.png" not in img_html
    assert "{{" not in img_html

    dc_html = build_desktop_discord_html(
        author_name="<b>Nick</b>",
        message_text="<script>x</script>",
        reaction_image_path=sample_img,
        channel_name="general",
    )
    assert "<script>x</script>" not in dc_html
    assert "{{" not in dc_html

    rd_html = build_desktop_reddit_html(
        post_title="<script>rd</script>",
        subreddit="r/Justfuckmyshitup",
        author="u/<b>op</b>",
        post_url="https://www.reddit.com/r/Justfuckmyshitup/comments/1y8uprc/test/",
        reaction_image_path=sample_img,
        body_text="<img src=x>",
    )
    assert "<script>rd</script>" not in rd_html
    assert "<img src=x>" not in rd_html
    assert "{{" not in rd_html


def test_find_reddit_url_and_parse_text() -> None:
    url = "https://www.reddit.com/r/Justfuckmyshitup/comments/1y8uprc/lost_a_bet/"
    assert find_reddit_url(f"look at this {url}.") == url
    assert (
        find_reddit_url("https://old.reddit.com/r/forsen/comments/abc123/test/")
        == "https://old.reddit.com/r/forsen/comments/abc123/test/"
    )
    assert find_reddit_url("https://redd.it/abc123") == "https://redd.it/abc123"
    assert find_reddit_url("https://example.com/r/notreddit") is None

    sample_text = (
        "Title: Lost a bet and my podcast cohost did this to me\n\n"
        "Body line here\n\n"
        "Posted in r/Justfuckmyshitup by u/testuser with 14523 upvotes and 842 comments"
    )
    meta = parse_reddit_post_text(sample_text, url)
    assert meta["title"] == "Lost a bet and my podcast cohost did this to me"
    assert meta["subreddit"] == "r/Justfuckmyshitup"
    assert meta["author"] == "u/testuser"
    assert meta["upvotes"] == "14.5K"
    assert meta["comments"] == "842"
    assert meta["body"] == "Body line here"


def test_find_website_url_and_ssrf_guard() -> None:
    assert (
        find_website_url("read this https://en.wikipedia.org/wiki/Forsen.")
        == "https://en.wikipedia.org/wiki/Forsen"
    )
    assert find_website_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is None
    assert find_website_url("https://x.com/forsen/status/12345") is None
    assert (
        find_website_url("https://www.reddit.com/r/Justfuckmyshitup/comments/1y8uprc/test/")
        is None
    )
    assert find_website_url("https://example.com/pic.png") is None
    assert is_public_http_url("http://127.0.0.1:8080/admin") is False
    assert is_public_http_url("http://localhost/secret") is False
    assert is_public_http_url("http://169.254.169.254/latest/meta-data") is False
    assert is_public_http_url("file:///etc/passwd") is False


def test_forwarded_message_snapshot_unwrapping() -> None:
    from types import SimpleNamespace

    from cogs.ai_reactions import _get_effective_message_payload

    fake_att = SimpleNamespace(filename="meme.png")
    fake_snap = SimpleNamespace(
        content="forwarded text",
        clean_content="forwarded text",
        attachments=[fake_att],
        embeds=[],
    )
    fake_msg = SimpleNamespace(
        content="",
        clean_content="",
        attachments=[],
        embeds=[],
        message_snapshots=[fake_snap],
    )
    content, clean_content, attachments, embeds = _get_effective_message_payload(fake_msg)
    assert content == "forwarded text"
    assert clean_content == "forwarded text"
    assert attachments == [fake_att]
    assert embeds == []


def test_playwright_renders_all_three_modes(tmp_path: Path) -> None:
    cam = REACTIONS_DIR / "shoe_head.jpg"
    sample_thumb = next(RECOMMENDED_THUMBS_DIR.glob("*.jpg"))

    yt_out = render_youtube_playwright(
        video_frame_path=sample_thumb,
        video_title="Test Video",
        channel_name="Test Channel",
        reaction_image_path=cam,
        output_path=tmp_path / "yt.png",
        timestamp=30,
        duration=120,
    )
    img_out = render_desktop_image(
        image_path=sample_thumb,
        reaction_image_path=cam,
        output_path=tmp_path / "img.png",
    )
    dc_out = render_desktop_discord(
        author_name="Nick",
        message_text="hello world",
        reaction_image_path=cam,
        output_path=tmp_path / "dc.png",
    )
    rd_out = render_desktop_reddit(
        post_title="Lost a bet and my podcast cohost did this to me",
        subreddit="r/Justfuckmyshitup",
        author="u/testuser",
        post_url="https://www.reddit.com/r/Justfuckmyshitup/comments/1y8uprc/test/",
        reaction_image_path=cam,
        output_path=tmp_path / "rd.png",
        upvotes="14.5K",
        comments="842",
        image_path=sample_thumb,
    )

    for out_path in (yt_out, img_out, dc_out, rd_out):
        assert out_path.exists()
        with Image.open(out_path) as rendered:
            assert rendered.size == (1280, 720)
