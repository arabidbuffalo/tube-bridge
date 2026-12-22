"""All configuration comes from environment variables (see .env.example)."""
import contextvars
import logging
import os
import re
import secrets
from urllib.parse import urlparse
from pathlib import Path

log = logging.getLogger("config")


def _env(name, default=""):
    return os.environ.get(name, default).strip().strip("'\"")


# The address Infuse / Jellyfin use to reach this container. Must be reachable
# from your Apple TV (use your server's LAN IP, not a Docker hostname).
PUBLIC_URL = _env("PUBLIC_URL", "http://localhost:8484").rstrip("/")

LIBRARY_DIR = Path(_env("LIBRARY_DIR", "/library"))
CONFIG_DIR = Path(_env("CONFIG_DIR", "/config"))
SYNC_INTERVAL_MINUTES = int(_env("SYNC_INTERVAL_MINUTES", "60"))
STREAM_CACHE_SECONDS = int(_env("STREAM_CACHE_SECONDS", "3600"))
MAX_HEIGHT = int(_env("MAX_HEIGHT", "1080"))
# Optional YouTube-only limit (e.g. 1440 while Floatplane stays at MAX_HEIGHT). 0 = use MAX_HEIGHT.
YT_MAX_HEIGHT = int(_env("YT_MAX_HEIGHT", "0") or 0)


def youtube_max_height() -> int:
    return min(MAX_HEIGHT, YT_MAX_HEIGHT) if YT_MAX_HEIGHT else MAX_HEIGHT
BACKFILL = int(_env("BACKFILL", "25"))
# Playlists (incl. Watch Later) are mirrored: up to this many videos, and videos removed
# from the playlist on YouTube are removed from the library too.
PLAYLIST_LIMIT = int(_env("PLAYLIST_LIMIT", "200"))


def _flag(name, default="true"):
    return _env(name, default).lower() not in ("0", "false", "no", "off")


# What to leave out
YT_SKIP_SHORTS = _flag("YT_SKIP_SHORTS")
YT_SKIP_LIVE = _flag("YT_SKIP_LIVE")              # recordings of live streams / premieres-as-streams
FLOATPLANE_SKIP_LIVE = _flag("FLOATPLANE_SKIP_LIVE")
PATREON_SKIP_LIVE = _flag("PATREON_SKIP_LIVE")
# Floatplane doesn't label stream recordings, so they're recognised by title
FLOATPLANE_LIVE_PATTERN = _env("FLOATPLANE_LIVE_PATTERN",
                               r"(?i)\b(wan show|live ?stream|stream vod|livestream vod)\b")
# "creator": one show per creator (e.g. all of LTT's channels together); "channel": one per channel
FLOATPLANE_GROUP_BY = _env("FLOATPLANE_GROUP_BY", "creator").lower()
# Remove Watch Later videos from the library once Jellyfin marks them played (needs
# JELLYFIN_URL + JELLYFIN_API_KEY). Your YouTube Watch Later list itself is not changed.
REMOVE_WATCHED = _env("REMOVE_WATCHED", "true").lower() not in ("0", "false", "no", "off")

JELLYFIN_URL = _env("JELLYFIN_URL").rstrip("/")
JELLYFIN_API_KEY = _env("JELLYFIN_API_KEY")
# Where Jellyfin sees tube-bridge's library folder (the right side of its volume line),
# used to ask Jellyfin to re-read a single video after its length changes.
JELLYFIN_LIBRARY_PATH = _env("JELLYFIN_LIBRARY_PATH", "/media/tube-bridge").rstrip("/")

# --- Floatplane: value of the `sails.sid` cookie from a logged-in browser
FLOATPLANE_SAILS_SID = _env("FLOATPLANE_SAILS_SID")
if FLOATPLANE_SAILS_SID.startswith("sails.sid="):
    FLOATPLANE_SAILS_SID = FLOATPLANE_SAILS_SID.split("=", 1)[1]
FLOATPLANE_SAILS_SID = FLOATPLANE_SAILS_SID.rstrip(";").replace('"', "").strip()
# Browsers can show the cookie URL-decoded ("s:abc…"); Floatplane expects it encoded ("s%3Aabc…")
if FLOATPLANE_SAILS_SID.startswith("s:"):
    FLOATPLANE_SAILS_SID = "s%3A" + FLOATPLANE_SAILS_SID[2:]

# --- Patreon: value of the `session_id` cookie from a logged-in browser
def _cookie_value(raw: str, name: str) -> str:
    """The cookie's value, whether just the value, name=value or a whole Cookie header was pasted."""
    raw = raw.replace('"', "").strip()
    m = re.search(rf"(?:^|[;\s]){re.escape(name)}\s*[=:]\s*([^;\s]+)", raw)
    return m.group(1) if m else raw.rstrip(";").strip()


PATREON_SESSION_ID = _cookie_value(_env("PATREON_SESSION_ID"), "session_id")
# Extra creators to include besides your memberships (campaign ids, comma-separated)
PATREON_CREATORS_EXTRA = [c.strip() for c in _env("PATREON_CREATORS").split(",") if c.strip()]

# --- Twitch: channels are added in the web UI. The login is optional: the `auth-token` cookie
# from a logged-in browser, so subscriptions / Turbo on that account apply (fewer or no ads,
# subscriber-only past broadcasts).
TWITCH_AUTH_TOKEN = _env("TWITCH_AUTH_TOKEN").removeprefix("auth-token=").rstrip(";").replace('"', "").strip()
# Default for how often to check who's live; can be changed in the web UI
TWITCH_LIVE_CHECK_SECONDS = int(_env("TWITCH_LIVE_CHECK_SECONDS", "60") or 60)
# In order of preference at equal resolution. AV1 is left out: most Apple TVs can't decode it in hardware.
TWITCH_VIDEO_CODECS = tuple(c.strip() for c in _env("TWITCH_VIDEO_CODECS", "avc1,hvc1,hev1").split(",") if c.strip())
# How live streams are served: "live" (standard live HLS), "timeline" (looks like a long
# finished video, for players without live support), "auto" (timeline for Infuse and for Jellyfin's ffmpeg, else live)
TWITCH_LIVE_MODE = _env("TWITCH_LIVE_MODE", "auto").lower()

