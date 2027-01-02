# hoofung

Listen to anything on YouTube together in Discord. *Hoofung* comes from the Thai word for headphones.

Hoofung is a self-hosted Discord bot for listening to YouTube audio with friends in a voice channel. You run your own copy with your own bot token. It plays music, covers, podcasts, live streams and videos that run for hours.

- Takes a YouTube link, a playlist or plain search text
- No limits on the type or length of video
- Resumes from the same position if a stream drops partway through
- Prepares the next video early to keep the gap between videos short
- Finds suggested videos when the queue runs out, with `/autoplay`

> [!WARNING]
> Extracting audio from YouTube violates the YouTube Terms of Service. This project is meant for personal use in a small group, at your own risk. Do not run it as a public or paid bot.

## Requirements

- macOS with [Homebrew](https://brew.sh)
- `uv`, `ffmpeg` and `opus`

```bash
brew install uv ffmpeg opus
```

`uv` installs Python and the remaining dependencies on the first run.

## Setup

### 1. Get the code

```bash
git clone https://github.com/guptun2547/hoofung.git
cd hoofung
```

### 2. Create the Discord bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and select **New Application**.
2. Under **Installation**, set the install link to **None**.
3. Under **Bot**, turn off **Public Bot** so that only you can invite it.
4. Under **Bot**, select **Reset Token** and copy the token. Never share it.
5. Under **OAuth2 > URL Generator**, select the `bot` and `applications.commands` scopes, then the `View Channels`, `Send Messages`, `Connect` and `Speak` permissions.
6. Open the generated URL and add the bot to your server.

### 3. Add the token

```bash
cp .env.example .env
```

Open `.env` and set your token:

```
DISCORD_TOKEN=your-token
```

Git ignores `.env`. If the token is ever exposed, reset it in the Developer Portal.

## Usage

```bash
caffeinate -i uv run python bot.py
```

`caffeinate -i` stops the Mac from going to sleep on its own. The bot is online only while this command runs. Press `Ctrl+C` to stop it.

Join a voice channel, then use `/play` in that channel's chat or in any text channel the bot can see.

### Commands

| Command | Description |
| --- | --- |
| `/play <query>` | Play a link, a playlist (up to 200 videos) or the first search result |
| `/pause`, `/resume` | Pause or resume playback |
| `/skip` | Skip the current video |
| `/seek <time>` | Jump to a time, such as `90`, `12:30` or `1:02:03` |
| `/queue` | Show the current video and the next 10 |
| `/shuffle` | Shuffle the queue |
| `/loop <mode>` | Repeat the current video, the whole queue or nothing |
| `/autoplay` | Toggle playing suggested videos when the queue runs out |
| `/stop` | Stop, clear the queue and leave the channel |

### Behavior

- A link with a timestamp, such as `?t=90`, starts at that time if nothing else is playing or queued.
- A playlist link queues the whole playlist, up to 200 videos. The playlist must be public or unlisted.
- A link to a video inside a playlist (`watch?v=...&list=...`) plays only that video. To queue the whole playlist, share the link from the playlist's own page (`youtube.com/playlist?list=...`).
- Autoplay uses the video's YouTube Mix. Videos without one, such as most podcasts, use a search for similar titles. Autoplay and `/loop` cannot be on at the same time.
- The bot leaves after 5 minutes with an empty queue, or after 1 minute with nobody else in the channel.
- To change the volume for yourself, right-click the bot in the voice channel and adjust **User Volume**.
- YouTube's own Opus audio is sent to Discord unchanged, so no quality is lost. Videos without it are re-encoded.

## Troubleshooting

**Videos stop playing.** YouTube changes often. Update yt-dlp, then restart the bot:

```bash
uv lock --upgrade-package yt-dlp
```

**The bot appears to be speaking, but there is no sound.** Check the installed `davey` version with `uv pip show davey`. It must be 0.1.x, because discord.py 2.7.1 [does not support 0.2](https://github.com/Rapptz/discord.py/issues/10557). `pyproject.toml` pins a compatible version.

**The first video takes 10 to 15 seconds to start.** This is expected. When a video has a pre-roll ad, YouTube makes the audio available only after the ad would have finished.

**Seeking takes 6 to 7 seconds.** This is expected.

**A video will not play.** Private, age-restricted and members-only videos are not supported.

## Development

| File | Purpose |
| --- | --- |
| [bot.py](bot.py) | Discord commands and voice channel handling |
| [player.py](player.py) | Queue, playback, autoplay and preparing the next video |
| [source.py](source.py) | YouTube search and audio links, using yt-dlp |
| [tests/test_bot.py](tests/test_bot.py) | Offline tests that need no token |

```bash
uv run python -m unittest tests/test_bot.py
```

## License

Released under the [MIT License](LICENSE).
