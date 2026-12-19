import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs import voice


def test_single_download_reaches_conversion(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "SOUNDS_DIR", tmp_path)
    monkeypatch.setattr(voice, "SOUNDS_ORIGINAL_DIR", tmp_path / "original")
    monkeypatch.setattr(voice, "SOUNDS_TEMP_DIR", tmp_path / "temp")
    # Exercise real yt-dlp completion semantics with an offline fixture.
    monkeypatch.setattr(
        voice, "validate_youtube_url", lambda url: "data:audio/mpeg;base64,SUQzAwAAAAAA"
    )

    async def convert(args):
        assert Path(args[args.index("-i") + 1]).read_bytes().startswith(b"ID3")
        Path(args[-1]).write_bytes(b"audio")

    monkeypatch.setattr(voice, "run_ffmpeg", convert)
    cog = voice.Voice(SimpleNamespace())
    cog.require_sound_manager = AsyncMock(return_value=True)
    ctx = SimpleNamespace(send=AsyncMock())
    asyncio.run(cog.add_youtube.callback(cog, ctx, "https://youtu.be/example", "bell"))
    assert cog._files == {"bell": "bell.mp3"}, ctx.send.call_args
    assert (tmp_path / "bell.mp3").read_bytes() == b"audio"