# --- YouTube (optional): either a cookie header string or a Netscape cookies.txt path
YOUTUBE_COOKIES = _env("YOUTUBE_COOKIES")
YOUTUBE_COOKIES_FILE = _env("YOUTUBE_COOKIES_FILE")

USER_AGENT = "tube-bridge/1.0"

# --- Remote access (optional): a public https address for tube-bridge, e.g. through the
# same Cloudflare tunnel as Jellyfin. Only playback works there, and only with a secret key.
REMOTE_URL = _env("REMOTE_URL").rstrip("/")
REMOTE_HOST = (urlparse(REMOTE_URL).hostname or "").lower() if REMOTE_URL else ""
# When a request through REMOTE_URL comes from your own home connection, send it to
# PUBLIC_URL instead so video doesn't leave the house and come back.
LAN_SHORTCUT = _env("LAN_SHORTCUT", "true").lower() not in ("0", "false", "no", "off")


def _remote_key() -> str:
    if _env("REMOTE_KEY"):
        return _env("REMOTE_KEY")
    p = CONFIG_DIR / ".remote_key"
    if not p.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        p.write_text(secrets.token_urlsafe(18))
        p.chmod(0o600)
    return p.read_text().strip()


REMOTE_KEY = _remote_key() if REMOTE_URL else ""
REMOTE_BASE = f"{REMOTE_URL}/k/{REMOTE_KEY}" if REMOTE_URL else ""
# What .strm files point at: the remote address when set (works at home and away)
STRM_BASE = REMOTE_BASE or PUBLIC_URL

# Base for links inside playlists: the address the current request came in on
_base = contextvars.ContextVar("tube_bridge_base", default="")


def base() -> str:
    return _base.get() or PUBLIC_URL

# Video codecs to use for YouTube's separate video/audio streams, in order of preference.
# avc1 (H.264) plays everywhere but YouTube only offers it up to 1080p.
# Add av01 for 1440p/4K (AV1: software decoding on most Apple TVs).
YT_VIDEO_CODECS = tuple(c.strip() for c in _env("YT_VIDEO_CODECS", "avc1").split(",") if c.strip())

# Log every playback request (player, range, status). For troubleshooting only.
LOG_RELAY = _env("LOG_RELAY", "false").lower() in ("1", "true", "yes", "on")

# Highest resolution to use AV1 for (0 = no extra limit). AV1 is decoded in software on most
# Apple TVs, so e.g. 1440 keeps 4K AV1 (often choppy) out while still allowing 1440p.
YT_AV1_MAX_HEIGHT = int(_env("YT_AV1_MAX_HEIGHT", "0") or 0)

# Relay video chunks through tube-bridge (fixes CDNs that reject Jellyfin/Infuse).
PROXY_SEGMENTS = _env("PROXY_SEGMENTS", "true").lower() not in ("0", "false", "no", "off")

# SponsorBlock: categories to cut from YouTube videos. Empty = disabled.
# Options: sponsor, selfpromo, interaction, intro, outro, preview, hook, filler, music_offtopic
SPONSORBLOCK_CATEGORIES = [c.strip() for c in _env("SPONSORBLOCK_CATEGORIES", "sponsor,selfpromo,interaction").split(",") if c.strip()]
SPONSORBLOCK_API = _env("SPONSORBLOCK_API", "https://sponsor.ajay.app").rstrip("/")

# Daily yt-dlp update time (24h, container local time). Empty = disabled.
YTDLP_UPDATE_TIME = _env("YTDLP_UPDATE_TIME", "00:00")
if YTDLP_UPDATE_TIME and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", YTDLP_UPDATE_TIME):
    log.warning("YTDLP_UPDATE_TIME %r is not HH:MM; using 00:00", YTDLP_UPDATE_TIME)
    YTDLP_UPDATE_TIME = "00:00"


_warned_cookie = False


def youtube_cookiefile():
    """Returns a cookies.txt path for yt-dlp, or None."""
    if YOUTUBE_COOKIES_FILE:
        p = Path(YOUTUBE_COOKIES_FILE)
        if p.exists():
            return p
        global _warned_cookie
        if not _warned_cookie:
            log.warning("YOUTUBE_COOKIES_FILE %s does not exist – check the file name and folder", p)
            _warned_cookie = True
    if YOUTUBE_COOKIES:
        p = CONFIG_DIR / ".youtube_cookies.txt"
        if not p.exists():
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            lines = ["# Netscape HTTP Cookie File"]
            for part in YOUTUBE_COOKIES.split(";"):
                if "=" in part:
                    name, value = part.strip().split("=", 1)
                    lines.append("\t".join([".youtube.com", "TRUE", "/", "TRUE", "2147483647", name, value]))
            p.write_text("\n".join(lines) + "\n")
            p.chmod(0o600)
        return p
    return None


def youtube_cookie_mode():
    if YOUTUBE_COOKIES_FILE and Path(YOUTUBE_COOKIES_FILE).exists():
        return "file"
    if YOUTUBE_COOKIES:
        return "env"
    return ""


def reset_generated_cookies():
    """Rebuild the cookie file from the env on each start so .env edits take effect."""
    (CONFIG_DIR / ".youtube_cookies.txt").unlink(missing_ok=True)
