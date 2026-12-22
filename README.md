<p align="center">
  <img src="docs/images/banner.png" alt="tube-bridge: YouTube and Floatplane in Jellyfin, streamed, never downloaded" width="100%">
</p>

**tube-bridge** is a small Docker app that shows your YouTube subscriptions and your Floatplane creators as **Jellyfin TV libraries**, without downloading a single video.

Each video becomes a tiny `.strm` file plus metadata (title, description, air date, thumbnail). When you press play in Infuse or any Jellyfin client, tube-bridge gets a fresh stream link right then and passes it through, so videos take up no disk space.

## Features

- 📺 **Channels as TV shows.** Each YouTube channel or Floatplane channel is a show, each year is a season, and episodes are numbered in upload order.
- 📝 **Real metadata.** Titles, full video descriptions, air dates, runtimes, thumbnails, channel posters and banners, all from NFO files. No Jellyfin plugin is needed.
- ⚡ **Streams on demand.** Nothing is downloaded. Links are resolved when you press play and cached for an hour.
- ✂️ **SponsorBlock built in.** Sponsor segments are cut out of YouTube streams before they reach your player, so they work in Infuse with no skip button. Lookups are privacy-preserving.
- 🎨 **Patreon creators' YouTube videos.** Paste the YouTube video or playlist link from a creator's post and it's filed under that creator.
- 🔴 **Twitch, live and VODs.** Add channels by link. A "Twitch Live" show lists every channel that's live right now, and past broadcasts can be switched on or off per channel.
- 🛩️ **Floatplane support.** Every creator you subscribe to is added automatically, using your login cookie.
- 🔄 **Hands-off.** It checks for new videos on a schedule, can tell Jellyfin to rescan right away, and updates yt-dlp every night.
- 🧛 **Simple web UI** in the Dracula theme for adding and removing YouTube channels, with a resolution limit per channel.

## Screenshots

<table>
  <tr>
    <td width="68%"><img src="docs/images/web-ui.png" alt="tube-bridge web UI on desktop"></td>
    <td width="32%"><img src="docs/images/web-ui-mobile.png" alt="tube-bridge web UI on a phone"></td>
  </tr>
  <tr>
    <td align="center"><sub>Web UI: subscriptions, Floatplane status, settings and the sync log</sub></td>
    <td align="center"><sub>Works on your phone too</sub></td>
  </tr>
</table>

<sub>Channel names in the screenshots are examples.</sub>

## How it works

<p align="center"><img src="docs/images/flow.png" alt="Infuse plays from Jellyfin, Jellyfin reads .strm files, tube-bridge resolves streams from YouTube and Floatplane" width="100%"></p>

1. **Sync:** on a schedule (hourly by default), tube-bridge checks your channels and writes a `.strm` file, an `.nfo` metadata file and a thumbnail for each new video.
2. **Browse:** Jellyfin scans that folder like any other TV library. Infuse shows the shows, seasons, thumbnails and descriptions.
3. **Play:** the `.strm` file points to `http://<server>:8484/play/…`. tube-bridge resolves a fresh stream link, removes any SponsorBlock segments, and hands the stream to the player.

## Quick start

```bash
git clone https://github.com/arabidbuffalo/tube-bridge.git
cd tube-bridge
cp .env.example .env     # then edit .env
docker compose up -d --build
```

Then open `http://<server>:8484` and add YouTube channels. You can enter `@handle`, a channel URL or a playlist URL. Type `watch later` to add your Watch Later list, which needs YouTube cookies. Your Floatplane creators are picked up automatically from the cookie in `.env`.

### `.env`

