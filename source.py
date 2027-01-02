"""Turns a link or search text into playable tracks.

The player only depends on `Track`, `Stream`, `lookup`, `suggest` and `resolve`, so another
source (local files, radio) can be added without touching bot.py.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import yt_dlp

MAX_PLAYLIST_ITEMS = 200
LOOKUP_TIMEOUT = 60
SUGGESTIONS = 25
SEARCH_RESULTS = 5

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}


class SourceError(Exception):
    """A problem worth showing to the person who ran the command."""


@dataclass
class Track:
    title: str
    url: str
    duration: int | None  # seconds; None for live streams
    requester: str = ""


@dataclass
class Stream:
    url: str
    ready_at: float  # YouTube refuses the link until its pre-roll ad time passes
    resolved_at: float
    passthrough: bool = False  # already in the format Discord plays


def _options(**extra) -> dict:
    options = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 15,
        "cachedir": False,
    }
    deno = shutil.which("deno")
    if deno:
        options["js_runtimes"] = {"deno": {"path": deno}}
    options.update(extra)
    return options


def _extract(target: str, **extra) -> dict:
    try:
        with yt_dlp.YoutubeDL(_options(**extra)) as ydl:
            info = ydl.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as error:
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(error))
        raise SourceError(message.removeprefix("ERROR: ")[:300]) from error
    if not info:
        raise SourceError("This video was not found.")
    return info


def _to_track(info: dict) -> Track:
    duration = info.get("duration")
    url = info.get("webpage_url") or info.get("url")
    return Track(
        title=info.get("title") or url,
        url=url,
        duration=int(duration) if duration else None,
    )


def classify(query: str) -> tuple[str, bool]:
    """Return (what to hand to yt-dlp, whether it is a whole playlist)."""
    query = query.strip().strip("<>")
    if not re.match(r"https?://", query, re.IGNORECASE):
        return f"ytsearch{SEARCH_RESULTS}:{query}", False
    parsed = urlparse(query)
    if (parsed.hostname or "").lower() not in YOUTUBE_HOSTS:
        raise SourceError("Only YouTube links and search text are supported.")
    # A video link that also carries &list= means just that video; only a
    # playlist's own page queues the whole list.
    is_playlist = parsed.path == "/playlist" and "list" in parse_qs(parsed.query)
    return query, is_playlist


def start_offset(query: str) -> int:
    """Seconds from a shared link's t= value, such as 90, 90s or 1h2m3s."""
    query = query.strip().strip("<>")
    if not re.match(r"https?://", query, re.IGNORECASE):
        return 0
    params = parse_qs(urlparse(query).query)
    value = (params.get("t") or params.get("start") or [""])[0]
    if value.isdigit():
        return int(value)
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", value)
    if not match:
        return 0
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def _lookup(query: str) -> list[Track]:
    target, is_playlist = classify(query)
    info = _extract(
        target,
        extract_flat="in_playlist",
        noplaylist=not is_playlist,
        playlistend=MAX_PLAYLIST_ITEMS,
    )
    if "entries" in info:
        # Searching for a show's name can return its channel first, and a
        # channel link lists tabs; neither is something to play.
        tracks = [_to_track(entry) for entry in info["entries"] if entry]
        tracks = [track for track in tracks if video_id(track.url) != track.url]
        if target.startswith("ytsearch"):
            tracks = tracks[:1]
    else:
        tracks = [_to_track(info)]
    if not tracks:
        raise SourceError("No videos found. Try another search, or a video or playlist link.")
    return tracks


def video_id(url: str) -> str:
    match = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/)([\w-]{11})", url)
    return match.group(1) if match else url


def _suggest(seed: Track, heard: set[str]) -> Track | None:
    """First unheard video from YouTube's Mix, or else from a title search.

    Only music tends to have a Mix, so podcasts and talks need the search.
    """
    seed_id = video_id(seed.url)
    mix = f"https://www.youtube.com/watch?v={seed_id}&list=RD{seed_id}"
    for target in (mix, f"ytsearch{SUGGESTIONS}:{seed.title}"):
        try:
            info = _extract(
                target,
                extract_flat="in_playlist",
                noplaylist=False,
                playlistend=SUGGESTIONS,
            )
        except SourceError:
            continue
        for entry in info.get("entries") or []:
            # No duration means a live stream, which would never end.
            if entry and entry.get("duration"):
                track = _to_track(entry)
                if video_id(track.url) not in heard:
                    return track
    return None


def _resolve(track: Track) -> Stream:
    info = _extract(track.url, noplaylist=True)
    url = info.get("url")
    if not url:
        raise SourceError("This video has no playable audio.")
    if not track.duration and info.get("duration"):
        track.duration = int(info["duration"])
    now = time.time()
    return Stream(
        url,
        ready_at=info.get("available_at") or now,
        resolved_at=now,
        # Discord only takes mono or stereo; surround has to be mixed down.
        passthrough=info.get("acodec") == "opus" and (info.get("audio_channels") or 2) <= 2,
    )


async def _in_thread(function, *arguments):
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(function, *arguments), LOOKUP_TIMEOUT
        )
    except asyncio.TimeoutError:
        raise SourceError("YouTube took too long to respond. Try again.") from None


async def lookup(query: str) -> list[Track]:
    return await _in_thread(_lookup, query)


async def suggest(seed: Track, heard: set[str]) -> Track | None:
    return await _in_thread(_suggest, seed, heard)


async def resolve(track: Track) -> Stream:
    """Resolved right before playback because these links expire in hours."""
    return await _in_thread(_resolve, track)
