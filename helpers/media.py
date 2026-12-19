"""Bound expensive media jobs and finish cleanup before releasing their slots."""

import asyncio
from contextlib import contextmanager
from weakref import WeakKeyDictionary, WeakSet

MAX_MEDIA_JOBS = 2
_active = WeakKeyDictionary()
_closing = WeakSet()


class MediaBusy(RuntimeError):
    pass


def active_job_count() -> int:
    return len(_active.get(asyncio.get_running_loop(), ()))


@contextmanager
def media_job():
    """Reserve capacity immediately, without queuing more Discord requests."""
    loop = asyncio.get_running_loop()
    tasks = _active.setdefault(loop, set())
    task = asyncio.current_task()
    if task in tasks:
        # An import can use the shared FFmpeg runner inside its reservation.
        yield
        return
    if loop in _closing or len(tasks) >= MAX_MEDIA_JOBS:
        raise MediaBusy("Media processing is busy. Please try again shortly.")
    tasks.add(task)
    try:
        yield
    finally:
        tasks.remove(task)


async def close_media_jobs():
    loop = asyncio.get_running_loop()
    _closing.add(loop)
    tasks = _active.get(loop, set()) - {asyncio.current_task()}
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def finish_thread(func, *args, **kwargs):
    """A thread cannot be cancelled safely while it still owns temporary files."""
    worker = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


async def run_media_process(*command, timeout, cwd=None):
    """Run a finite conversion or scrape and reap the child on every exit."""
    with media_job():
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *command, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        )
        try:
            process = await asyncio.shield(spawn)
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except BaseException:
            # Cancellation can arrive after the OS starts a child but before
            # create_subprocess_exec hands its handle back to this task.
            process = await spawn
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.communicate()
            raise
        return process.returncode, stdout, stderr