| Variable | |
|---|---|
| `PUBLIC_URL` | **Required.** Your server's LAN address, e.g. `http://192.168.1.50:8484`. The Apple TV must be able to reach it. |
| `FLOATPLANE_SAILS_SID` | Floatplane login cookie (see below). |
| `TWITCH_AUTH_TOKEN` | Optional Twitch login (the `auth-token` cookie), so your subscriptions or Turbo apply. Only sent to Twitch's API. |
| `TWITCH_LIVE_CHECK_SECONDS` | Default for how often to check who's live (default `60`, minimum `30`). The web UI setting overrides it. |
| `TWITCH_LIVE_MODE` | `auto` (default), `timeline` or `live`. See *Twitch* below. |
| `TWITCH_VIDEO_CODECS` | Default `avc1,hvc1,hev1` (H.264 and HEVC). AV1 is left out because most Apple TVs can't decode it in hardware. |
| `YOUTUBE_COOKIES` / `YOUTUBE_COOKIES_FILE` | Optional. Needed only for members-only or age-restricted videos. |
| `MAX_HEIGHT` | Highest quality to stream (default `1080`). |
| `YT_MAX_HEIGHT` | Optional lower limit for YouTube only, e.g. `1440` while Floatplane stays at `MAX_HEIGHT` (default `0`, no extra limit). Each channel can override it in the web UI, up to `MAX_HEIGHT`. |
| `PLAYLIST_LIMIT` | Most videos to take from a playlist, including Watch Later (default `200`). Playlists are mirrored: videos removed on YouTube are removed from the library. |
| `REMOVE_WATCHED` | Remove Watch Later videos from the library once Jellyfin marks them played (default `true`; needs the Jellyfin URL and API key). Your YouTube Watch Later list is never changed. |
| `YT_SKIP_SHORTS`, `YT_SKIP_LIVE` | Leave out YouTube Shorts and recordings of live streams (both default `true`). Turning one off brings those videos in at the next sync. |
| `FLOATPLANE_SKIP_LIVE`, `FLOATPLANE_LIVE_PATTERN` | Leave out Floatplane live-stream recordings (default `true`). Floatplane doesn't label them, so they're recognised by title; the default pattern matches the WAN Show and titles containing "livestream". |
| `FLOATPLANE_GROUP_BY` | `creator` (default): one show per creator, so all of LTT's channels appear under one show. `channel`: one show per Floatplane channel. Switching to `creator` moves existing episodes over automatically. |
| `BACKFILL` | How many of the newest videos to add per channel (default `25`). |
| `SYNC_INTERVAL_MINUTES` | How often to check for new videos (default `60`). |
| `SPONSORBLOCK_CATEGORIES` | SponsorBlock categories to cut from YouTube videos (default `sponsor,selfpromo,interaction`). Empty = off. |
| `YT_VIDEO_CODECS` | YouTube video codecs in order of preference (default `avc1`, H.264, up to 1080p). For 1440p and 4K add `vp9` (e.g. `vp9,avc1`) or `av01` (e.g. `avc1,av01`). VP9 comes in WebM, which tube-bridge repackages chunk by chunk into fMP4 without re-encoding. HDR versions are skipped. |
| `YT_AV1_MAX_HEIGHT` | With `av01` enabled, the highest resolution to use AV1 for (default `0`, no extra limit). `1440` avoids 4K AV1, which is often choppy on Apple TVs without AV1 hardware. |
| `PROXY_SEGMENTS` | Relay video chunks through tube-bridge (default `true`). Needed for YouTube, whose servers reject Jellyfin's player otherwise. |
| `YTDLP_UPDATE_TIME` | Daily yt-dlp update time, 24h in your `TZ` (default `00:00`). Leave empty to disable. |
| `JELLYFIN_LIBRARY_PATH` | Where Jellyfin sees tube-bridge's library folder (default `/media/tube-bridge`). Used to have Jellyfin re-read one video after its length changes. |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY` | Optional. tube-bridge asks Jellyfin to rescan as soon as new videos arrive. |

Wrap cookie values in single quotes. Restart the container after you edit `.env`: `docker compose up -d`.

