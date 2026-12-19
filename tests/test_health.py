import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cogs.owner import Owner
from helpers import db_manager, health, media
from helpers.tts_service import ChatterboxTTSService
from helpers.voice_store import VoiceStore


@pytest.mark.parametrize("configured, application_owner", [(True, False), (False, True), (False, False)])
def test_health_is_private_and_owner_only(monkeypatch, configured, application_owner):
    bot = SimpleNamespace(
        config={"owners": [42] if configured else []},
        is_owner=AsyncMock(return_value=application_owner),
    )
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42), response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    probe = AsyncMock(return_value="private data")
    monkeypatch.setattr("cogs.owner.health_embed", probe)
    asyncio.run(Owner.health.callback(Owner(bot), interaction))
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    if configured or application_owner:
        probe.assert_awaited_once_with(bot)
        interaction.edit_original_response.assert_awaited_once_with(embed="private data")
    else:
        probe.assert_not_awaited()
        assert "Only bot owners" in interaction.edit_original_response.await_args.kwargs["content"]


def test_health_snapshot_does_not_start_worker_or_create_database(tmp_path, monkeypatch):
    store = VoiceStore(tmp_path / "tts")
    service = ChatterboxTTSService(store)
    (store.generated_dir / "playing.wav").write_bytes(bytes(1024 * 1024))
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "db.sqlite"
    monkeypatch.setattr(db_manager, "DATABASE_PATH", str(path))
    bot = SimpleNamespace(
        get_cog=Mock(return_value=SimpleNamespace(store=store, tts=service)),
        latency=float("nan"), voice_clients=[SimpleNamespace(is_connected=lambda: True)],
        extensions={"cogs.owner": object()}, startup_extensions={"cogs.owner", "cogs.fun"},
    )

    async def exercise():
        with media.media_job():
            embed = await health.health_embed(bot)
        fields = {f.name: f.value for f in embed.fields}
        assert fields["Database read"] == "Unavailable" and not path.exists()
        assert fields["Discord latency"] == "Unavailable"
        assert fields["TTS worker"] == "Stopped" and service._worker is None
        assert fields["Media jobs"] == "1 / 2"
        assert fields["Temporary audio"] == "1.0 MiB"
        assert fields["Voice clients"] == "1 / 1 connected"
        assert "cogs.fun" in fields["Extensions"]
        await db_manager.init_db()
        service._worker = SimpleNamespace(pid=os.getpid(), returncode=None)
        embed = await health.health_embed(bot)
        fields = {f.name: f.value for f in embed.fields}
        assert fields["Database read"].endswith(" ms")
        assert "MiB RSS" in fields["TTS worker"]

    asyncio.run(exercise())


def test_worker_disappearing_during_sample_is_nonfatal(monkeypatch):
    monkeypatch.setattr(health.psutil, "Process", Mock(side_effect=health.psutil.NoSuchProcess(1)))
    assert health._process_sample(1) == ("Unavailable", "Unavailable")
