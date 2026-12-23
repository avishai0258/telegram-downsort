<p align="center"><img src="assets/icon.png" width="128" alt="Downsort icon"></p>

<h1 align="center">Downsort</h1>
<p align="center"><b>Forward a movie or an episode to a Telegram bot. It lands in Jellyfin, correctly named, with subtitles.</b></p>

---

Telegram files usually have names like `VID_20240312_ab12.mp4`, but the channel's caption says
*"House of the Dragon season 2 episode 3"*. Downsort reads the caption, looks the title up on TMDB and saves the file
where Jellyfin, Plex and Emby expect it:

```
Movies/Piglet's Big Movie (2003)/Piglet's Big Movie (2003).mkv
Series/House of the Dragon/Season 02/House of the Dragon S02E03.mkv
```

## Features

- **Names from the caption**, not from the random file name. Release tags (`1080p`, `WEB-DL`, `x265`, channel names, links, emoji)
  are removed. English and Hebrew captions work (`S02E03`, `2x03`, `Season 2 Episode 3`, `עונה 2 פרק 3`, `ע2 פ3`).
- **Movie or series is detected automatically**, then confirmed on TMDB for the official title and year.
- **Sorted into your library**: `Movie (Year)/Movie (Year).ext` and `Show/Season 01/Show S01E02.ext`.
  An existing `Show (2019)` folder is reused. A second copy of a movie becomes a Jellyfin version (`Movie (2003) - Hebrew Dub.mkv`).
- **Jellyfin integration**: the new item is refreshed right away so the poster and metadata show up, and subtitles are fetched
  through Jellyfin's subtitle plugins (e.g. Open Subtitles) in your preferred languages, then **synced to the audio with ffsubsync**.
- **Live progress** in one message (bar, speed, ETA), a **finish summary** (size, time, average speed, destination) and buttons to
  **fix the type or rename** while the file downloads, or afterwards (the file is moved for you).
- **You control the downloads**: ⏸ pause / ▶️ resume and ✖ cancel on every download, `/pause` and `/resume` for all of
  them, 🚀 **Boost** to speed up one file and ⚡ **Only this** to pause the rest while it finishes.
  Choose how many files run at once and the speed in `/settings`.
- **Gentle on Telegram's limits**: the default speed uses 2 connections per file. If Telegram still asks to slow down
  (`FloodWait`), every download pauses once, continues by itself, and stays gentle for 30 minutes. Each download is
  one file on disk that continues where it stopped: no piles of retry files, nothing filling the disk.
- **Pick the name when it finishes**: TMDB's title, the text of the message that carried the file, or the original
  file name. No answer within 10 minutes means the best one is used. Can be set to ask only when unsure, or never.
- **No duplicates**: forward a movie or episode you already have and the bot compares it with your copy
  (resolution, bitrate, BluRay/WEB-DL/CAM). Better: it downloads and replaces the old one. Not better: it tells
  you and skips it, with buttons to download anyway.
- **SSD first, library disk last**: downloads go to a fast disk and are copied to the library when complete,
  so the hard disk can sleep. A file only starts when it fits completely; one too big for the SSD downloads
  straight to the library disk instead.
- **Robust**: resumes after timeouts and expired file references, files of any size (no 20 MB Bot API limit).
- **Tidies the library you already have**: `/organize` checks every movie and series folder, identifies each
  file on TMDB from its name (independent of what the media server guessed), and shows you the plan first.
  Sure matches are renamed with one tap, uncertain ones are offered one by one with the top candidates as
  buttons, and `/undo_organize` puts everything back. Optional nightly run (`ORGANIZE_AUTO=true`).
- **Startup and update notices**: after every restart (for example when the NAS reboots) the bot tells you
  it is back, which version runs, whether a check failed, and which downloads were cut off. It also tells you once
  when a new version is released.
- Private: only the Telegram users you list can use it.

## Quick start

You need a server with Docker (a NAS, a mini PC, Unraid…) and about 5 minutes.

### 1. Start the container

