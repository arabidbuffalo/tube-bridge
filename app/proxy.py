"""Relays HLS sub-playlists and media segments through tube-bridge.

Some CDNs (YouTube's in particular) only serve a stream's chunks to a client that
sends the same headers yt-dlp used to get the link. Jellyfin's ffmpeg and Infuse
don't, so every chunk URI in our playlists is rewritten to point back here, and we
fetch it with the right headers. Links are HMAC-signed so this can't be used as an
open proxy.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from . import config

log = logging.getLogger("proxy")

_ALLOWED_HEADERS = ("user-agent", "referer", "origin")
_client: httpx.AsyncClient | None = None


def _secret() -> bytes:
    p = config.CONFIG_DIR / ".proxy_secret"
    if not p.exists():
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        p.write_bytes(os.urandom(32))
        p.chmod(0o600)
    return p.read_bytes()


_SECRET = None


def _key():
    global _SECRET
    if _SECRET is None:
        _SECRET = _secret()
    return _SECRET


_DROP_HEADERS = ("cookie", "host", "range", "content-length", "content-type", "connection", "accept-encoding")


def clean_headers(headers) -> dict:
    """The headers yt-dlp says to use for a format (User-Agent, Accept, Sec-Fetch-Mode, ...),
    minus anything that must not be forwarded."""
    h = {"User-Agent": config.USER_AGENT}
    h.update({k: v for k, v in (headers or {}).items() if k.lower() not in _DROP_HEADERS})
    return h


def _encode(data: dict) -> tuple[str, str]:
    payload = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return payload, sig


def _decode(payload: str, sig: str) -> dict:
    good = hmac.new(_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(good, sig):
        raise HTTPException(403, "bad signature")
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def is_playlist(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".m3u8")


def _auth_headers(d: dict, url: str) -> dict:
    """Floatplane's key/playlist endpoints need the login cookie. It's never put in our URLs;
    links only carry a flag and the cookie is added here, for floatplane.com hosts only."""
    host = (urlparse(url).hostname or "").lower()
    if d.get("a") == "fp" and config.FLOATPLANE_SAILS_SID and (host == "floatplane.com" or host.endswith(".floatplane.com")):
        return {"Cookie": f"sails.sid={config.FLOATPLANE_SAILS_SID}",
                "Origin": "https://www.floatplane.com", "Referer": "https://www.floatplane.com/"}
    return {}


def upstream_headers(d: dict) -> dict:
    h = dict(d.get("h") or {})
    h.update(_auth_headers(d, d["u"]))
    return h


# ffmpeg >= 7.1 (used by Jellyfin) only accepts HLS segments whose URL ends in a known
# extension that matches the actual format, so relay links end in a real file name.
SEGMENT_EXTS = ("ts", "m4s", "mp4", "m4a", "m4v", "aac", "mp3", "ac3", "eac3", "vtt", "webvtt", "cmfv", "cmfa", "mkv")


def _ext(url: str, default: str) -> str:
    path = urlparse(url).path.lower()
    ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    return ext if ext in SEGMENT_EXTS else default


# Relay links are short ids that point at instructions kept in memory (not encoded into
# the URL), so playlists stay close to their original size — big playlists upset players.
_LINK_TTL = 12 * 3600
_links: dict = {}
_links_lock = threading.Lock()


def _register(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":"), sort_keys=True).encode()
    lid = hmac.new(_key(), raw, hashlib.sha256).hexdigest()[:24]
    now = time.time()
    with _links_lock:
        _links[lid] = (now + _LINK_TTL, data)
        if len(_links) > 200_000:
            for k in [k for k, (exp, _) in _links.items() if exp < now]:
                del _links[k]
    return lid


def lookup(lid: str) -> dict:
    with _links_lock:
        hit = _links.get(lid)
    if not hit or hit[0] < time.time():
        raise HTTPException(404, "link expired – restart playback")
    if hit[0] - time.time() < _LINK_TTL / 2:  # still in use (long live streams)
        with _links_lock:
            _links[lid] = (time.time() + _LINK_TTL, hit[1])
    return hit[1]


def link(url: str, headers: dict, skip=None, route=None, auth=None, ext=None, exact=False, src=None, live=False) -> str:
    """Public URL that relays `url`: route 'hls' (sub-playlist), 'seg' (media bytes) or 'dash'
    (fragmented MP4 turned into an HLS playlist). `skip` carries SponsorBlock ranges along."""
    data = {"u": url, "h": headers}
    if skip:
        data["k"] = skip
        if exact:
            data["kx"] = True
    if auth:
        data["a"] = auth
    route = route or ("hls" if is_playlist(url) else "seg")
    if route == "dash" and ext:
        data["x"] = ext
    if src:
        data["src"] = src
    if live:
        data["live"] = True
    lid = _register(data)
    # ffmpeg >= 7.1 checks that segment URLs end in an extension matching their format
    name = "seg." + (ext or _ext(url, "ts")) if route == "seg" else "index.m3u8"
    return f"{config.base()}/{route}/{lid}/{name}"


def decode(payload: str, sig: str) -> dict:
    return _decode(payload, sig)


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(follow_redirects=True,
                                    timeout=httpx.Timeout(20.0, read=60.0),
                                    limits=httpx.Limits(max_connections=64, max_keepalive_connections=32))
    return _client


_PASS = ("content-type", "content-length", "content-range", "accept-ranges", "content-encoding",
         "last-modified", "etag")


async def relay_segment(payload: str, sig: str, request: Request):
    return await relay(_decode(payload, sig), request)


async def relay(d: dict, request: Request):
    headers = upstream_headers(d)
    rng = request.headers.get("range")
    if rng:
        headers["Range"] = rng
    c = client()
    try:
        upstream = await c.send(c.build_request(request.method, d["u"], headers=headers), stream=True)
        # YouTube can refuse a Range header but accept the same range as a URL parameter
        m = re.fullmatch(r"bytes=(\d+)-(\d+)", rng or "")
        host = (urlparse(d["u"]).hostname or "").lower()
        if upstream.status_code >= 400 and m and host.endswith(".googlevideo.com"):
            await upstream.aclose()
            a, b = int(m.group(1)), int(m.group(2))
            sep = "&" if "?" in d["u"] else "?"
            h2 = {k: v for k, v in headers.items() if k.lower() != "range"}
            upstream = await c.send(c.build_request(request.method, f"{d['u']}{sep}range={a}-{b}", headers=h2), stream=True)
            if upstream.status_code == 200:
                total = (parse_qs(urlparse(d["u"]).query).get("clen") or ["*"])[0]
                return StreamingResponse(_body(upstream), status_code=206, headers={
                    "Content-Type": upstream.headers.get("content-type", "video/mp4"),
                    "Content-Range": f"bytes {a}-{b}/{total}", "Content-Length": str(b - a + 1),
                    "Accept-Ranges": "bytes"})
        # Twitch lists copyright-muted VOD chunks under their original name, which is blocked
        if upstream.status_code >= 400 and "-unmuted." in d["u"]:
            await upstream.aclose()
            upstream = await c.send(c.build_request(request.method, d["u"].replace("-unmuted.", "-muted."),
                                                    headers=headers), stream=True)
    except httpx.HTTPError as e:
        log.warning("segment fetch failed (%s): %s", urlparse(d["u"]).hostname, e)
        raise HTTPException(502, "upstream segment failed")
    if upstream.status_code >= 400:
        log.warning("segment upstream returned HTTP %s from %s%s", upstream.status_code, urlparse(d["u"]).hostname,
                    urlparse(d["u"]).path[:60])
    out_headers = {k: v for k, v in upstream.headers.items() if k.lower() in _PASS}
    return StreamingResponse(_body(upstream), status_code=upstream.status_code, headers=out_headers)


async def _body(upstream):
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    finally:
        await upstream.aclose()
