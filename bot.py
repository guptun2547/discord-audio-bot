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
from source import SourceError, lookup, start_offset

log = logging.getLogger("bot")

EMPTY_ROOM_SECONDS = 60
QUEUE_LINES = 10


def clock(seconds: int | None) -> str:
    if seconds is None:
        return "สด"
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
        log.info("พร้อมใช้งานในชื่อ %s (%d เซิร์ฟเวอร์)", self.user, len(self.guilds))

    async def on_guild_join(self, guild: discord.Guild):
        await self.sync_guild(guild)

    async def sync_guild(self, guild: discord.Guild):
        self.tree.copy_global_to(guild=guild)
        try:
            await self.tree.sync(guild=guild)
        except discord.HTTPException as error:
            log.error("ลงทะเบียนคำสั่งใน %s ไม่ได้: %s", guild.name, error)

    async def on_command_error(self, interaction, error):
        if isinstance(error, UserError):
            text = str(error)
        else:
            log.error("command failed", exc_info=error)
            text = "เกิดข้อผิดพลาด ดูรายละเอียดในหน้าต่างที่รันบอท"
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
            raise UserError("เข้าห้องเสียงก่อนนะ แล้วค่อยสั่ง /play")
        guild = interaction.guild
        async with self.join_locks.setdefault(guild.id, asyncio.Lock()):
            player = self.players.get(guild.id)
            if player:
                if player.voice.channel != state.channel:
                    raise UserError(f"บอทกำลังใช้งานอยู่ในห้อง {player.voice.channel.name}")
                return player
            try:
                voice = await state.channel.connect(self_deaf=True, timeout=20)
            except (asyncio.TimeoutError, discord.ClientException) as error:
                raise UserError(f"เข้าห้องเสียงไม่ได้: {error or 'หมดเวลา'}") from error
            player = Player(
                voice, interaction.channel, lambda: self.players.pop(guild.id, None)
            )
            self.players[guild.id] = player
            return player

    def player_for(self, interaction: discord.Interaction) -> Player:
        player = self.players.get(interaction.guild_id)
        if not player:
            raise UserError("ตอนนี้ไม่ได้เล่นอะไรอยู่")
        state = interaction.user.voice
        if not state or state.channel != player.voice.channel:
            raise UserError("ต้องอยู่ห้องเสียงเดียวกับบอทก่อน")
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


@command("play", "เล่นเสียงจากลิงก์ YouTube เพลย์ลิสต์ หรือคำค้นหา")
@app_commands.describe(query="ลิงก์ YouTube หรือชื่อคลิป")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()
    if not interaction.user.voice:
        raise UserError("เข้าห้องเสียงก่อนนะ แล้วค่อยสั่ง /play")
    try:
        tracks = await lookup(query)
    except SourceError as error:
        raise UserError(f"หาไม่ได้: {error}") from error
    for track in tracks:
        track.requester = interaction.user.display_name
    player = await bot.join(interaction)
    player.add(tracks, start_offset(query) if len(tracks) == 1 else 0)
    if len(tracks) == 1:
        await reply(
            interaction,
            f"➕ เพิ่ม **{tracks[0].title}** ({clock(tracks[0].duration)})",
        )
    else:
        await reply(interaction, f"➕ เพิ่ม {len(tracks)} คลิปเข้าคิว")