**Getting the Floatplane cookie:** log in at floatplane.com in a desktop browser, open DevTools → Application (Chrome) or Storage (Firefox/Safari) → Cookies → `www.floatplane.com`, and copy the value of `sails.sid`. tube-bridge uses this cookie instead of your username and password. Floatplane's login can require two-factor authentication and captchas, which a background app can't complete. When the cookie expires, the web UI shows an error. Paste a fresh cookie into `.env` and restart.

**YouTube cookies (optional):** in DevTools → Network, click any request to `youtube.com` and copy the `Cookie` request header into `YOUTUBE_COOKIES`. You can instead put a Netscape-format `cookies.txt` in `./config` and set `YOUTUBE_COOKIES_FILE=/config/youtube_cookies.txt`.

## Jellyfin setup (no plugin needed)

tube-bridge writes standard `.nfo` metadata files. Jellyfin's built-in NFO reader handles titles, descriptions, air dates and artwork.

1. Mount tube-bridge's `./library` folder into your Jellyfin container, e.g. `- /path/to/tube-bridge/library:/media/tube-bridge:ro`.
2. Add a library for each service you use, with content type **Shows**:
   - **YouTube** → `/media/tube-bridge/youtube`
   - **Floatplane** → `/media/tube-bridge/floatplane`
   - **Patreon** → `/media/tube-bridge/patreon`, if you use Patreon
   - **Twitch** → `/media/tube-bridge/twitch`, if you use Twitch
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
  LinusTechTips/                ← one show per creator (all its channels)
```

Episodes are numbered 1, 2, 3… in upload order within each year.

## Infuse

1. Add your Jellyfin server in Infuse.
2. In the share's settings, enable the option to use the **server's library and metadata** ("Library Mode", or similar wording depending on your Infuse version). Infuse then shows Jellyfin's titles, thumbnails and **video descriptions**, instead of trying to match YouTube videos against TMDB.
3. If you added the libraries before changing this setting, refresh the library in Infuse.

## Playback details

- **YouTube:** since mid-2026, YouTube only offers ready-made HLS streams to signed-in sessions. For everything else, tube-bridge uses YouTube's separate video and audio MP4 files. It reads the chunk index at the start of each file and builds a standard HLS playlist from it, with the audio as its own track. Players fetch the chunks by byte range through tube-bridge. That gives native playback in Infuse, full seeking, no re-encoding and no downloads. Remuxing with ffmpeg is the last resort.
- **Floatplane:** tube-bridge requests the HLS stream from Floatplane's delivery API at your `MAX_HEIGHT`.
- tube-bridge serves the playlists itself and relays every video chunk, fetching each one with the same headers yt-dlp used. YouTube's servers reject chunk requests from other players, so this is what lets Jellyfin and Infuse play the stream. Relay links are signed, so tube-bridge can't be used as an open proxy.
- **SponsorBlock:** when you press play, tube-bridge looks up the video's SponsorBlock segments and removes those parts from the stream. Infuse never sees them, so no skip button or plugin is needed. Cuts are accurate to a few seconds, because streams come in short chunks. The lookup is private: only a 4-character hash prefix is sent, never the video ID. SponsorBlock applies to YouTube only. It doesn't cover Floatplane, and it doesn't apply in the rare cases where YouTube offers no HLS stream.
- Resolved links are cached for an hour. When a link expires, tube-bridge resolves it again.

## Twitch

Add channels in the web UI's Twitch section, by link or name.

- **Live:** tube-bridge checks who's live every minute (adjustable in the web UI). The **Twitch Live** show has one episode per channel that's live. An episode is removed when its stream ends, and the show's artwork turns grey when nobody is live.
- **VODs:** each channel has a switch for past broadcasts. When it's on, the channel also gets a show of its own. A finished stream is looked up about five minutes after it ends. Broadcasts that Twitch deletes are removed from the library, and subscriber-only ones are left out unless your login can play them.
- **Greyed-out artwork:** a channel that is offline with VODs off has nothing to watch, so it turns grey in the web UI. In Jellyfin it has no show of its own.
- **Ads:** Twitch puts ads into the stream itself. tube-bridge doesn't remove them. It plays them in line on a continuous timeline. Logging in to an account that is subscribed or has Turbo is the way to avoid them.
- **Live in Infuse:** Infuse doesn't support live HLS playlists, so it (and Jellyfin's ffmpeg) gets a 12-hour playlist whose chunks become available as they air. The length shown is not real, and skipping ahead of live isn't possible. H.264 only, which Twitch usually offers up to 1080p.
- **Problems:** open `/debug/tw/<channel>` or `/debug/tw/<video number>` on your home network.

## Patreon

tube-bridge doesn't connect to Patreon, whose bot protection doesn't allow it. Many creators embed YouTube videos in their posts, and those can be added by hand: paste the YouTube link in the web UI's Patreon section with the creator's name.

- A **video** link adds that video. A **playlist** link is followed: new videos appear at each sync, and ones removed from the playlist are removed here too.
- Each creator is a show in `/library/patreon`. SponsorBlock and resolution limits work as for any YouTube video.
- Videos that only play in Patreon's own player can't be added. If a creator offers a file to download, put it in `patreon/<Creator>/Season <year>/`; tube-bridge leaves your files alone.

## Remote access

`PUBLIC_URL` is a home-network address, so on its own, streams only work at home. To watch away from home, give tube-bridge a public https address, for example a second hostname on the Cloudflare tunnel you use for Jellyfin, pointing at `http://<server>:8484`. Then set it in `.env`:

