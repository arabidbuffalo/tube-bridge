"""Audio for SponsorBlock-cut streams.

Video can only be cut where a chunk starts (at a keyframe), so cuts follow the video's
chunk boundaries. To keep audio in sync, the audio is cut at exactly the same moments:
its fMP4 chunks are repackaged with `ffmpeg -c copy` (no re-encoding), trimmed where a
cut falls inside a chunk (AAC frames are ~21 ms, so that's the precision), and each piece
is stamped with its real position in the stream.
"""
import struct
import subprocess
import threading

from . import config, dash

_init_cache: dict = {}
_lock = threading.Lock()


def boxes(b: bytes):
    i = 0
    while i + 8 <= len(b):
        size, typ = struct.unpack(">I4s", b[i:i + 8])
        if size == 1:
            size = struct.unpack(">Q", b[i + 8:i + 16])[0]
        elif size == 0:
            size = len(b) - i
        yield typ, b[i:i + size]
        i += size


def timescale(init: bytes) -> int:
    k = init.find(b"mdhd")
    if k < 0:
        return 1000
    version = init[k + 4]
    off = k + 8 + (16 if version == 1 else 8)
    return struct.unpack(">I", init[off:off + 4])[0]


def restamp(out: bytes, seq: int, start_units: int) -> bytes:
    """Keep only moof/mdat, number the fragment and set its decode time (tfdt)."""
    frags, first = [], None
    for typ, box in boxes(out):
        if typ not in (b"moof", b"mdat"):
            continue
        if typ == b"moof":
            box = bytearray(box)
            k = box.find(b"mfhd")
            if k > 0:
                box[k + 8:k + 12] = struct.pack(">I", seq)
            k = box.find(b"tfdt")
            if k > 0:
                version = box[k + 4]
                fmt, width = (">Q", 8) if version == 1 else (">I", 4)
                old = struct.unpack(fmt, box[k + 8:k + 8 + width])[0]
                first = old if first is None else first
                box[k + 8:k + 8 + width] = struct.pack(fmt, start_units + (old - first))
            box = bytes(box)
        frags.append(box)
    if not frags:
        raise RuntimeError("repackaging produced no audio")
    return b"".join(frags)


def _remux(data: bytes, ss: float | None = None, to: float | None = None) -> bytes:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-map", "0:a:0", "-c", "copy"]
    if ss is not None:
        cmd += ["-ss", f"{ss:.3f}"]
    if to is not None:
        cmd += ["-to", f"{to:.3f}"]
    cmd += ["-f", "mp4", "-frag_duration", "1000000000",
            "-movflags", "+empty_moov+default_base_moof+skip_trailer", "pipe:1"]
    p = subprocess.run(cmd, input=data, capture_output=True, timeout=60)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError("audio repackaging failed: " + p.stderr.decode(errors="replace").strip()[:200])
    return p.stdout


def _chunk(url, headers, n):
    init_len, segs = dash.index(url, headers)
    off, size, _ = segs[n]
    return dash._fetch(url, headers, 0, init_len - 1) + dash._fetch(url, headers, off, off + size - 1)


def init_segment(url: str, headers: dict) -> bytes:
    with _lock:
        hit = _init_cache.get(url)
    if hit:
        return hit
    out = _remux(_chunk(url, headers, 0))
    init = b"".join(box for typ, box in boxes(out) if typ in (b"ftyp", b"moov"))
    with _lock:
        _init_cache[url] = init
    return init


def segment(url: str, headers: dict, n: int, piece: int, start_ms: int | None, end_ms: int | None) -> bytes:
    """Audio chunk n (or the part from start_ms to end_ms within it), restamped."""
    _, segs = dash.index(url, headers)
    chunk_start = sum(s[2] for s in segs[:n])
    ss = start_ms / 1000 if start_ms else None
    to = end_ms / 1000 if end_ms is not None else None
    out = _remux(_chunk(url, headers, n), ss, to)
    ts = timescale(init_segment(url, headers))
    start = chunk_start + (start_ms or 0) / 1000
    return restamp(out, n * 4 + piece + 1, round(start * ts))


def _keep(a0: float, a1: float, windows) -> list[tuple[float, float]]:
    """Parts of [a0, a1] outside every cut window."""
    parts = [(a0, a1)]
    for w0, w1 in windows:
        nxt = []
        for p0, p1 in parts:
            if w1 <= p0 or w0 >= p1:
                nxt.append((p0, p1))
                continue
            if w0 > p0:
                nxt.append((p0, w0))
            if w1 < p1:
                nxt.append((w1, p1))
        parts = nxt
    return [(p0, p1) for p0, p1 in parts if p1 - p0 >= 0.05]


def playlist(lid: str, url: str, headers: dict, windows) -> tuple[str, float]:
    """Audio playlist with the cut windows removed exactly. Returns (text, seconds removed)."""
    _, segs = dash.index(url, headers)
    base = f"{config.PUBLIC_URL}/aud/{lid}"
    target = max(1, int(max(s[2] for s in segs) + 0.999))
    out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-PLAYLIST-TYPE:VOD",
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-INDEPENDENT-SEGMENTS", f'#EXT-X-MAP:URI="{base}/init.mp4"']
    t = removed = 0.0
    gap = False  # True once time has been removed since the last piece we emitted
    for n, (_, _, d) in enumerate(segs):
        a0, a1 = t, t + d
        t = a1
        parts = _keep(a0, a1, windows)
        removed += d - sum(p1 - p0 for p0, p1 in parts)
        if not parts:
            gap = True
            continue
        for i, (p0, p1) in enumerate(parts):
            if p0 - a0 > 0.001:
                gap = True  # a cut ends inside this chunk
            if gap:
                out.append("#EXT-X-DISCONTINUITY")
                gap = False
            if abs(p0 - a0) <= 0.001 and abs(p1 - a1) <= 0.001:
                name = f"{n}.m4a"
            else:
                s_ms = round((p0 - a0) * 1000)
                e_ms = "" if abs(p1 - a1) <= 0.001 else str(round((p1 - a0) * 1000))
                name = f"{n}_{i}_{s_ms}_{e_ms}.m4a"
            out += [f"#EXTINF:{p1 - p0:.3f},", f"{base}/{name}"]
            if a1 - p1 > 0.001:
                gap = True  # a cut starts inside this chunk
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", removed

