"""Offline tests: no Discord or YouTube connection needed."""
import asyncio
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord

import bot
import player as player_module
import source
from player import Player
from source import SourceError, Stream, Track, classify, start_offset, video_id


class Parsing(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(classify("lofi mix"), ("ytsearch5:lofi mix", False))
        for link in (
            "https://youtube.com/playlist?list=PL1&si=x",
            "https://music.youtube.com/playlist?list=RDCLAK1",
        ):
            self.assertEqual(classify(link), (link, True))
        for link in (
            "https://www.youtube.com/watch?v=a&list=PL1&index=3",
            "https://www.youtube.com/watch?v=a&list=RDa",
            "https://youtu.be/a?list=PL1",
        ):
            self.assertEqual(classify(link), (link, False))
        self.assertEqual(classify("<https://youtu.be/a>")[0], "https://youtu.be/a")
        for bad in ("http://localhost/x", "https://youtube.com.evil.test/a"):
            with self.assertRaises(SourceError):
                classify(bad)

    def test_search_skips_channels(self):
        channel = {"title": "Show", "url": "https://www.youtube.com/channel/UC123"}
        clips = [
            {"title": name, "url": f"https://www.youtube.com/watch?v={name * 11}"}
            for name in "ab"
        ]
        with patch.object(source, "_extract", return_value={"entries": [channel, *clips]}):
            self.assertEqual([t.title for t in source._lookup("Show")], ["a"])
        with patch.object(source, "_extract", return_value={"entries": [channel]}):
            with self.assertRaises(SourceError):
                source._lookup("https://www.youtube.com/@show")

    def test_video_id(self):
        for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1",
                    "https://youtu.be/dQw4w9WgXcQ?t=1",
                    "https://www.youtube.com/shorts/dQw4w9WgXcQ"):
            self.assertEqual(video_id(url), "dQw4w9WgXcQ")

    def test_times(self):
        self.assertEqual(start_offset("https://youtu.be/a?t=90"), 90)
        self.assertEqual(start_offset("https://youtu.be/a?t=1h2m3s"), 3723)
        self.assertEqual(start_offset("https://youtu.be/a"), 0)
        self.assertEqual(bot.parse_time("1:02:03"), 3723)
        self.assertEqual(bot.parse_time("90"), 90)
        self.assertIsNone(bot.parse_time("1:99"))
        self.assertIsNone(bot.parse_time("abc"))
        self.assertEqual(bot.clock(3723), "1:02:03")
        self.assertEqual(bot.clock(None), "live")


class Passthrough(unittest.TestCase):
    def test_only_mono_or_stereo_opus(self):
        for codec, channels, expected in (
            ("opus", 2, True), ("opus", None, True), ("opus", 4, False), ("mp4a.40.2", 2, False),
        ):
            info = {"url": "x", "acodec": codec, "audio_channels": channels}
            with patch.object(source, "_extract", return_value=info):
                self.assertIs(source._resolve(Track("t", "u", 1)).passthrough, expected)

    def test_description_packets_are_not_played(self):
        packets = [b"OpusHead..", b"OpusTags..", b"one", b"two", b""]

        class Opus(discord.AudioSource):
            def is_opus(self):
                return True

            def read(self):
                return packets.pop(0)

        audio = player_module.CountingSource(Opus())
        self.assertTrue(audio.is_opus())
        self.assertEqual([audio.read() for _ in range(3)], [b"one", b"two", b""])
        self.assertEqual(audio.frames, 2)


class FakeAudio(discord.AudioSource):
    """Silence; 'empty' tracks end at once and 'long' ones last 20 s."""

    def __init__(self, url, before_options="", options=""):
        self.left = {"empty": 0, "long": 1000, "mid": 40}.get(url, 3)
        FakeAudio.opened.append((url, before_options.partition("-ss ")[2]))

    def read(self):
        if not self.left:
            return b""
        self.left -= 1
        return bytes(3840)