Create a folder (for example `docker/downsort`), save this as `docker-compose.yml` inside it, and change the
two paths on the left:

```yaml
services:
  downsort:
    image: ghcr.io/avishai0258/telegram-downsort:latest
    container_name: downsort
    restart: unless-stopped
    ports:
      - "8765:8765"                          # setup page
    volumes:
      - ./config:/config                     # settings; keep it
      - /path/to/media:/media                # the folder that holds your Movies and TV folders
      - /path/to/ssd/downloads:/downloads    # unfinished downloads (an SSD lets the hard disks sleep)
```

```sh
docker compose up -d
```

On a NAS you can paste the same text in the Docker app instead (see [NAS notes](#nas-notes)).

### 2. Open the setup page

Go to **`http://<your-server>:8765`** in a browser. The page walks you through everything:

| Step | What you do |
| --- | --- |
| **Telegram** | Paste your `api_id` / `api_hash` (from [my.telegram.org](https://my.telegram.org)) and a bot token (from [@BotFather](https://t.me/BotFather)). **Check** tests all three. Then message your new bot and press **Find me**: no need to look up your user id. |
| **Folders** | Browse and pick the Movies, TV shows, downloading and other-files folders. Each one shows its free space and whether it is an **SSD** or **HDD**, and the page warns you when downloads would keep the library disk awake. |
| **Library** | Optional: a free TMDB key for exact names, Jellyfin's address and key (the folder mapping is detected for you), subtitle languages. |
| **Downloads** | Files at once, speed, when to ask for the name. |
| **Save** | The bot starts and messages you in Telegram. Forward it a movie. |

The page closes after saving. To change settings later, send `/setup` to the bot and tap
**⚙️ Change settings**: it sends a private link that works for 30 minutes.

<details>
<summary>Prefer a settings file?</summary>

Copy [`.env.example`](.env.example) to `.env` next to `docker-compose.yml`, fill in the four required values,
and add `env_file: .env` to the service. The setup page is skipped when the required values are set.
If a value is wrong, the container stops with a clear message in its log, for example
`TG_API_HASH looks wrong: it should be 32 hex characters.`
</details>

## NAS notes

**UGREEN (UGOS Pro).** Docker app → **Project → Create**. Pick a folder such as `docker/downsort` and paste the
`docker-compose.yml`. Shares live under `/volume1/<share>` or `/volume2/<share>`; **Storage** shows which
volume is on an M.2 SSD: use a folder there for `/downloads`.

**Synology (DSM 7).** Container Manager → **Project → Create**, folder `/volume1/docker/downsort`.
Media is usually `/volume1/video`.

**Unraid.** Use the Compose Manager plugin, or add a container with image `ghcr.io/avishai0258/telegram-downsort:latest`,
map `/config` to `/mnt/user/appdata/downsort`, `/media` to your media share, `/downloads` to a cache-pool
folder, and port `8765`.

**Let the hard disks sleep.** Mount a folder on your SSD/NVMe as `/downloads` and pick a folder inside it as the
downloading folder. Files are copied to the library only when complete. No SSD? Pick a folder on the library
disk instead: the finished file is then moved instantly, not copied.

**Port 8765 taken?** Change the left number only, e.g. `"8790:8765"`, and open that port instead.

**File owner.** New files get the owner of your movies folder (the setup page fills in `PUID`/`PGID`), so you
can rename and delete them over the network.

**Jellyfin sees different paths?** If Jellyfin mounts the movies as `/data/movies` while Downsort sees
`/media/movies`, the setup page's Jellyfin check finds the matching library folders and fills them in.

## Settings

The setup page writes these to `config/downsort.env`. They can also be set as environment variables or in a
`.env` file ([`.env.example`](.env.example) explains each one); environment variables win. Only the first four are required.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TG_API_ID`, `TG_API_HASH` | — | From my.telegram.org |
| `TG_BOT_TOKEN` | — | From @BotFather |
| `ALLOWED_USERS` | — | Comma-separated Telegram user ids |
| `PUID`, `PGID` | (root) | Owner of the files the bot writes |
| `TMDB_API_KEY` | — | v3 key or v4 read token |
| `TMDB_LANGUAGE` | `en-US` | Language of folder names |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY` | — | Library refresh and subtitles |
| `JELLYFIN_MOVIES_DIR`, `JELLYFIN_SERIES_DIR` | same as the bot | Paths as Jellyfin sees them |
| `SUBTITLE_LANGUAGES` | `eng` | Preference order, ISO 639-2; empty = off |
| `SUBTITLE_SYNC` | `true` | Align subtitles with ffsubsync |
| `MOVIES_DIR`, `SERIES_DIR` | `/media/movies`, `/media/series` | Library folders inside the container |
| `OTHER_DIR` | `/downloads/other` | Non-video files |
| `TEMP_DIR` | `/downloads/incomplete` | Unfinished downloads (best on an SSD) |
| `FALLBACK_TEMP_DIR` | next to `MOVIES_DIR` | Used when a file does not fit in `TEMP_DIR` |
| `MIN_FREE_GB` | `2` | Space always left free on the download disks |
| `MAX_PARALLEL` | `2` | Files at the same time (also in `/settings`) |
| `DOWNLOAD_MODE` | `gentle` | `gentle` / `normal` / `fast`: connections per file (also in `/settings`) |
| `NAME_PROMPT` | `always` | Ask for the name when done: `always` / `unsure` / `never` (also in `/settings`) |
| `NAME_TIMEOUT` | `10` | Minutes to wait for that answer |
| `DUPLICATE_CHECK` | `true` | Skip what the library already has at least as good; replace it when the new copy is better |
| `MAX_RETRIES` | `5` | Retries after a timeout |
| `SERIES_FOLDER_YEAR` | `false` | New series folders as `Show (Year)` |
| `NOTIFY_STARTUP` | `true` | Message when the bot starts |
| `ORGANIZE_AUTO` | `false` | Tidy the library every night (sure matches only) |
| `ORGANIZE_TIME` | `04:00` | When the nightly tidy runs |
| `UPDATE_CHECK` | `true` | Announce new releases (GitHub, twice a day) |
| `WATCHTOWER_TOKEN` | — | Enables ⬆️ Update now through Watchtower (see Automatic updates) |
| `WATCHTOWER_URL` | `http://watchtower:8080` | Where Watchtower listens |
| `SETUP_PORT` | `8765` | Port of the setup page inside the container |

## Bot commands

| Command | |
| --- | --- |
| `/status` | Active downloads with progress |
| `/pause`, `/resume` | Pause or continue every download |
| `/settings` | Files at once, speed, when to ask for the name (buttons) |
| `/organize` | Check the existing library and tidy it (plan first, then Apply / Review) |
| `/undo_organize` | Reverse the last tidy |
| `/setup` | Configuration check, and a link to the settings page |
| `/update` | Update to the latest version (with automatic updates set up) |
| `/cancel` | Cancel all active downloads |
| `/help` | Usage |

## Updating

The bot tells you when a new version is out. With **automatic updates** set up, tap **⬆️ Update now** in that
message (or send `/update`): the bot updates itself and tells you when it is back.

### Automatic updates (optional)

Uncomment the `watchtower` block at the end of [`docker-compose.yml`](docker-compose.yml), pick a long random
token, and give the same token to Downsort as `WATCHTOWER_TOKEN` (setup page or `.env`). Watchtower only
updates containers with the `com.centurylinklabs.watchtower.enable=true` label, so your other containers are
left alone. It needs the Docker socket, which is why it is a separate, optional container.

### By hand

```sh
docker compose pull && docker compose up -d
```

On a NAS: open the project, **Redeploy**, and tick **pull the latest image**.

## Development

```sh
pip install -r requirements.txt pytest
python -m pytest tests
docker build -t downsort .
```

Images for `linux/amd64` and `linux/arm64` are built by GitHub Actions and published to
`ghcr.io/avishai0258/telegram-downsort` on every push to `main` and for every `v*` tag.

## License

[MIT](LICENSE)
