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


def normalize(s: str) -> str:
    """Accepts @handle, UC… channel id, channel URL or playlist URL."""
    s = s.strip()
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

    is_playlist = "list=" in url
    name = info.get("title") if is_playlist else (info.get("channel") or info.get("uploader") or info.get("title"))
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
             "copyright", "not available in your country")


def is_permanent_error(msg: str) -> bool:
    m = msg.lower()
    return any(k in m for k in PERMANENT)


def published(info: dict) -> datetime:
    ts = info.get("timestamp") or info.get("release_timestamp")
    if ts:
        return datetime.fromtimestamp(ts).astimezone()
    if info.get("upload_date"):
        return datetime.strptime(info["upload_date"], "%Y%m%d")
    return datetime.now()


def _has(v):
    return v not in (None, "none")


def pick_stream(info: dict, max_h: int) -> dict:
    """Prefers a muxed HLS rendition (seekable, plays natively in Infuse).
    Falls back to remuxing separate video+audio on the fly, then a progressive file."""
    fmts = info.get("formats") or []
    headers = info.get("http_headers") or {}

    def best(cands):
        ok = [f for f in cands if (f.get("height") or 0) <= max_h]
        if ok:
            return max(ok, key=lambda f: ((f.get("height") or 0), f.get("tbr") or 0))
        return min(cands, key=lambda f: f.get("height") or 0) if cands else None

    hls = [f for f in fmts if str(f.get("protocol", "")).startswith("m3u8")
           and _has(f.get("vcodec")) and f.get("acodec") != "none"]
    f = best(hls)
    if f:
        return {"kind": "hls", "url": f["url"], "headers": f.get("http_headers") or headers}

    https = [f for f in fmts if f.get("protocol") in ("https", "http")]
    vids = [f for f in https if _has(f.get("vcodec")) and not _has(f.get("acodec"))
            and str(f.get("vcodec", "")).startswith("avc1")]
    auds = [f for f in https if _has(f.get("acodec")) and not _has(f.get("vcodec"))
            and str(f.get("acodec", "")).startswith("mp4a")]
    v = best(vids)
    if v and auds:
        a = max(auds, key=lambda f: f.get("abr") or 0)
        return {"kind": "mux", "video": v["url"], "audio": a["url"], "headers": v.get("http_headers") or headers}

    prog = [f for f in https if _has(f.get("vcodec")) and _has(f.get("acodec"))]
    f = best(prog)
    if f:
        return {"kind": "direct", "url": f["url"]}
    raise RuntimeError("no playable format found")


def resolve_stream(vid: str, max_h: int) -> dict:
    return pick_stream(video_info(vid), max_h)
