"""Per-server queue and playback loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections import deque

import discord

from source import SourceError, Stream, Track, resolve, suggest, video_id

log = logging.getLogger("bot.player")

IDLE_SECONDS = 300
MAX_FAILURES_IN_A_ROW = 5
MAX_RETRIES = 2
LINK_LIFETIME = 3600  # links last about six hours; refresh well before that
EARLY_END_SECONDS = 10
ENCRYPTION_WAIT = 10
PREPARE_SECONDS = 45  # enough to find, resolve and sit out a pre-roll ad
PREPARE_POLL = 1
HISTORY = 200
AUTOPLAY = "Autoplay"
RECONNECT = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"


class CountingSource(discord.AudioSource):
    """Counts 20 ms frames so the position stays right across pauses."""

    def __init__(self, original: discord.AudioSource):
        self.original = original
        self.frames = 0

    def is_opus(self) -> bool:
        return self.original.is_opus()

    def read(self) -> bytes:
        data = self.original.read()
        # ffmpeg starts an Opus stream with two description packets, not sound.
        while self.is_opus() and data.startswith((b"OpusHead", b"OpusTags")):
            data = self.original.read()
        if data:
            self.frames += 1
        return data

    def cleanup(self) -> None:
        self.original.cleanup()


def open_audio(stream: Stream, offset: int) -> CountingSource:
    """Send YouTube's Opus audio untouched when possible; otherwise re-encode it."""
    before = RECONNECT + (f" -ss {offset}" if offset else "")
    if stream.passthrough:
        original = discord.FFmpegOpusAudio(
            stream.url, codec="copy", before_options=before, options="-vn"
        )
    else:
        original = discord.FFmpegPCMAudio(stream.url, before_options=before, options="-vn")
    return CountingSource(original)