class FakeVoice:
    def __init__(self):
        self.stopped = threading.Event()
        self.disconnected = False

    def play(self, source, after):
        self.stopped.clear()

        def run():
            while not self.stopped.wait(0.005) and source.read():
                pass
            after(None)

        threading.Thread(target=run, daemon=True).start()

    def stop(self):
        self.stopped.set()

    async def disconnect(self, force=False):
        self.disconnected = True


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, text, **_):
        self.sent.append(text)


class Playback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeAudio.opened = []
        self.resolved, self.wait = [], 0

        async def resolve(track):
            await asyncio.sleep(0.01)
            if track.url == "broken":
                raise SourceError("private video")
            self.resolved.append(track.url)
            now = time.time()
            return Stream(track.url, now + self.wait, now)

        self.suggestions, self.seeds = [], []

        async def suggest(seed, heard):
            self.seeds.append(seed.title)
            await asyncio.sleep(0.02)
            for name in self.suggestions:
                if name not in heard:
                    return Track(name, name, None)

        for patcher in (
            patch.object(player_module, "suggest", suggest),
            patch.object(player_module, "resolve", resolve),
            patch.object(discord, "FFmpegPCMAudio", FakeAudio),
            patch.object(player_module, "IDLE_SECONDS", 0.15),
            patch.object(player_module, "PREPARE_POLL", 0.005),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.voice, self.channel, self.closed = FakeVoice(), FakeChannel(), []
        self.player = Player(self.voice, self.channel, lambda: self.closed.append(1))

    async def asyncTearDown(self):
        await self.player.close()

    def add(self, *names, offset=0, duration=None):
        self.player.add([Track(name, name, duration) for name in names], offset)

    def urls(self):
        return [url for url, _ in FakeAudio.opened]

    async def until(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.005)

    async def test_plays_in_order_then_leaves(self):
        self.add("a", "b", "c")
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls(), ["a", "b", "c"])
        self.assertEqual(self.closed, [1])

    async def test_bad_tracks_do_not_stop_the_queue(self):
        self.add("broken", "empty", "a")
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls(), ["empty"] * 3 + ["a"])
        self.assertEqual(sum("⚠️" in text for text in self.channel.sent), 2)

    async def test_gives_up_after_repeated_failures(self):
        self.add(*["broken"] * 8)
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(sum("⚠️" in text for text in self.channel.sent), 5)

    async def test_skip(self):
        self.add("long", "a")
        await self.until(lambda: self.player.position == 0 and self.urls() == ["long"])
        self.player.skip()
        await self.until(lambda: self.urls() == ["long", "a"])

    async def test_skip_while_resolving(self):
        self.add("long", "a")
        await self.until(lambda: self.player.current)
        self.player.skip()
        await self.until(lambda: self.player.current and self.player.current.title == "a")

    async def test_seek_and_link_offset(self):
        self.add("long", offset=90)
        await self.until(lambda: FakeAudio.opened)
        await asyncio.sleep(0.05)
        self.player.seek(30)
        await self.until(lambda: len(FakeAudio.opened) == 2)
        self.assertEqual(FakeAudio.opened, [("long", "90"), ("long", "30")])
        self.assertEqual(self.resolved, ["long"])  # seeking reuses the link
        self.assertGreaterEqual(self.player.position, 30)

    async def test_dropped_stream_resumes_where_it_stopped(self):
        self.add("a", offset=45, duration=60)
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(FakeAudio.opened, [("a", "45")] * 3)
        self.assertEqual(self.resolved, ["a"] * 3)

    async def test_end_of_video_is_not_a_drop(self):
        self.add("a", offset=55, duration=60)
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(FakeAudio.opened, [("a", "55")])

    async def test_waits_until_link_is_ready_and_skip_cuts_the_wait(self):
        self.wait = 0.2
        started = time.monotonic()
        self.add("a")
        await self.until(lambda: FakeAudio.opened)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.wait = 30
        self.add("long")
        await self.until(lambda: self.resolved == ["a", "long"])
        self.player.skip()
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls(), ["a"])

    async def test_autoplay_continues_without_repeats_then_stops(self):
        self.suggestions = ["a", "s1", "s2"]
        self.player.set_autoplay(True)
        self.add("a")
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls(), ["a", "s1", "s2"])
        self.assertEqual(self.seeds, ["a", "s1", "s2"])
        self.assertFalse(self.player.autoplay)

    async def test_autoplay_turned_on_after_queue_ran_out(self):
        self.suggestions = ["long"]
        self.add("a")
        await self.until(lambda: self.urls() == ["a"] and not self.player.current)
        self.player.set_autoplay(True)
        await self.until(lambda: self.urls() == ["a", "long"])

    async def test_requests_beat_suggestions(self):
        self.suggestions = ["s1"]
        self.player.set_autoplay(True)
        self.add("a")
        await self.until(lambda: self.seeds)
        self.add("long")
        await self.until(lambda: len(self.urls()) == 2)
        self.assertEqual(self.urls(), ["a", "long"])

    async def test_skipped_suggestion_does_not_steer(self):
        self.suggestions = ["long", "s2"]
        self.player.set_autoplay(True)
        self.add("a")
        await self.until(lambda: self.urls() == ["a", "long"])
        self.player.skip()
        await self.until(lambda: self.urls() == ["a", "long", "s2"])
        self.assertEqual(self.seeds[:2], ["a", "a"])

    async def test_autoplay_and_loop_exclude_each_other(self):
        self.player.set_loop("all")
        self.player.set_autoplay(True)
        self.assertEqual(self.player.loop_mode, "off")
        self.player.set_loop("one")
        self.assertFalse(self.player.autoplay)

    def still_on_first(self):
        return self.player.current and self.player.current.title == "mid"

    async def test_next_in_queue_is_prepared_once_before_the_end(self):
        self.add("mid", "b", duration=1)
        await self.until(lambda: "b" in self.resolved)
        self.assertTrue(self.still_on_first())
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls(), ["mid", "b"])
        self.assertEqual(self.resolved, ["mid", "b"])

    async def test_nothing_is_prepared_far_from_the_end(self):
        self.add("long", "b", duration=500)
        await self.until(lambda: FakeAudio.opened)
        await asyncio.sleep(0.05)
        self.assertEqual(self.resolved, ["long"])

    async def test_suggestion_is_prepared_before_the_end(self):
        self.suggestions = ["long"]
        self.player.set_autoplay(True)
        self.add("mid", duration=1)
        await self.until(lambda: "long" in self.resolved)
        self.assertTrue(self.still_on_first())
        await self.until(lambda: self.urls() == ["mid", "long"])
        self.assertEqual(self.seeds, ["mid"])
        self.assertEqual(self.resolved, ["mid", "long"])

    async def test_request_replaces_prepared_suggestion(self):
        self.suggestions = ["s1"]
        self.player.set_autoplay(True)
        self.add("mid", duration=1)
        await self.until(lambda: "s1" in self.resolved)
        self.add("long")
        await self.until(lambda: len(self.urls()) == 2)
        self.assertEqual(self.urls(), ["mid", "long"])

    async def test_queue_change_after_preparing(self):
        self.add("mid", "b", "c", duration=1)
        await self.until(lambda: "b" in self.resolved)
        self.player.queue.reverse()
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls()[:3], ["mid", "c", "b"])

    async def test_failed_preparation_is_reported_only_when_played(self):
        self.add("mid", "broken", "b", duration=1)
        await self.until(lambda: self.voice.disconnected)
        self.assertEqual(self.urls(), ["mid", "b"])
        self.assertEqual(sum("⚠️" in text for text in self.channel.sent), 1)

    async def test_loops(self):
        self.player.loop_mode = "one"
        self.add("a", "b")
        await self.until(lambda: len(FakeAudio.opened) >= 3)
        self.assertEqual(set(self.urls()), {"a"})
        self.player.loop_mode = "all"
        seen = len(FakeAudio.opened)
        await self.until(lambda: len(FakeAudio.opened) >= seen + 4)
        self.assertEqual(set(self.urls()[seen + 1 :]), {"a", "b"})


if __name__ == "__main__":
    unittest.main()
