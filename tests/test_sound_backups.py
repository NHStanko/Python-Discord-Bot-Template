import asyncio
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cogs import voice


@pytest.mark.parametrize("extension", ["mp3", "wav"])
def test_import_preserves_deleted_sound(tmp_path, monkeypatch, extension):
    originals = tmp_path / "original"
    originals.mkdir()
    backup = originals / f"bell.{extension}"
    backup.write_bytes(b"old")
    monkeypatch.setattr(voice, "SOUNDS_DIR", tmp_path)
    monkeypatch.setattr(voice, "SOUNDS_ORIGINAL_DIR", originals)
    monkeypatch.setattr(voice, "SOUNDS_TEMP_DIR", tmp_path / "temp")

    def downloader(options):
        client = Mock()
        client.download.side_effect = lambda urls: Path(
            options["outtmpl"] % {"ext": "mp3"}
        ).write_bytes(b"input")
        return nullcontext(client)

    async def convert(args):
        Path(args[-1]).write_bytes(b"new")

    monkeypatch.setattr(voice, "YoutubeDL", downloader)
    monkeypatch.setattr(voice, "run_ffmpeg", convert)
    cog = voice.Voice(SimpleNamespace())
    cog.require_sound_manager = AsyncMock(return_value=True)
    ctx = SimpleNamespace(send=AsyncMock(), defer=AsyncMock())

    async def exercise():
        await cog.add_youtube.callback(cog, ctx, "https://youtu.be/example", "bell")
        assert "/restore" in ctx.send.call_args.args[0]
        assert backup.read_bytes() == b"old"
        assert not (tmp_path / "bell.mp3").exists()
        await cog.restore.callback(cog, ctx, sound="bell")
        assert (tmp_path / backup.name).read_bytes() == b"old"

    asyncio.run(exercise())