class Player:
    def __init__(self, voice: discord.VoiceClient, channel, on_close):
        self.voice = voice
        self.channel = channel
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.loop_mode = "off"  # off, one, all
        self.autoplay = False
        self._seed: Track | None = None  # what suggestions are based on
        self._heard: deque[str] = deque(maxlen=HISTORY)
        self._on_close = on_close
        self._audio: CountingSource | None = None
        self._offset = 0
        self._pending_offset = 0
        self._seeking = False
        self._skipping = False
        self._closed = False
        self._wake = asyncio.Event()
        self._finished = asyncio.Event()
        self._interrupted = asyncio.Event()
        # Each pair records what was prepared and for whom, so a result that no
        # longer fits (queue shuffled, track skipped) is simply not used.
        self._prepared: tuple[Track, Stream | None] | None = None
        self._suggested: tuple[Track, Track | None] | None = None
        self._prepare_lock = asyncio.Lock()
        self._task = asyncio.create_task(self._run())
        self._prepare_task = asyncio.create_task(self._prepare_ahead())

    @property
    def position(self) -> int:
        frames = self._audio.frames if self._audio else 0
        return self._offset + frames // 50

    def add(self, tracks: list[Track], offset: int = 0) -> None:
        if offset and not self.current and not self.queue:
            self._pending_offset = offset
        self.queue.extend(tracks)
        self._wake.set()

    def set_loop(self, mode: str) -> None:
        self.loop_mode = mode
        if mode != "off":
            self.autoplay = False

    def set_autoplay(self, enabled: bool) -> None:
        self.autoplay = enabled
        if enabled:
            self.loop_mode = "off"  # a looping queue never runs out
            self._wake.set()

    def shuffle(self) -> None:
        random.shuffle(self.queue)

    def skip(self) -> None:
        self._skipping = True
        self._interrupted.set()
        self.voice.stop()

    def seek(self, seconds: int) -> None:
        self._pending_offset = seconds
        self._seeking = True
        self._interrupted.set()
        self.voice.stop()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._on_close()
        self.queue.clear()
        self._prepare_task.cancel()
        if self._task is not asyncio.current_task():
            self._task.cancel()
        self.voice.stop()
        with contextlib.suppress(Exception):
            await self.voice.disconnect(force=True)

    async def _say(self, text: str) -> None:
        with contextlib.suppress(discord.HTTPException):
            await self.channel.send(
                text, allowed_mentions=discord.AllowedMentions.none()
            )

    async def _next(self) -> Track | None:
        """Wait for a track; None means nobody queued anything in time."""
        while not self.queue:
            if self.autoplay and self._seed:
                track = await self._suggestion(self._seed)
                # Anything a person did during the search comes first.
                if self.queue or not self.autoplay:
                    continue
                if track:
                    return track
                self.autoplay = False
                await self._say("No more suggestions found, so autoplay is off. Use /play to add more.")
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), IDLE_SECONDS)
            except asyncio.TimeoutError:
                return None
        return self.queue.popleft()

    async def _prepare_ahead(self) -> None:
        while True:
            await asyncio.sleep(PREPARE_POLL)
            track = self.current
            if (
                not track
                or not track.duration
                or self.loop_mode == "one"
                or track.duration - self.position > PREPARE_SECONDS
            ):
                continue
            try:
                async with self._prepare_lock:
                    await self._prepare_next(track)
            except SourceError as error:
                # Playing it will try again and report the problem if it stays.
                log.warning("could not prepare the next track: %s", error)
            except Exception:
                log.exception("preparing the next track failed")

    async def _prepare_next(self, current: Track) -> None:
        if self.queue:
            upcoming = self.queue[0]
        elif self.loop_mode == "all":
            upcoming = current
        elif self.autoplay:
            if not self._suggested or self._suggested[0] is not current:
                self._suggested = (current, None)
                self._suggested = (current, await self._find_suggestion(current))
            upcoming = self._suggested[1]
        else:
            return
        if not upcoming or (self._prepared and self._prepared[0] is upcoming):
            return
        self._prepared = (upcoming, None)
        self._prepared = (upcoming, await resolve(upcoming))

    async def _take_prepared(self, track: Track) -> Stream | None:
        async with self._prepare_lock:  # let a preparation under way finish
            prepared, self._prepared = self._prepared, None
        return prepared[1] if prepared and prepared[0] is track else None

    async def _suggestion(self, seed: Track) -> Track | None:
        async with self._prepare_lock:
            suggested, self._suggested = self._suggested, None
        if suggested and suggested[0] is seed and suggested[1]:
            return suggested[1]
        return await self._find_suggestion(seed)

    async def _find_suggestion(self, seed: Track) -> Track | None:
        try:
            track = await suggest(seed, set(self._heard))
        except SourceError as error:
            log.warning("no suggestion: %s", error)
            return None
        if track:
            track.requester = AUTOPLAY
        return track

    def _encryption_ready(self) -> bool:
        connection = getattr(self.voice, "_connection", None)
        if connection is None or not connection.dave_protocol_version:
            return True
        return connection.can_encrypt

    async def _wait_for_encryption(self) -> None:
        # discord.py sends unencrypted audio, which nobody can hear, when the
        # call's end-to-end encryption is not set up yet.
        deadline = time.monotonic() + ENCRYPTION_WAIT
        while not self._encryption_ready():
            if time.monotonic() > deadline:
                log.warning("voice encryption is not ready; people may hear nothing")
                await self._say(
                    "⚠️ Voice encryption could not be set up, so you may hear nothing. "
                    "Try /stop, then /play again."
                )
                return
            await asyncio.sleep(0.1)

    async def _log_voice_state(self) -> None:
        await asyncio.sleep(5)
        connection = getattr(self.voice, "_connection", None)
        if connection is None:
            return
        listeners = [
            f"deafened={m.voice.self_deaf or m.voice.deaf}"
            for m in self.voice.channel.members
            if not m.bot and m.voice
        ]
        log.info(
            "voice check: dave=%s ready=%s mode=%s frames=%s playing=%s listeners=%s",
            connection.dave_protocol_version,
            connection.can_encrypt,
            self.voice.mode,
            self._audio.frames if self._audio else 0,
            self.voice.is_playing(),
            listeners,
        )

    async def _play(self, stream: Stream, offset: int) -> None:
        # Skip and seek must still work during the wait.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                self._interrupted.wait(), max(0, stream.ready_at - time.time())
            )
        if self._skipping or self._seeking:
            return
        await self._wait_for_encryption()
        self._audio = open_audio(stream, offset)
        self._offset = offset
        self._finished.clear()
        loop = asyncio.get_running_loop()

        def after(error: Exception | None) -> None:
            if error:
                log.error("playback error: %s", error)
            loop.call_soon_threadsafe(self._finished.set)

        self.voice.play(self._audio, after=after)
        check = asyncio.create_task(self._log_voice_state())
        try:
            await self._finished.wait()
        finally:
            check.cancel()

    async def _play_track(self, track: Track, offset: int) -> None:
        """Play one track until it ends or is skipped."""
        stream = await self._take_prepared(track)
        retries = 0
        icon = "✨ Autoplay" if track.requester == AUTOPLAY else "▶️ Now playing"
        await self._say(f"{icon}: **{track.title}**")
        while True:
            self._audio = None
            self._offset = offset
            if not stream or time.time() - stream.resolved_at > LINK_LIFETIME:
                stream = await resolve(track)
            await self._play(stream, offset)
            if self._skipping:
                return
            if self._seeking:
                self._seeking = False
                self._interrupted.clear()
                offset, self._pending_offset = self._pending_offset, 0
                continue

            frames = self._audio.frames if self._audio else 0
            ended_early = (
                track.duration is not None
                and self.position < track.duration - EARLY_END_SECONDS
            )
            if frames and not ended_early:
                if self.loop_mode != "one":
                    return
                offset = retries = 0
                continue

            # The connection dropped or the link expired part-way through a
            # long video: get a new link and carry on from the same place.
            if frames > 30 * 50:
                retries = 0
            if retries >= MAX_RETRIES:
                raise SourceError("The stream dropped and could not be resumed.")
            retries += 1
            offset = self.position
            stream = None
            log.warning("stream ended at %ds, retrying", offset)

    async def _run(self) -> None:
        failures = 0
        try:
            while True:
                track = await self._next()
                if track is None:
                    await self._say("The queue is empty, leaving the channel.")
                    break
                self._skipping = self._seeking = False
                self._interrupted.clear()
                offset, self._pending_offset = self._pending_offset, 0
                self.current = track
                self._heard.append(video_id(track.url))
                if not self._seed or track.requester != AUTOPLAY:
                    self._seed = track
                try:
                    await self._play_track(track, offset)
                    failures = 0
                    # A skipped suggestion should not steer the next ones.
                    if not self._skipping:
                        self._seed = track
                    if self.loop_mode == "all":
                        self.queue.append(track)
                except (SourceError, discord.ClientException) as error:
                    failures += 1
                    await self._say(f"⚠️ Could not play **{track.title}**: {error}")
                self.current = None
                self._audio = None
                if failures >= MAX_FAILURES_IN_A_ROW:
                    await self._say(
                        "Several videos in a row failed, so playback has stopped. "
                        "Try updating with `uv lock --upgrade-package yt-dlp`"
                    )
                    break
        except Exception:
            log.exception("player stopped unexpectedly")
            await self._say("⚠️ Something went wrong. Try /play again.")
        await self.close()
