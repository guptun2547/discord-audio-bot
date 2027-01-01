"""Discord bot that plays the audio of YouTube videos of any kind or length."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes.util
import logging
import os
import re
import shutil
import sys
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv

from player import Player
from source import MAX_PLAYLIST_ITEMS, SourceError, lookup, start_offset

log = logging.getLogger("bot")

EMPTY_ROOM_SECONDS = 60
QUEUE_LINES = 10


def clock(seconds: int | None) -> str:
    if seconds is None:
        return "live"
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def parse_time(text: str) -> int | None:
    """Accept 90, 1:30 or 1:02:03."""
    if not re.fullmatch(r"\d+(:[0-5]?\d){0,2}", text.strip()):
        return None
    total = 0
    for part in text.strip().split(":"):
        total = total * 60 + int(part)
    return total


class UserError(app_commands.AppCommandError):
    """A problem worth showing to the person who ran the command."""


class Bot(discord.Client):
    def __init__(self):
        # Default intents are enough: slash commands need no message content.
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.tree.error(self.on_command_error)
        self.players: dict[int, Player] = {}
        self.join_locks: dict[int, asyncio.Lock] = {}

    async def on_ready(self):
        # Guild commands show up at once; global ones can take a while.
        for guild in self.guilds:
            await self.sync_guild(guild)
        log.info("Ready as %s (%d servers)", self.user, len(self.guilds))

    async def close(self):
        # Otherwise players keep trying to revive streams while shutting down.
        for player in list(self.players.values()):
            await player.close()
        await super().close()

    async def on_guild_join(self, guild: discord.Guild):
        await self.sync_guild(guild)

    async def sync_guild(self, guild: discord.Guild):
        self.tree.copy_global_to(guild=guild)
        try:
            await self.tree.sync(guild=guild)
        except discord.HTTPException as error:
            log.error("Could not register commands in %s: %s", guild.name, error)

    async def on_command_error(self, interaction, error):
        if isinstance(error, UserError):
            text = str(error)
        else:
            log.error("command failed", exc_info=error)
            text = "Something went wrong. Check the bot's console for details."
        with contextlib.suppress(discord.HTTPException):
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)

    async def on_voice_state_update(self, member, before, after):
        player = self.players.get(member.guild.id)
        if not player:
            return
        if member.id == self.user.id:
            if after.channel is None and not player.voice.is_connected():
                await player.close()
            return
        if self.is_alone(player):
            await asyncio.sleep(EMPTY_ROOM_SECONDS)
            if self.players.get(member.guild.id) is player and self.is_alone(player):
                await player.close()

    @staticmethod
    def is_alone(player: Player) -> bool:
        return not any(not member.bot for member in player.voice.channel.members)

    async def join(self, interaction: discord.Interaction) -> Player:
        state = interaction.user.voice
        if not state or not state.channel:
            raise UserError("Join a voice channel first, then use /play.")
        guild = interaction.guild
        async with self.join_locks.setdefault(guild.id, asyncio.Lock()):
            player = self.players.get(guild.id)
            if player:
                if player.voice.channel != state.channel:
                    raise UserError(f"The bot is already in use in {player.voice.channel.name}.")
                return player
            try:
                voice = await state.channel.connect(self_deaf=True, timeout=20)
            except (asyncio.TimeoutError, discord.ClientException) as error:
                raise UserError(f"Could not join the voice channel: {error or 'timed out'}") from error
            player = Player(
                voice, interaction.channel, lambda: self.players.pop(guild.id, None)
            )
            self.players[guild.id] = player
            return player

    def player_for(self, interaction: discord.Interaction) -> Player:
        player = self.players.get(interaction.guild_id)
        if not player:
            raise UserError("Nothing is playing right now.")
        state = interaction.user.voice
        if not state or state.channel != player.voice.channel:
            raise UserError("Join the same voice channel as the bot first.")
        return player


bot = Bot()


def command(name: str, description: str):
    def wrap(function):
        return bot.tree.command(name=name, description=description)(
            app_commands.guild_only()(function)
        )

    return wrap


async def reply(interaction: discord.Interaction, text: str, **extra):
    extra.setdefault("allowed_mentions", discord.AllowedMentions.none())
    if interaction.response.is_done():
        await interaction.followup.send(text[:2000], **extra)
    else:
        await interaction.response.send_message(text[:2000], **extra)


@command("play", "Play audio from a YouTube link, playlist or search")
@app_commands.describe(query="YouTube link or search text")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()
    if not interaction.user.voice:
        raise UserError("Join a voice channel first, then use /play.")
    try:
        tracks = await lookup(query)
    except SourceError as error:
        raise UserError(f"Could not find that: {error}") from error
    for track in tracks:
        track.requester = interaction.user.display_name
    player = await bot.join(interaction)
    player.add(tracks, start_offset(query))
    if len(tracks) == 1:
        await reply(
            interaction,
            f"➕ Added **{tracks[0].title}** ({clock(tracks[0].duration)})",
        )
    else:
        limit = " (the limit per playlist)" if len(tracks) == MAX_PLAYLIST_ITEMS else ""
        await reply(
            interaction,
            f"➕ Added {len(tracks)} videos{limit}, starting with **{tracks[0].title}**",
        )


@command("pause", "Pause playback")
async def pause(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    if not player.voice.is_playing():
        raise UserError("Nothing is playing right now.")
    player.voice.pause()
    await reply(interaction, f"⏸️ Paused at {clock(player.position)}")


@command("resume", "Resume playback")
async def resume(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    if not player.voice.is_paused():
        raise UserError("Playback is not paused.")
    player.voice.resume()
    await reply(interaction, "▶️ Resumed")


@command("skip", "Skip the current video")
async def skip(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    if not player.current:
        raise UserError("There is nothing to skip.")
    title = player.current.title
    player.skip()
    await reply(interaction, f"⏭️ Skipped **{title}**")


@command("seek", "Jump to a time, such as 1:02:03")
@app_commands.describe(time="Time, such as 90, 12:30 or 1:02:03")
async def seek(interaction: discord.Interaction, time: str):
    player = bot.player_for(interaction)
    seconds = parse_time(time)
    if seconds is None:
        raise UserError("Invalid time. Use a format like 90, 12:30 or 1:02:03.")
    if not player.current:
        raise UserError("Nothing is playing right now.")
    if player.current.duration is None:
        raise UserError("This video does not support seeking.")
    if seconds >= player.current.duration:
        raise UserError(f"This video is only {clock(player.current.duration)} long.")
    player.seek(seconds)
    await reply(interaction, f"⏩ Jumped to {clock(seconds)}")


@command("queue", "Show the queue")
async def queue(interaction: discord.Interaction):
    player = bot.players.get(interaction.guild_id)
    if not player or not player.current:
        raise UserError("The queue is empty.")
    track = player.current
    lines = ["✨ Autoplay is on"] if player.autoplay else []
    lines.append(
        f"▶️ **{track.title[:100]}** "
        f"({clock(player.position)} / {clock(track.duration)}) · {track.requester}"
    )
    for number, item in enumerate(list(player.queue)[:QUEUE_LINES], 1):
        lines.append(f"{number}. {item.title[:100]} ({clock(item.duration)})")
    if len(player.queue) > QUEUE_LINES:
        lines.append(f"and {len(player.queue) - QUEUE_LINES} more")
    await reply(interaction, "\n".join(lines))


@command("loop", "Set the repeat mode")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Off", value="off"),
        app_commands.Choice(name="Current video", value="one"),
        app_commands.Choice(name="Whole queue", value="all"),
    ]
)
async def loop(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    player = bot.player_for(interaction)
    note = " (autoplay turned off)" if player.autoplay and mode.value != "off" else ""
    player.set_loop(mode.value)
    await reply(interaction, f"🔁 Repeat: {mode.name}{note}")


@command("autoplay", "Toggle playing suggested videos when the queue runs out")
async def autoplay(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    note = " (repeat turned off)" if player.loop_mode != "off" else ""
    player.set_autoplay(not player.autoplay)
    if player.autoplay:
        await reply(interaction, f"✨ Autoplay on: suggested videos will play when the queue runs out{note}")
    else:
        await reply(interaction, "Autoplay off")


@command("shuffle", "Shuffle the queue")
async def shuffle(interaction: discord.Interaction):
    bot.player_for(interaction).shuffle()
    await reply(interaction, "🔀 Shuffled the queue")


@command("stop", "Stop, clear the queue and leave the channel")
async def stop(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    await reply(interaction, "⏹️ Stopped")
    await player.close()


def load_opus() -> bool:
    if discord.opus.is_loaded():
        return True
    candidates = [
        ctypes.util.find_library("opus"),
        "/opt/homebrew/lib/libopus.dylib",
        "/usr/local/lib/libopus.dylib",
    ]
    for path in filter(None, candidates):
        with contextlib.suppress(OSError):
            discord.opus.load_opus(path)
            return True
    return False


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        sys.exit("DISCORD_TOKEN is missing from .env. See README.md for setup steps.")
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg was not found. Install it with: brew install ffmpeg")
    if not load_opus():
        sys.exit("libopus was not found. Install it with: brew install opus")
    try:
        bot.run(token, root_logger=True)
    except discord.LoginFailure:
        sys.exit("DISCORD_TOKEN is invalid. Reset the token and update .env.")


if __name__ == "__main__":
    main()
