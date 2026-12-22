import logging
import re
from datetime import datetime

import yt_dlp

from . import config

log = logging.getLogger("youtube")


def _opts(**extra):
    o = {"quiet": True, "no_warnings": True, "skip_download": True}
    cookies = config.youtube_cookiefile()
    if cookies:
        o["cookiefile"] = str(cookies)
    o.update(extra)
    return o


WATCH_LATER = "https://www.youtube.com/playlist?list=WL"


def is_playlist(url: str) -> bool:
    return "list=" in url


def normalize(s: str) -> str:
    """Accepts @handle, UC… channel id, channel URL or playlist URL."""
    s = s.strip()
    if s.lower().replace(" ", "").replace("-", "") in ("wl", "watchlater", ":ytwatchlater"):
        return WATCH_LATER
    if s.startswith("@"):
        return f"https://www.youtube.com/{s}/videos"
    if re.fullmatch(r"UC[\w-]{22}", s):
        return f"https://www.youtube.com/channel/{s}/videos"
    if not s.startswith("http"):
        s = "https://" + s
    if "list=" in s:
        return s
    m = re.match(r"(https?://(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+))", s)
    if m:
        return m.group(1).replace("://m.", "://www.") + "/videos"
    return s


def channel_info(url: str) -> dict:
    with yt_dlp.YoutubeDL(_opts(extract_flat=True, playlistend=1)) as y:
        info = y.extract_info(url, download=False)
    thumbs = info.get("thumbnails") or []

    def pick(key):
        return next((t["url"] for t in thumbs if t.get("id") == key and t.get("url")), None)

    if url == WATCH_LATER:
        name = "Watch Later"
    elif is_playlist(url):
        name = info.get("title")
    else:
        name = info.get("channel") or info.get("uploader") or info.get("title")
    return {
        "name": name or "YouTube",
        "channel_id": info.get("channel_id") or info.get("id"),
        "description": info.get("description") or "",
        "avatar": pick("avatar_uncropped") or (thumbs[-1]["url"] if thumbs else None),
        "banner": pick("banner_uncropped"),
    }


def list_video_ids(url: str, limit: int) -> list[str]:
    with yt_dlp.YoutubeDL(_opts(extract_flat=True, playlistend=limit)) as y:
        info = y.extract_info(url, download=False)
    return [e["id"] for e in (info.get("entries") or []) if e and e.get("id")][:limit]


def video_info(vid: str) -> dict:
    with yt_dlp.YoutubeDL(_opts()) as y:
        return y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)


PERMANENT = ("private video", "members", "has been removed", "terminated", "no longer available",
             "copyright", "not available in your country", "blocked due to", "claimed content",
             "video unavailable. this video is not available")


def is_permanent_error(msg: str) -> bool:
    m = msg.lower()
    return any(k in m for k in PERMANENT)


def skip_reason(info: dict) -> str | None:
    """'short' or 'live' when the video should be left out under the current settings."""
    if config.YT_SKIP_LIVE and (info.get("live_status") in ("was_live", "post_live", "is_live")
                                or info.get("was_live")):
        return "live"
    if config.YT_SKIP_SHORTS:
        w, h = info.get("width") or 0, info.get("height") or 0
        if (info.get("media_type") == "short" or "/shorts/" in (info.get("webpage_url") or "")
                or ((info.get("duration") or 9999) <= 180 and h > w > 0)):
            return "short"
    return None


def published(info: dict) -> datetime:
    ts = info.get("timestamp") or info.get("release_timestamp")
    if ts:
        return datetime.fromtimestamp(ts).astimezone()
    if info.get("upload_date"):
        return datetime.strptime(info["upload_date"], "%Y%m%d")
    return datetime.now()


def _has(v):
    return v not in (None, "none")


def _slim(f: dict, headers: dict) -> dict:
    keep = ("url", "vcodec", "acodec", "width", "height", "fps", "tbr", "abr", "ext", "format_id", "dynamic_range")
    d = {k: f.get(k) for k in keep}
    d["headers"] = f.get("http_headers") or headers
    return d