```
REMOTE_URL=https://tube.example.com
```

On restart, tube-bridge rewrites the `.strm` files to use that address, so the same files work everywhere. To make sure Jellyfin picks them up, run *Scan All Libraries* afterwards.

- **Only playback is public.** On the public address, the web UI, the API and the diagnostics return 404.
- **A secret key protects playback links.** Every public link contains a key, generated into `config/.remote_key`, so strangers can't stream through your server. Your paid Floatplane videos stay yours.
- **Home traffic stays home.** A request through the public address that comes from your own home connection is redirected to `PUBLIC_URL`, so at-home video doesn't go out to the internet and back. Set `LAN_SHORTCUT=false` to turn this off.
- **Don't put a login page in front of the public address**, such as Cloudflare Access. Infuse can't get past it; the key already protects the links.

## Troubleshooting

- **YouTube suddenly won't play:** restart the container. yt-dlp updates itself every day at midnight and on every start, because YouTube changes often. After a midnight update that installs a new version, tube-bridge waits for any running sync to finish, then restarts itself so the new version loads. This relies on `restart: unless-stopped` in `docker-compose.yml`.
- **Floatplane shows an error:** the cookie has expired. Paste a fresh one into `.env` and restart.
- **Descriptions or thumbnails are missing in Jellyfin:** confirm the online metadata fetchers are off and Nfo is on. Then choose *Refresh metadata → Replace all metadata* on the library.
- **Video won't play away from home:** set `REMOTE_URL` (see *Remote access*).
- The web UI log shows each sync. For full detail, run `docker logs tube-bridge`.

## Project layout

```
app/
  main.py          web UI, API and the /play endpoints
  sync.py          scheduled sync: writes .strm, .nfo and artwork
  youtube.py       channel listing and stream resolution (yt-dlp)
  floatplane.py    Floatplane API client
  patreon.py       YouTube videos from Patreon posts, added by hand
  twitch.py        Twitch API client and stream resolution
  twitch_sync.py   live checks, the Twitch Live show, VODs
  live.py          live streams for players without live support
  sponsorblock.py  segment lookup and playlist cutting
  library.py       Jellyfin folder layout and NFO writer
  updater.py       nightly yt-dlp update
  static/          web UI and logo
docs/images/       README images
```

## Disclaimer

tube-bridge is for personal use with accounts you already have, and it isn't affiliated with YouTube, Floatplane, Jellyfin, SponsorBlock or Infuse. Don't expose it to the internet without authentication in front of it.
