import asyncio
import logging
import random
import re
import shutil
import tempfile
from pathlib import Path
from time import perf_counter
from typing import List
from urllib.parse import urlparse
from weakref import WeakValueDictionary

import discord
from discord import FFmpegPCMAudio, app_commands
from discord.ext import commands
from discord.ext.commands import Context
from yt_dlp import YoutubeDL
from yt_dlp.utils import MaxDownloadsReached

from helpers import checks, db_manager

logger = logging.getLogger("discord_bot")

SOUND_EDIT_LOCKS: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


def sound_edit_lock(source: Path) -> asyncio.Lock:
    """Share a lock across editors of the same file."""
    key = source.resolve()
    lock = SOUND_EDIT_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        SOUND_EDIT_LOCKS[key] = lock
    return lock


async def copy_sound(source: Path, destination: Path) -> None:
    """Finish a worker copy before cancellation permits temporary file cleanup."""
    task = asyncio.create_task(asyncio.to_thread(shutil.copyfile, source, destination))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        # Retrieve a possible worker error before propagating cancellation.
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    task.result()


SOUNDS_DIR = Path("./sounds")
SOUNDS_TEMP_DIR = SOUNDS_DIR / "temp"
SOUNDS_ORIGINAL_DIR = SOUNDS_DIR / "original"
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}
SOUND_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$")


def validate_sound_name(name: str) -> str:
    """Validate a user-provided sound name before using it as a filename."""
    if not isinstance(name, str):
        raise ValueError("Sound names must be text")
    name = name.strip()
    if not SOUND_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            "Sound names must start with a letter or number and contain only "
            "letters, numbers, spaces, underscores, hyphens, or periods"
        )
    return name


def validate_youtube_url(link: str) -> str:
    """Accept only HTTPS URLs hosted by YouTube."""
    parsed = urlparse(link.strip())
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or hostname not in YOUTUBE_HOSTS:
        raise ValueError("Use a valid YouTube or youtu.be URL")
    return parsed.geturl()


def validate_time_range(start: int, duration: int) -> None:
    """Bound conversion times to avoid unbounded legacy downloads."""
    if not isinstance(start, int) or start < 0 or start > 86_400:
        raise ValueError("Start time must be between 0 and 86400 seconds")
    if not isinstance(duration, int) or not 1 <= duration <= 30:
        raise ValueError("Duration must be between 1 and 30 seconds")


def conversion_ffmpeg_args(
    source: Path, destination: Path, start: int, duration: int
) -> list[str]:
    """Build an argument-vector FFmpeg conversion command."""
    validate_time_range(start, duration)
    arguments = ["-y", "-ss", str(start), "-i", str(source)]
    arguments.extend(["-t", str(duration)])
    arguments.extend(["-vn", str(destination)])
    return arguments