def pick_stream(info: dict, max_h: int, prefer_dash: bool = False) -> dict:
    """Picks how to play a video, best option first:
    1. ready-made HLS with audio+video together (signed-in sessions only, since mid-2026)
    2. an HLS master playlist with separate audio
    3. the separate video+audio MP4 files, turned into HLS by tube-bridge (see dash.py)
    4. remuxing video+audio with ffmpeg (no seeking) / a progressive file."""
    fmts = info.get("formats") or []
    headers = info.get("http_headers") or {}

    def best(cands):
        ok = [f for f in cands if (f.get("height") or 0) <= max_h]
        if ok:
            return max(ok, key=lambda f: ((f.get("height") or 0), f.get("tbr") or 0))
        return min(cands, key=lambda f: f.get("height") or 0) if cands else None

    if prefer_dash:  # SponsorBlock cuts need the separate files (their timeline can be rewritten)
        try:
            r = pick_stream({**info, "formats": [f for f in fmts if not str(f.get("protocol", "")).startswith("m3u8")]}, max_h)
            if r["kind"] == "dash":
                return r
        except RuntimeError:
            pass

    hls = [f for f in fmts if str(f.get("protocol", "")).startswith("m3u8")]
    muxed = [f for f in hls if _has(f.get("vcodec")) and _has(f.get("acodec"))]
    f = best(muxed)
    if f:
        return {"kind": "hls", "url": f["url"], "headers": f.get("http_headers") or headers, "desc": f"HLS {f.get('height')}p"}
    masters = [f for f in hls if f.get("manifest_url") and _has(f.get("vcodec"))]
    f = best(masters)
    if f:
        return {"kind": "hls", "url": f["manifest_url"], "headers": f.get("http_headers") or headers,
                "max_h": max_h, "desc": "HLS master"}

    https = [f for f in fmts if f.get("protocol") in ("https", "http")]

    def codec_rank(f):
        v = str(f.get("vcodec", ""))
        if v.startswith("vp09.02") or (f.get("dynamic_range") or "SDR") != "SDR":
            return None  # HDR: skip
        name = "vp9" if v == "vp9" or v.startswith("vp09") else v
        return next((i for i, c in enumerate(config.YT_VIDEO_CODECS) if name.startswith(c)), None)

    def container_ok(f):
        name = str(f.get("vcodec", ""))
        if name == "vp9" or name.startswith("vp09"):
            return f.get("ext") == "webm"  # repackaged by webm.py
        return f.get("ext") == "mp4"

    def av1_ok(f):
        if not str(f.get("vcodec", "")).startswith("av01") or not config.YT_AV1_MAX_HEIGHT:
            return True
        return (f.get("height") or 0) <= config.YT_AV1_MAX_HEIGHT

    vids = [f for f in https if _has(f.get("vcodec")) and not _has(f.get("acodec"))
            and container_ok(f) and codec_rank(f) is not None and av1_ok(f)]
    auds = [f for f in https if _has(f.get("acodec")) and not _has(f.get("vcodec"))
            and f.get("ext") == "m4a" and str(f.get("acodec", "")).startswith("mp4a")]
    if vids and auds:
        ok = [f for f in vids if (f.get("height") or 0) <= max_h] or [min(vids, key=lambda f: f.get("height") or 0)]
        v = max(ok, key=lambda f: ((f.get("height") or 0), -codec_rank(f), f.get("tbr") or 0))
        a = max(auds, key=lambda f: f.get("abr") or f.get("tbr") or 0)
        return {"kind": "dash", "video": _slim(v, headers), "audio": _slim(a, headers), "headers": headers,
                "desc": f"{v.get('height')}p {str(v.get('vcodec')).split('.')[0]} + {str(a.get('acodec')).split('.')[0]}"}

    vids = [f for f in https if _has(f.get("vcodec")) and not _has(f.get("acodec"))
            and str(f.get("vcodec", "")).startswith("avc1")]
    v = best(vids)
    if v and auds:
        a = max(auds, key=lambda f: f.get("abr") or 0)
        return {"kind": "mux", "video": v["url"], "audio": a["url"], "headers": v.get("http_headers") or headers,
                "desc": "ffmpeg remux"}

    prog = [f for f in https if _has(f.get("vcodec")) and _has(f.get("acodec"))]
    f = best(prog)
    if f:
        return {"kind": "direct", "url": f["url"], "desc": f"progressive {f.get('height')}p"}
    raise RuntimeError("no playable format found")


def resolve_stream(vid: str, max_h: int, prefer_dash: bool = False) -> dict:
    info = video_info(vid)
    r = pick_stream(info, max_h, prefer_dash)
    # latest time any format becomes usable (YouTube makes links wait out the pre-roll ad)
    r["available_at"] = max((f.get("available_at") or 0) for f in (info.get("formats") or [{}]))
    return r
