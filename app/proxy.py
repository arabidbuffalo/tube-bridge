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
from urllib.parse import urlencode, urlparse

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


def clean_headers(headers) -> dict:
    h = {"User-Agent": config.USER_AGENT}
    h.update({k: v for k, v in (headers or {}).items() if k.lower() in _ALLOWED_HEADERS})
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


def link(url: str, headers: dict, skip=None, route=None) -> str:
    """Public URL that relays `url`: route 'hls' (sub-playlist), 'seg' (media bytes) or 'dash'
    (fragmented MP4 turned into an HLS playlist). `skip` carries SponsorBlock ranges along."""
    data = {"u": url, "h": headers}
    if skip:
        data["k"] = skip
    payload, sig = _encode(data)
    route = route or ("hls" if is_playlist(url) else "seg")
    return f"{config.PUBLIC_URL}/{route}?{urlencode({'p': payload, 's': sig})}"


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
    d = _decode(payload, sig)
    headers = dict(d.get("h") or {})
    if "range" in request.headers:
        headers["Range"] = request.headers["range"]
    c = client()
    try:
        upstream = await c.send(c.build_request(request.method, d["u"], headers=headers), stream=True)
    except httpx.HTTPError as e:
        log.warning("segment fetch failed (%s): %s", urlparse(d["u"]).hostname, e)
        raise HTTPException(502, "upstream segment failed")
    if upstream.status_code >= 400:
        log.warning("segment upstream returned HTTP %s from %s", upstream.status_code, urlparse(d["u"]).hostname)
    out_headers = {k: v for k, v in upstream.headers.items() if k.lower() in _PASS}

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(body(), status_code=upstream.status_code, headers=out_headers)
