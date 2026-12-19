import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cogs import ai_reactions
from helpers import media


def test_saturation_rejects_reactions_and_processes_then_releases_slots(monkeypatch):
    async def exercise():
        spawn = AsyncMock()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        release = asyncio.Event()
        ready = asyncio.Queue()

        async def hold():
            with media.media_job():
                ready.put_nowait(True)
                await release.wait()

        jobs = [asyncio.create_task(hold()) for _ in range(2)]
        for _ in jobs:
            await ready.get()
        try:
            with pytest.raises(media.MediaBusy):
                await media.run_media_process("ffmpeg", timeout=1)
            spawn.assert_not_called()
            interaction = SimpleNamespace(
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await ai_reactions.forsen_reacts(interaction, None)
            assert "busy" in interaction.followup.send.await_args.args[0]
        finally:
            release.set()
            await asyncio.gather(*jobs)
        with media.media_job():
            with media.media_job():
                pass

    asyncio.run(exercise())


def test_shutdown_waits_for_thread_before_cleanup():
    async def exercise():
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def download():
            started.set()
            release.wait(5)
            finished.set()

        async def job():
            with media.media_job():
                try:
                    await media.finish_thread(download)
                finally:
                    assert finished.is_set()

        task = asyncio.create_task(job())
        assert await asyncio.to_thread(started.wait, 2)
        shutdown = asyncio.create_task(media.close_media_jobs())
        await asyncio.sleep(0)
        assert not shutdown.done()
        release.set()
        await shutdown
        assert task.cancelled()
        with pytest.raises(media.MediaBusy):
            with media.media_job():
                pass

    asyncio.run(exercise())


def test_cancel_during_spawn_still_reaps_child(monkeypatch):
    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        child = SimpleNamespace(returncode=None, kill=Mock(), communicate=AsyncMock())

        async def spawn(*args, **kwargs):
            started.set()
            await release.wait()
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        task = asyncio.create_task(media.run_media_process("scraper", timeout=60))
        await started.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        child.kill.assert_called_once()
        child.communicate.assert_awaited_once()

    asyncio.run(exercise())


def test_timeout_handles_child_exiting_before_kill(monkeypatch):
    child = SimpleNamespace(
        returncode=None,
        kill=Mock(side_effect=ProcessLookupError),
        communicate=AsyncMock(side_effect=[TimeoutError(), (b"", b"")]),
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    with pytest.raises(TimeoutError):
        asyncio.run(media.run_media_process("ffmpeg", timeout=1))
    assert child.communicate.await_count == 2