@command("pause", "หยุดชั่วคราว")
async def pause(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    if not player.voice.is_playing():
        raise UserError("ไม่ได้กำลังเล่นอยู่")
    player.voice.pause()
    await reply(interaction, f"⏸️ หยุดไว้ที่ {clock(player.position)}")


@command("resume", "เล่นต่อ")
async def resume(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    if not player.voice.is_paused():
        raise UserError("ไม่ได้หยุดชั่วคราวอยู่")
    player.voice.resume()
    await reply(interaction, "▶️ เล่นต่อ")


@command("skip", "ข้ามคลิปนี้")
async def skip(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    if not player.current:
        raise UserError("ไม่มีอะไรให้ข้าม")
    title = player.current.title
    player.skip()
    await reply(interaction, f"⏭️ ข้าม **{title}**")


@command("seek", "ข้ามไปยังเวลาที่ต้องการ เช่น 1:02:03")
@app_commands.describe(time="เวลา เช่น 90, 12:30 หรือ 1:02:03")
async def seek(interaction: discord.Interaction, time: str):
    player = bot.player_for(interaction)
    seconds = parse_time(time)
    if seconds is None:
        raise UserError("รูปแบบเวลาไม่ถูก ลองแบบ 90, 12:30 หรือ 1:02:03")
    if not player.current:
        raise UserError("ตอนนี้ไม่ได้เล่นอะไรอยู่")
    if player.current.duration is None:
        raise UserError("คลิปนี้เลื่อนเวลาไม่ได้")
    if seconds >= player.current.duration:
        raise UserError(f"คลิปนี้ยาวแค่ {clock(player.current.duration)}")
    player.seek(seconds)
    await reply(interaction, f"⏩ ไปที่ {clock(seconds)}")


@command("queue", "ดูคิว")
async def queue(interaction: discord.Interaction):
    player = bot.players.get(interaction.guild_id)
    if not player or not player.current:
        raise UserError("คิวว่าง")
    track = player.current
    lines = ["✨ เปิด autoplay อยู่"] if player.autoplay else []
    lines.append(
        f"▶️ **{track.title[:100]}** "
        f"({clock(player.position)} / {clock(track.duration)}) · {track.requester}"
    )
    for number, item in enumerate(list(player.queue)[:QUEUE_LINES], 1):
        lines.append(f"{number}. {item.title[:100]} ({clock(item.duration)})")
    if len(player.queue) > QUEUE_LINES:
        lines.append(f"และอีก {len(player.queue) - QUEUE_LINES} คลิป")
    await reply(interaction, "\n".join(lines))


@command("loop", "ตั้งค่าเล่นวนซ้ำ")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="ปิด", value="off"),
        app_commands.Choice(name="คลิปนี้", value="one"),
        app_commands.Choice(name="ทั้งคิว", value="all"),
    ]
)
async def loop(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    player = bot.player_for(interaction)
    note = " (ปิด autoplay แล้ว)" if player.autoplay and mode.value != "off" else ""
    player.set_loop(mode.value)
    await reply(interaction, f"🔁 วนซ้ำ: {mode.name}{note}")


@command("autoplay", "เปิด/ปิด ให้บอทหาคลิปแนะนำมาเล่นต่อเมื่อคิวหมด")
async def autoplay(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    note = " (ปิดวนซ้ำแล้ว)" if player.loop_mode != "off" else ""
    player.set_autoplay(not player.autoplay)
    if player.autoplay:
        await reply(interaction, f"✨ เปิด autoplay: คิวหมดแล้วจะเล่นคลิปแนะนำต่อให้{note}")
    else:
        await reply(interaction, "ปิด autoplay แล้ว")


@command("shuffle", "สลับลำดับคิว")
async def shuffle(interaction: discord.Interaction):
    bot.player_for(interaction).shuffle()
    await reply(interaction, "🔀 สลับคิวแล้ว")


@command("stop", "หยุด ล้างคิว และออกจากห้อง")
async def stop(interaction: discord.Interaction):
    player = bot.player_for(interaction)
    await reply(interaction, "⏹️ หยุดแล้ว")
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
        sys.exit("ยังไม่มี DISCORD_TOKEN ในไฟล์ .env (ดูวิธีใน README.md)")
    if not shutil.which("ffmpeg"):
        sys.exit("ไม่พบ ffmpeg ติดตั้งด้วย: brew install ffmpeg")
    if not load_opus():
        sys.exit("ไม่พบ libopus ติดตั้งด้วย: brew install opus")
    try:
        bot.run(token, root_logger=True)
    except discord.LoginFailure:
        sys.exit("DISCORD_TOKEN ไม่ถูกต้อง ลองกด Reset Token แล้วใส่ใหม่")


if __name__ == "__main__":
    main()
