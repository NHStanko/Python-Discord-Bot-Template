"""On-demand, read-only diagnostics for the owner health command."""

import asyncio
import math
import sqlite3
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import discord
import psutil

from helpers import db_manager, media

MIB = 1024 * 1024


def _database_latency():
    start = time.perf_counter()
    try:
        uri = Path(db_manager.DATABASE_PATH).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
            db.execute("SELECT user_id FROM money LIMIT 1").fetchone()
    except (OSError, sqlite3.Error):
        return "Unavailable"
    return f"{(time.perf_counter() - start) * 1000:.1f} ms"


def _temporary_usage(directories):
    total = 0
    try:
        for root in directories:
            for path in root.rglob("*"):
                if not path.is_symlink() and path.is_file():
                    total += path.stat().st_size
    except OSError:
        return "Unavailable"
    return f"{total / MIB:.1f} MiB"


def _process_sample(pid=None):
    try:
        process = psutil.Process(pid)
        cpu = process.cpu_percent(interval=0.2)
        rss = process.memory_info().rss / MIB
        uptime = max(0, int(time.time() - process.create_time()))
        return f"{cpu:.1f}% CPU · {rss:.1f} MiB RSS", str(timedelta(seconds=uptime))
    except (psutil.Error, OSError):
        return "Unavailable", "Unavailable"


async def _loop_delay():
    loop = asyncio.get_running_loop()
    start = loop.time()
    await asyncio.sleep(0.1)
    return f"{max(0, loop.time() - start - 0.1) * 1000:.1f} ms"


async def health_embed(bot):
    cog = bot.get_cog("tts")
    directories = [Path("sounds/temp")]
    worker = None
    state = "Cog unloaded"
    if cog is not None:
        directories.append(cog.store.generated_dir)
        worker = cog.tts.worker_pid
        state = "Busy" if cog.tts.busy else ("Idle" if worker else "Stopped")

    probes = [
        asyncio.to_thread(_process_sample),
        asyncio.to_thread(_database_latency),
        asyncio.to_thread(_temporary_usage, directories),
        _loop_delay(),
    ]
    if worker:
        probes.append(asyncio.to_thread(_process_sample, worker))
    (resources, uptime), database, usage, delay, *tts = await asyncio.gather(*probes)
    if tts:
        state += f" · {tts[0][0]}"

    latency = bot.latency
    gateway = f"{latency * 1000:.0f} ms" if math.isfinite(latency) else "Unavailable"
    clients = bot.voice_clients
    connected = sum(client.is_connected() for client in clients)
    missing = sorted(bot.startup_extensions.difference(bot.extensions))
    extensions = f"{len(bot.extensions)} loaded"
    if missing:
        extensions += " · Missing " + ", ".join(missing)
    embed = discord.Embed(title="Bot health", timestamp=discord.utils.utcnow())
    for name, value in (
        ("Uptime", uptime),
        ("Discord latency", gateway),
        ("Event loop delay", delay),
        ("Bot process", resources),
        ("TTS worker", state),
        ("Media jobs", f"{media.active_job_count()} / {media.MAX_MEDIA_JOBS}"),
        ("Voice clients", f"{connected} / {len(clients)} connected"),
        ("Database read", database),
        ("Temporary audio", usage),
        ("Extensions", extensions[:1024]),
    ):
        embed.add_field(name=name, value=value)
    embed.set_footer(text="CPU sampled over 200 ms · 100% per core")
    return embed