async def run_ffmpeg(arguments: list[str], timeout: float = 120) -> None:
    """Run FFmpeg without blocking the event loop or invoking a shell."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        *arguments,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise RuntimeError("FFmpeg timed out") from exc
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
        raise
    if process.returncode:
        detail = stderr.decode(errors="replace").strip().splitlines()
        raise RuntimeError(
            f"FFmpeg failed: {detail[-1] if detail else 'unknown error'}"
        )

async def play_sound(context: Context, sound: str, *, allow_move=True) -> bool:
    channel = getattr(getattr(context.author, "voice", None), "channel", None)
    if channel is None:
        await context.send("You are not connected to a voice channel.", ephemeral=True)
        return False
    client = await context.bot.voice_connection_manager.connect(
        channel, allow_move=allow_move, protect_playback=True
    )
    if client is None:
        message = (
            "I am already playing music in another channel."
            if allow_move else "You are not connected to my voice channel."
        )
        await context.send(message, ephemeral=True)
        return False
    if client.is_playing() or client.is_paused():
        client.stop()
    start = perf_counter()
    logger.info(f"Playing {sound}")
    source = FFmpegPCMAudio(
        executable="ffmpeg", source=str(SOUNDS_DIR / sound), options="-af volume=0.75"
    )
    try:
        client.play(source)
    except Exception:
        source.cleanup()
        raise

    logger.info(f"Started playing {sound} after {perf_counter()-start} seconds")
    return True


def scan_sounds(directory: Path) -> dict[str, str]:
    return {path.stem: path.name for path in directory.iterdir() if path.is_file()}


async def stop_playing(guild: discord.Guild):
    if guild.voice_client:
        if guild.voice_client.is_playing():
            guild.voice_client.stop()


# Here we name the cog and create a new class for the cog.
class Voice(commands.Cog, name="voice"):
    def __init__(self, bot):
        self.bot = bot
        self._files: dict[str, str] = {}
        self._library_lock = asyncio.Lock()

    async def cog_load(self):
        try:
            await self._refresh_sounds()
        except OSError:
            logger.exception("Sound library unavailable. Retry with /sounds refresh")

    async def _refresh_sounds(self):
        async with self._library_lock:
            self._files = await asyncio.to_thread(scan_sounds, SOUNDS_DIR)

    async def require_sound_manager(self, context: Context) -> bool:
        """Allow bot owners or moderators to mutate the sound library."""
        permissions = getattr(context.author, "guild_permissions", None)
        can_manage = bool(getattr(permissions, "manage_messages", False))
        configured_owners = self.bot.config.get("owners", [])
        is_owner = context.author.id in configured_owners or await self.bot.is_owner(
            context.author
        )
        if can_manage or is_owner:
            return True
        await context.send(
            "You do not have permission to manage sounds.",
            ephemeral=True,
            delete_after=5,
        )
        return False

    async def play_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> List[app_commands.Choice[str]]:
        """autocomplete for play command, returns a list of choices that have the current input in them

        Args:
            interaction (discord.Interaction): discord interaction
            current (str): current input

        Returns:
            List[app_commands.Choice[str]]: list of choices that have the current input in them
        """
        sounds = sorted(self._files)
        current = current.strip().lower()
        matching_sounds = [
            sound for sound in sounds if not current or current in sound.lower()
        ]

        return [
            app_commands.Choice(name=sound, value=sound)
            for sound in matching_sounds[:25]
        ]

    @commands.hybrid_command(
        name="play",
        description="This command plays a song.",
        aliases=["p", "s"],
        with_application_command=True,
    )
    @checks.not_blacklisted()
    @app_commands.autocomplete(sound=play_autocomplete)
    async def play(self, context: Context, *, sound: str):
        """
        This command plays a song.

        :param context: The application command context.
        :param query: The query to search for.
        """
        try:
            sound = validate_sound_name(sound)
        except ValueError:
            await context.send("That sound name is invalid.", ephemeral=True)
            return

        if not getattr(context.author, "voice", None):
            await context.send(
                "You are not connected to a voice channel.", ephemeral=True
            )
            return
        filename = self._files.get(sound)
        if not filename:
            await context.send(
                "This sound does not exist.", ephemeral=True, delete_after=10
            )
            return
        if context.interaction:
            await context.defer(ephemeral=True)
        if not await play_sound(context, filename):
            return
        await context.send(f"Playing {sound}.", ephemeral=True, delete_after=10)
        await db_manager.add_play(context.author.id, sound)
        if not context.interaction:
            await context.message.delete()

    @commands.hybrid_group(
        name="sounds",
        description="This command lists sounds.",
    )
    async def sounds(self, context: Context, *, sound: str):
        """TBD"""
        await context.send(
            "This command is not implemented yet.", ephemeral=True, delete_after=5
        )
        pass

    @sounds.command(name="refresh", description="Reload sounds after manual file changes.")
    async def sounds_refresh(self, context: Context):
        if not await self.require_sound_manager(context):
            return
        await context.defer(ephemeral=True)
        try:
            await self._refresh_sounds()
        except OSError:
            logger.exception("Failed to refresh sound library")
            await context.send("Refresh failed. Kept the previous sound list.", ephemeral=True)
            return
        await context.send(f"Loaded {len(self._files)} sounds.", ephemeral=True)

    @sounds.command(
        base="sounds",
        name="list",
        description="This command lists all the sounds.",
    )   
    async def sounds_list(self, context: Context):
        """
        This command lists all the sounds.

        :param context: The application command context.
        """
        # Do your stuff here

        # Don't forget to remove "pass", I added this just because there's no
        # content in the method.

        sounds = sorted(self._files)

        max_length = 2000

        # Send a message before the max length is reached
        buffer_message = "Available sounds:\n"
        for sound in sounds:
            if len(buffer_message) + len(sound) + 2 > max_length:
                embed = discord.Embed(
                    description=buffer_message,
                    color=0xE02B2B,
                )
                # Send it as an emphemeral message
                await context.send(embed=embed, ephemeral=True)
                buffer_message = ""
            buffer_message += f"{sound}, "

        # Send the rest of the message
        embed = discord.Embed(
            description=buffer_message,
            color=0xE02B2B,
        )
        # Send it in a DM
        await context.send(embed=embed, ephemeral=True)

        # If it was not a slash command, delete the message
        if not context.interaction:
            await context.message.delete()
        else:
            await context.send(
                "I have sent you a DM with all the sounds.",
                ephemeral=True,
                delete_after=5,
            )
            
    @sounds.command(
        base="sounds",
        name="count",
        description="This command counts the number of times a sound has been played by a user.",
    )
    @app_commands.autocomplete(sound=play_autocomplete)
    async def count(self, context: Context, *, sound: str, user: discord.User = None):
        """This command counts the number of times a sound has been played.

        Args:
            context (Context): discord.py context object
            sound (str): sound to count
            user (discord.User, optional): user to count. Defaults to None.
        """
        # dbmanager.get_plays(sound, user.id)
        if user is None:
            plays = await db_manager.get_plays(0,sound)
            await context.send(
                f"`{sound}` has been played {plays} times.",
            )
        else:
            plays = await db_manager.get_plays(user.id,sound)
            await context.send(
                f"`{sound}` has been played {plays} times by {user.display_name}.",

            )
            
    @sounds.command(
        base="sounds",
        name="leaderboard",
        description="This command counts the number of times a sound has been played by a user.",
    )
    async def sounds_leaderboard(self, context: Context, *, user: discord.User = None):
        if user is None:
            top_plays = await db_manager.get_leaderboard(0)
        else:
            top_plays = await db_manager.get_leaderboard(user.id)

        if len(top_plays) == 0:
            subject = f"User {user.display_name}" if user else "Nobody"
            await context.send(f"{subject} has not played any sounds yet.")
            return

        embed = discord.Embed(
            title=f"Sound leaderboard{f' for {user.display_name}' if user else ''}",
            color=0xE02B2B,
        )
        # enumerate
        for i, (sound,play) in enumerate(top_plays):
            embed.add_field(
                name=f"{i+1}. {sound}",
                value=f"{play} plays",
                inline=True,
            )
        await context.send(embed=embed)
        
        

            
            

    @commands.hybrid_command(
        name="stop",
        description="This command stops the bot from playing music.",
    )
    async def stop(self, context: Context):
        """stops the bot from playing music in the current server.

        Args:
            context (Context): discord.py context object
        """
        # Check if the user is in a voice channel with the bot
        if not getattr(context.author, "voice", None):
            await context.send(
                "You are not connected to a voice channel.", ephemeral=True
            )
            return
        if not context.voice_client:
            await context.send("I am not connected to a voice channel.", ephemeral=True)
            return
        if context.author.voice.channel != context.voice_client.channel:
            await context.send(
                "You are not connected to my voice channel.", ephemeral=True
            )
            return
        await stop_playing(context.guild)
        await context.send("Stopped playing.", ephemeral=True, delete_after=5)
        if not context.interaction:
            await context.message.delete()

    @commands.hybrid_command(
        name="random",
        description="This command plays a random sound.",
    )
    async def random(self, context: Context):
        """Plays a random sound.

        Args:
            context (Context): discord.py context object
        """
        if not getattr(context.author, "voice", None):
            await context.send(
                "You are not connected to a voice channel.", ephemeral=True
            )
            return
        if context.voice_client and context.author.voice.channel != context.voice_client.channel:
            await context.send(
                "You are not connected to my voice channel.", ephemeral=True
            )
            return

        sounds = self._files
        if not sounds:
            await context.send("No sounds are available.", ephemeral=True)
            return
        if context.interaction:
            await context.defer(ephemeral=True)
        sound = random.choice(list(sounds.keys()))
        if not await play_sound(context, sounds[sound], allow_move=False):
            return
        await context.send(f"Playing {sound}.", ephemeral=True, delete_after=3)

    @commands.hybrid_command(
        name="delete",
        description="This command deletes a sound.",
    )
    async def delete(self, context: Context, *, sound: str):
        """This command deletes files from the sounds folder.

        Args:
            context (Context): discord.py context object
            sound (str): sound to delete
        """

        if not await self.require_sound_manager(context):
            return

        try:
            sound = validate_sound_name(sound)
        except ValueError:
            await context.send("That sound name is invalid.", ephemeral=True)
            return

        await context.defer(ephemeral=True)
        async with self._library_lock:
            filename = self._files.get(sound)
            if filename:
                source = SOUNDS_DIR / filename
                async with sound_edit_lock(source):
                    await asyncio.to_thread(source.unlink, missing_ok=True)
                    del self._files[sound]
        if not filename:
            await context.send("This sound does not exist.", ephemeral=True, delete_after=10)
            return
        await context.send(f"Deleted {sound}.", ephemeral=True, delete_after=3)

    @commands.hybrid_command(
        name="restore",
        description="This command restores a sound.",
    )
    async def restore(self, context: Context, *, sound: str):
        """This command restores a deleted or modified sound.

        Args:
            context (Context): discord.py context object
            sound (str): sound to restore
        """

        if not await self.require_sound_manager(context):
            return

        try:
            sound = validate_sound_name(sound)
        except ValueError:
            await context.send("That sound name is invalid.", ephemeral=True)
            return

        await context.defer(ephemeral=True)
        sounds = await asyncio.to_thread(scan_sounds, SOUNDS_ORIGINAL_DIR)

        if sound not in sounds.keys():
            await context.send(
                "This sound does not exist.", ephemeral=True, delete_after=10
            )
            return

        filename = sounds[sound]
        async with self._library_lock:
            target = SOUNDS_DIR / filename
            async with sound_edit_lock(target):
                with tempfile.TemporaryDirectory(dir=SOUNDS_DIR) as staging:
                    pending = Path(staging) / filename
                    await copy_sound(SOUNDS_ORIGINAL_DIR / filename, pending)
                    pending.replace(target)
                    self._files[sound] = filename
        await context.send(f"Restored {sound}.", ephemeral=True, delete_after=3)

    # Commands that are associated with adding sounds
    @commands.hybrid_group(
        name="add",
        description="This command adds a sound.",
    )
    async def add(self, context: Context, *, sound: str):
        """TBD"""
        await context.send(
            "This command is not implemented yet.", ephemeral=True, delete_after=5
        )
        pass

    @add.command(
        base="add",
        name="youtube",
        description="This command adds a sound from youtube.",
    )
    async def add_youtube(
        self,
        context: Context,
        link: str,
        name: str,
        *,
        start: int = 0,
        duration: int = 30,
    ):
        """Adds a sound from youtube.

        Args:
            context (Context): discord context
            link (str): link to the youtube video
            name (str): name that the sound will have
            start (int, optional): start time for the video. Defaults to 0.
            duration (int, optional): duration of the sound. Defaults to 30.
        """

        if not await self.require_sound_manager(context):
            return
        try:
            name = validate_sound_name(name)
            link = validate_youtube_url(link)
            validate_time_range(start, duration)
        except ValueError as exc:
            await context.send(str(exc), ephemeral=True, delete_after=5)
            return

        # Check if the sound already exists
        if name in self._files:
            await context.send(
                "This sound already exists.", ephemeral=True, delete_after=5
            )
            return

        try:
            SOUNDS_TEMP_DIR.mkdir(parents=True, exist_ok=True)
            SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
            SOUNDS_ORIGINAL_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                dir=SOUNDS_TEMP_DIR, prefix="youtube-"
            ) as temp_dir:
                temp_path = Path(temp_dir)
                configs = {
                    "format": "bestaudio/best",
                    "outtmpl": str(temp_path / "source.%(ext)s"),
                    "noplaylist": True,
                    "max_downloads": 1,
                    "max_filesize": 50 * 1024 * 1024,
                    "playlistend": 1,
                    "retries": 2,
                    "socket_timeout": 30,
                }

                await context.send(
                    "Downloading the video", ephemeral=True, delete_after=3
                )

                def download() -> None:
                    with YoutubeDL(configs) as ydl:
                        try:
                            ydl.download([link])
                        except MaxDownloadsReached:
                            # yt-dlp signals the limit after finishing the first file.
                            # The output check below still requires a completed download.
                            pass

                await asyncio.to_thread(download)
                candidates = [
                    path
                    for path in temp_path.iterdir()
                    if path.is_file() and path.stem == "source" and path.suffix != ".part"
                ]
                if len(candidates) != 1:
                    raise ValueError("The download did not produce one audio file")
                source = candidates[0]
                destination = temp_path / "converted.mp3"

                await context.send(
                    "Converting the video", ephemeral=True, delete_after=3
                )
                await run_ffmpeg(
                    conversion_ffmpeg_args(source, destination, start, duration)
                )
                if not destination.is_file():
                    raise RuntimeError("FFmpeg did not produce an output file")
                filename = f"{name}.mp3"
                async with self._library_lock:
                    if name in self._files or await asyncio.to_thread(
                        (SOUNDS_DIR / filename).exists
                    ):
                        raise FileExistsError("This sound already exists.")
                    originals = await asyncio.to_thread(scan_sounds, SOUNDS_ORIGINAL_DIR)
                    if name in originals:
                        raise FileExistsError(
                            "A backup exists for this name. Use /restore or choose another name."
                        )
                    await copy_sound(destination, SOUNDS_ORIGINAL_DIR / filename)
                    await copy_sound(destination, SOUNDS_DIR / filename)
                    self._files[name] = filename
        except Exception as e:
            await context.send(
                f"Something went wrong while downloading the video: {e}",
                ephemeral=True,
                delete_after=5,
            )
            return

        await context.send(
            f"Added {name}, use /play {name}", ephemeral=True, delete_after=30
        )



    @commands.hybrid_group(
        name="modify",
        description="This command modifies a sound.",
    )
    async def modify(self, context: Context, *, sound: str):
        """TBD"""
        await context.send(
            "This command is not implemented yet.", ephemeral=True, delete_after=5
        )
        pass
    
    @modify.command(
        base="modify",
        name="volume",
        description="This command modifies the volume of a sound.",
    )
    @app_commands.autocomplete(sound=play_autocomplete)
    async def modify_volume(self, context: Context, *, sound: str):
        """TBD"""
        if not await self.require_sound_manager(context):
            return
        try:
            sound = validate_sound_name(sound)
        except ValueError:
            await context.send("That sound name is invalid.", ephemeral=True)
            return

        filename = self._files.get(sound)
        if not filename:
            await context.send("This sound does not exist.", ephemeral=True, delete_after=10)
            return
        original = SOUNDS_ORIGINAL_DIR / filename
        if not await asyncio.to_thread(original.exists):
            await copy_sound(SOUNDS_DIR / filename, original)
        view = SoundModifyView(filename, context.author.id)
        await context.send(f"Modifying `{sound}`", view=view)



class SoundModifyView(discord.ui.View):
    def __init__(self, filename: str, authorized_user_id: int):
        super().__init__()
        self.sound = validate_sound_name(Path(filename).stem)
        self.authorized_user_id = authorized_user_id
        self.sound_ext = filename
        self.title = f"Modifying {self.sound}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.authorized_user_id:
            return True
        await interaction.response.send_message(
            "Only the user who opened this sound editor can use it.",
            ephemeral=True,
        )
        return False

    async def _apply_volume(self, factor: float) -> None:
        source = SOUNDS_DIR / self.sound_ext
        async with sound_edit_lock(source):
            if not await asyncio.to_thread(source.is_file):
                raise FileNotFoundError("This sound no longer exists.")
            SOUNDS_TEMP_DIR.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                suffix=source.suffix, dir=SOUNDS_TEMP_DIR, delete=False
            )
            destination = Path(handle.name)
            handle.close()
            try:
                await run_ffmpeg(
                    [
                        "-y",
                        "-i",
                        str(source),
                        "-af",
                        f"volume={factor}",
                        str(destination),
                    ]
                )
                destination.replace(source)
            finally:
                destination.unlink(missing_ok=True)

    async def _reset_sound(self) -> None:
        source = SOUNDS_DIR / self.sound_ext
        async with sound_edit_lock(source):
            if not await asyncio.to_thread(source.is_file):
                raise FileNotFoundError("This sound no longer exists.")
            SOUNDS_TEMP_DIR.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                suffix=source.suffix, dir=SOUNDS_TEMP_DIR, delete=False
            )
            destination = Path(handle.name)
            handle.close()
            try:
                await copy_sound(SOUNDS_ORIGINAL_DIR / self.sound_ext, destination)
                destination.replace(source)
            finally:
                destination.unlink(missing_ok=True)

    # Callback for the "Vol Down" button
    @discord.ui.button(label="Vol Down", style=discord.ButtonStyle.gray)
    async def vol_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self._apply_volume(0.8)
        except Exception as exc:
            await interaction.followup.send(
                f"Could not decrease `{self.sound}`: {exc}", ephemeral=True
            )
            return
        message = await interaction.followup.send(
            f"`{self.sound}` decreased 20%", ephemeral=True, wait=True
        )
        await message.delete(delay=5)

    @discord.ui.button(label="Vol Up", style=discord.ButtonStyle.gray)
    async def vol_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self._apply_volume(1.2)
        except Exception as exc:
            await interaction.followup.send(
                f"Could not increase `{self.sound}`: {exc}", ephemeral=True
            )
            return
        message = await interaction.followup.send(
            f"`{self.sound}` increased 20%", ephemeral=True, wait=True
        )
        await message.delete(delay=5)
        
    # @discord.ui.button(label="Play", style=discord.ButtonStyle.blurple)
    # async def play(self, interaction: discord.Interaction, button: discord.ui.Button):
    #     # Send a response with the button label
    #     # Check if the user is in a voice channel with the bot
    #     if not interaction.user.voice:
    #         await interaction.response.send_message(
    #             "You are not connected to a voice channel.", ephemeral=True
    #         )
    #         return
    #     # Is the bot in a voice channel?
    #     if interaction.guild.voice_client:
    #         # Is the user in a different channel?
    #         if interaction.user.voice.channel != interaction.guild.voice_client.channel:
    #             # Is the bot playing?
    #             if interaction.guild.voice_client.is_playing():
    #                 await interaction.response.send_message(
    #                     "I am already playing music in another channel.", ephemeral=True
    #                 )
    #                 return
    #             else:
    #                 await interaction.guild.voice_client.move_to(interaction.user.voice.channel)
    #     else:
    #         await interaction.user.voice.channel.connect()
            
    #     sounds = get_sound_with_extension()
    #     # Start the play in the background so that the bot can respond

        
    @discord.ui.button(label="Reset", style=discord.ButtonStyle.red)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            await self._reset_sound()
        except Exception as exc:
            await interaction.followup.send(
                f"Could not reset `{self.sound}`: {exc}", ephemeral=True
            )
            return
        await interaction.edit_original_response(
            view=None, content=f"`{self.sound}` has been reset."
        )

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.green)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            view=None, content=f"`{self.sound}` has been modified."
        )

# And then we finally add the cog to the bot so that it can load, unload,
# reload and use it's content.
async def setup(bot):
    await bot.add_cog(Voice(bot))
