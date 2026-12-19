<p align="center"><img src="app/static/logo.png" width="128" alt="tube-bridge logo"></p>

# tube-bridge

tube-bridge shows your YouTube subscriptions and your Floatplane creators as Jellyfin TV libraries. **Nothing is downloaded.** Each video is a small `.strm` file that points back to tube-bridge. When you press play in Infuse, tube-bridge gets a fresh stream link and hands it over.

```
Infuse (Apple TV) ──► Jellyfin ──► .strm ──► http://<server>:8484/play/yt/<id>
                                                   │ resolves a fresh link on demand
                                                   ▼
                                     YouTube HLS / Floatplane HLS
```

## Quick start

```bash
cp .env.example .env     # then edit .env
docker compose up -d --build
```

Then open `http://<server>:8484` and add YouTube channels. You can enter `@handle`, a channel URL or a playlist URL. Your Floatplane creators are picked up automatically from the cookie in `.env`.

### `.env`

| Variable | |
|---|---|
| `PUBLIC_URL` | **Required.** Your server's LAN address, e.g. `http://192.168.1.50:8484`. The Apple TV must be able to reach it. |
| `FLOATPLANE_SAILS_SID` | Floatplane login cookie (see below). |
| `YOUTUBE_COOKIES` / `YOUTUBE_COOKIES_FILE` | Optional. Needed only for members-only or age-restricted videos. |
| `MAX_HEIGHT` | Highest quality to stream (default `1080`). |
| `BACKFILL` | How many of the newest videos to add per channel (default `25`). |
| `SYNC_INTERVAL_MINUTES` | How often to check for new videos (default `60`). |
| `SPONSORBLOCK_CATEGORIES` | SponsorBlock categories to cut from YouTube videos (default `sponsor,selfpromo,interaction`). Empty = off. |
| `YTDLP_UPDATE_TIME` | Daily yt-dlp update time, 24h in your `TZ` (default `00:00`). Leave empty to disable. |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY` | Optional. tube-bridge asks Jellyfin to rescan as soon as new videos arrive. |

Wrap cookie values in single quotes. Restart the container after you edit `.env`: `docker compose up -d`.

**Getting the Floatplane cookie:** log in at floatplane.com in a desktop browser, open DevTools → Application (Chrome) or Storage (Firefox/Safari) → Cookies → `www.floatplane.com`, and copy the value of `sails.sid`. tube-bridge uses this cookie instead of your username and password. Floatplane's login can require two-factor authentication and captchas, which a background app can't complete. When the cookie expires, the web UI shows an error. Paste a fresh cookie into `.env` and restart.

**YouTube cookies (optional):** in DevTools → Network, click any request to `youtube.com` and copy the `Cookie` request header into `YOUTUBE_COOKIES`. You can instead put a Netscape-format `cookies.txt` in `./config` and set `YOUTUBE_COOKIES_FILE=/config/youtube_cookies.txt`.

## Jellyfin setup (no plugin needed)

tube-bridge writes standard `.nfo` metadata files. Jellyfin's built-in NFO reader handles titles, descriptions, air dates and artwork.

1. Mount tube-bridge's `./library` folder into your Jellyfin container, e.g. `- /path/to/tube-bridge/library:/media/tube-bridge:ro`.
2. Add two libraries with content type **Shows**:
   - **YouTube** → `/media/tube-bridge/youtube`
   - **Floatplane** → `/media/tube-bridge/floatplane`
3. In each library's settings:
   - Under *Metadata downloaders* and *Image fetchers*, **uncheck everything** (TheMovieDb, TheTVDB, OMDb, …).
   - Under *Metadata readers*, keep **Nfo** checked.
   - Turn off *Automatically refresh metadata from the internet*.

The library looks like this:

```
YouTube/
  Channel Name/                 ← show (poster = channel avatar, fanart = banner)
    Season 2026/                ← one season per year
      2026-12-18_1430 - Video Title [id].strm
      2026-12-18_1430 - Video Title [id].nfo         ← title, description, air date
      2026-12-18_1430 - Video Title [id]-thumb.jpg   ← thumbnail
Floatplane/
  LTT / TechLinked / …          ← one show per Floatplane channel
```

Episodes are numbered 1, 2, 3… in upload order within each year.

## Infuse

1. Add your Jellyfin server in Infuse.
2. In the share's settings, enable the option to use the **server's library and metadata** ("Library Mode", or similar wording depending on your Infuse version). Infuse then shows Jellyfin's titles, thumbnails and **video descriptions**, instead of trying to match YouTube videos against TMDB.
3. If you added the libraries before changing this setting, refresh the library in Infuse.

## How playback works

- **YouTube:** tube-bridge prefers YouTube's combined HLS stream, which is seekable and plays natively in Infuse. If no HLS stream is offered, it combines H.264 video and AAC audio on the fly with ffmpeg. This fallback plays fine but has limited seeking.
- **Floatplane:** tube-bridge requests the HLS stream from Floatplane's delivery API at your `MAX_HEIGHT`.
- tube-bridge serves the playlists itself and rewrites every segment link to a full URL. This works whether Infuse plays the URL directly or Jellyfin proxies it.
- **SponsorBlock:** when you press play, tube-bridge looks up the video's SponsorBlock segments and removes those parts from the stream. Infuse never sees them, so no skip button or plugin is needed. Cuts are accurate to a few seconds, because streams come in short chunks. The lookup is private: only a 4-character hash prefix is sent, never the video ID. SponsorBlock applies to YouTube only. It doesn't cover Floatplane, and it doesn't apply in the rare cases where YouTube offers no HLS stream.
- Resolved links are cached for an hour. When a link expires, tube-bridge resolves it again.

## Troubleshooting

- **YouTube suddenly won't play:** restart the container. yt-dlp updates itself every day at midnight and on every start, because YouTube changes often. After a midnight update that installs a new version, tube-bridge waits for any running sync to finish, then restarts itself so the new version loads. This relies on `restart: unless-stopped` in `docker-compose.yml`.
- **Floatplane shows an error:** the cookie has expired. Paste a fresh one into `.env` and restart.
- **Descriptions or thumbnails are missing in Jellyfin:** confirm the online metadata fetchers are off and Nfo is on. Then choose *Refresh metadata → Replace all metadata* on the library.
- **Video won't play away from home:** `PUBLIC_URL` is a LAN address. Use something you can reach remotely, such as Tailscale.
- The web UI log shows each sync. For full detail, run `docker logs tube-bridge`.

This tool is for personal use with accounts you already have. Don't expose it to the internet without authentication in front of it.
