"""Turns YouTube's separate video + audio files (DASH, fragmented MP4) into HLS.

Without a signed-in session YouTube no longer offers ready-made HLS, only separate
video and audio files. Those files are fragmented MP4 with a `sidx` index at the
start that lists every chunk's byte range and duration. We read that index and
write HLS playlists that point at those byte ranges (EXT-X-BYTERANGE), with the
audio as a separate rendition. Players then fetch the chunks through our relay
with normal Range requests: native playback, seeking, no re-encoding, no downloads.
"""
import math
import struct
import threading
import time

import httpx
from urllib.parse import parse_qs, urlparse

from . import config, proxy

_cache: dict = {}
_lock = threading.Lock()


def range_url(url: str, start: int, end: int) -> str:
    """YouTube's servers also take the byte range as a `range=` URL parameter (what yt-dlp
    itself uses); some sessions refuse the Range header but accept this."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}range={start}-{end}"


def is_googlevideo(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(".googlevideo.com")


def _fetch(url, headers, start, end) -> bytes:
    """Fetch bytes start..end. Tries a Range header, then (YouTube) the range= parameter.
    Never reads more than asked, even if the server ignores the range."""
    want = end - start + 1
    attempts = [(url, {**(headers or {}), "Range": f"bytes={start}-{end}"})]
    if is_googlevideo(url):
        attempts.append((range_url(url, start, end), dict(headers or {})))
    last = None
    for u, h in attempts:
        try:
            with httpx.stream("GET", u, headers=h, timeout=20, follow_redirects=True) as r:
                if r.status_code >= 400:
                    last = f"HTTP {r.status_code}"
                    continue
                skip = start if (r.status_code == 200 and "range=" not in u) else 0
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) >= skip + want:
                        break
                return bytes(buf[skip:skip + want])
        except httpx.HTTPError as e:
            last = str(e)
    raise RuntimeError(f"couldn't read the start of the video file ({last})")


def content_length(url: str, headers: dict) -> int:
    """Total file size: YouTube puts it in the URL (clen=); otherwise ask the server."""
    clen = (parse_qs(urlparse(url).query).get("clen") or [None])[0]
    if clen and clen.isdigit():
        return int(clen)
    h = dict(headers or {})
    h["Range"] = "bytes=0-0"
    with httpx.stream("GET", url, headers=h, timeout=20, follow_redirects=True) as r:
        cr = r.headers.get("content-range", "")
        if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
            return int(cr.rsplit("/", 1)[1])
        if r.status_code == 200 and r.headers.get("content-length", "").isdigit():
            return int(r.headers["content-length"])
    raise RuntimeError("couldn't tell the video file's size")


def index_for(fmt: dict, headers: dict):
    """Chunk index for a YouTube DASH file: fMP4 (sidx) or WebM (Cues)."""
    if fmt.get("ext") == "webm":
        from . import webm
        return webm.index(fmt["url"], headers)
    return index(fmt["url"], headers)


def _boxes(data: bytes, pos: int = 0):
    while pos + 8 <= len(data):
        size, typ = struct.unpack(">I4s", data[pos:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > len(data):
                return
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            hdr = 16
        elif size == 0:
            return
        yield pos, size, hdr, typ
        pos += size


def parse_sidx(b: bytes):
    """b = sidx box payload (after the box header). Returns (timescale, first_offset, [(size, duration_units)])."""
    version = b[0]
    o = 4 + 4  # version/flags + reference_ID
    timescale = struct.unpack(">I", b[o:o + 4])[0]
    o += 4
    if version == 0:
        _ept, first = struct.unpack(">II", b[o:o + 8])
        o += 8
    else:
        _ept, first = struct.unpack(">QQ", b[o:o + 16])
        o += 16
    o += 2  # reserved
    count = struct.unpack(">H", b[o:o + 2])[0]
    o += 2
    refs = []
    for _ in range(count):
        ref, dur, _sap = struct.unpack(">III", b[o:o + 12])
        o += 12
        if ref >> 31:
            raise RuntimeError("hierarchical sidx not supported")
        refs.append((ref & 0x7FFFFFFF, dur))
    return timescale, first, refs


def index(url: str, headers: dict):
    """Returns (init_length, [(offset, size, seconds)]) for a fragmented MP4 URL."""
    now = time.time()
    with _lock:
        hit = _cache.get(url)
        if hit and hit[0] > now:
            return hit[1]
    data = _fetch(url, headers, 0, 65535)
    init_end = sidx = None
    for pos, size, hdr, typ in _boxes(data):
        if typ == b"moov":
            init_end = pos + size
        elif typ == b"sidx":
            if pos + size > len(data):
                data += _fetch(url, headers, len(data), pos + size - 1)
            sidx = (pos, size, hdr)
            break
        elif typ in (b"moof", b"mdat"):
            break
    if init_end is None or sidx is None:
        raise RuntimeError("file has no fragment index")
    pos, size, hdr = sidx
    timescale, first, refs = parse_sidx(data[pos + hdr:pos + size])
    offset = pos + size + first
    segs = []
    for rsize, dur in refs:
        segs.append((offset, rsize, dur / timescale))
        offset += rsize
    result = (init_end, segs)
    with _lock:
        _cache[url] = (now + config.STREAM_CACHE_SECONDS, result)
    return result


def media_playlist(url: str, headers: dict, ext: str = "mp4") -> str:
    init_len, segs = index(url, headers)
    link = proxy.link(url, headers, route="seg", ext=ext)
    target = max(1, math.ceil(max((s[2] for s in segs), default=1)))
    out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-PLAYLIST-TYPE:VOD",
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-INDEPENDENT-SEGMENTS",
           f'#EXT-X-MAP:URI="{link}",BYTERANGE="{init_len}@0"']
    for offset, size, secs in segs:
        out += [f"#EXTINF:{secs:.3f},", f"#EXT-X-BYTERANGE:{size}@{offset}", link]
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"


def master_playlist(video: dict, audio: dict, headers: dict, skip=None, exact=False) -> str:
    vh = proxy.clean_headers(video.get("headers") or headers)
    ah = proxy.clean_headers(audio.get("headers") or headers)
    cuts = bool(skip and exact)
    src = "webm" if video.get("ext") == "webm" else "mp4"
    # repackaged (continuous timeline) when there are cuts, and always for WebM/VP9
    vroute = "vid" if (cuts or src == "webm") else "dash"
    vlink = proxy.link(video["url"], vh, skip=skip, route=vroute, ext="mp4", exact=exact, src=src)
    alink = proxy.link(audio["url"], ah, skip=skip, route="aud" if cuts else "dash", ext="m4a", exact=exact)
    bw = int(((video.get("tbr") or 2500) + (audio.get("abr") or 128)) * 1000)
    vcodec = "vp09.00.50.08" if video["vcodec"] == "vp9" else video["vcodec"]
    attrs = [f"BANDWIDTH={bw}", f'CODECS="{vcodec},{audio["acodec"]}"', 'AUDIO="aud"']
    if video.get("width") and video.get("height"):
        attrs.append(f"RESOLUTION={video['width']}x{video['height']}")
    if video.get("fps"):
        attrs.append(f"FRAME-RATE={float(video['fps']):.3f}")
    return "\n".join([
        "#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS",
        f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Audio",DEFAULT=YES,AUTOSELECT=YES,URI="{alink}"',
        "#EXT-X-STREAM-INF:" + ",".join(attrs),
        vlink,
    ]) + "\n"
