"""Repackaged YouTube streams with one continuous timeline.

Video (fMP4 or WebM/VP9) and audio chunks are repackaged with `ffmpeg -c copy` (no
re-encoding) and stamped with their position in the *cut* video: everything after a
SponsorBlock cut is shifted back by the time removed before it. Players therefore see an
ordinary, shorter video with no jumps, so seeking and rewinding behave normally.

Video is cut on its own chunk boundaries (it can only start at a keyframe); audio is
trimmed to the same instants (AAC frames are ~21 ms, so that's the precision).
"""
import struct
import subprocess
import threading

from . import config, dash

_init_cache: dict = {}
_lock = threading.Lock()


# ---------------------------------------------------------------- MP4 helpers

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
    """Keep only moof/mdat, number the fragments and set their decode time (tfdt)."""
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
                new = start_units + (old - first)
                if version == 0 and new >= 1 << 32:
                    raise RuntimeError("timestamp overflow")
                box[k + 8:k + 8 + width] = struct.pack(fmt, new)
            box = bytes(box)
        frags.append(box)
    if not frags:
        raise RuntimeError("repackaging produced no media")
    return b"".join(frags)


# ---------------------------------------------------------------- sources

def _index(url, headers, src):
    if src == "webm":
        from . import webm
        return webm.index(url, headers)
    return dash.index(url, headers)


def _chunk(url, headers, src, n) -> bytes:
    init_len, segs = _index(url, headers, src)
    off, size, _ = segs[n]
    return dash._fetch(url, headers, 0, init_len - 1) + dash._fetch(url, headers, off, off + size - 1)


def _remux(data: bytes, kind: str, src: str, ss: float | None = None, to: float | None = None) -> bytes:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if src == "webm":
        cmd += ["-f", "webm"]
    cmd += ["-i", "pipe:0", "-map", "0:a:0" if kind == "a" else "0:v:0", "-c", "copy"]
    if ss is not None:
        cmd += ["-ss", f"{ss:.3f}"]
    if to is not None:
        cmd += ["-to", f"{to:.3f}"]
    if kind == "a":  # one fragment per chunk (every audio frame is a keyframe)
        cmd += ["-frag_duration", "1000000000", "-movflags", "+empty_moov+default_base_moof+skip_trailer"]
    else:
        cmd += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof+skip_trailer"]
    cmd += ["-f", "mp4", "pipe:1"]
    p = subprocess.run(cmd, input=data, capture_output=True, timeout=90)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError("repackaging failed: " + p.stderr.decode(errors="replace").strip()[:200])
    return p.stdout


def init_segment(url: str, headers: dict, kind: str, src: str = "mp4") -> bytes:
    key = (url, kind)
    with _lock:
        hit = _init_cache.get(key)
    if hit:
        return hit
    out = _remux(_chunk(url, headers, src, 0), kind, src)
    init = b"".join(box for typ, box in boxes(out) if typ in (b"ftyp", b"moov"))
    with _lock:
        _init_cache[key] = init
    return init


# ---------------------------------------------------------------- timeline

def removed_before(t: float, windows) -> float:
    return sum(min(w1, t) - w0 for w0, w1 in windows or [] if w0 < t)


def _starts(segs) -> list[float]:
    t, out = 0.0, []
    for _, _, d in segs:
        out.append(t)
        t += d
    return out


def _inside(a0, a1, windows, tol=0.01) -> bool:
    return any(a0 >= w0 - tol and a1 <= w1 + tol for w0, w1 in windows or [])


def _header(target: int, init_url: str) -> list[str]:
    return ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-INDEPENDENT-SEGMENTS", f'#EXT-X-MAP:URI="{init_url}"']


# ---------------------------------------------------------------- video

def video_playlist(lid: str, url: str, headers: dict, src: str, windows) -> tuple[str, float]:
    _, segs = _index(url, headers, src)
    base = f"{config.PUBLIC_URL}/vid/{lid}"
    target = max(1, int(max(s[2] for s in segs) + 0.999))
    out, removed = _header(target, f"{base}/init.mp4"), 0.0
    for n, (start, (_, _, d)) in enumerate(zip(_starts(segs), segs)):
        if _inside(start, start + d, windows):
            removed += d
            continue
        out += [f"#EXTINF:{d:.3f},", f"{base}/{n}.mp4"]
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", removed


def video_segment(url: str, headers: dict, src: str, n: int, windows) -> bytes:
    _, segs = _index(url, headers, src)
    start = _starts(segs)[n]
    ts = timescale(init_segment(url, headers, "v", src))
    out = _remux(_chunk(url, headers, src, n), "v", src)
    return restamp(out, n + 1, round((start - removed_before(start, windows)) * ts))


# ---------------------------------------------------------------- audio

def _keep(a0: float, a1: float, windows) -> list[tuple[float, float]]:
    """Parts of [a0, a1] outside every cut window."""
    parts = [(a0, a1)]
    for w0, w1 in windows or []:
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


def audio_playlist(lid: str, url: str, headers: dict, windows) -> tuple[str, float]:
    """Audio with the cut windows removed exactly, as one continuous timeline."""
    _, segs = dash.index(url, headers)
    base = f"{config.PUBLIC_URL}/aud/{lid}"
    target = max(1, int(max(s[2] for s in segs) + 0.999))
    out, removed = _header(target, f"{base}/init.mp4"), 0.0
    for n, (a0, (_, _, d)) in enumerate(zip(_starts(segs), segs)):
        a1 = a0 + d
        parts = _keep(a0, a1, windows)
        removed += d - sum(p1 - p0 for p0, p1 in parts)
        for i, (p0, p1) in enumerate(parts):
            if abs(p0 - a0) <= 0.001 and abs(p1 - a1) <= 0.001:
                name = f"{n}.m4a"
            else:
                e_ms = "" if abs(p1 - a1) <= 0.001 else str(round((p1 - a0) * 1000))
                name = f"{n}_{i}_{round((p0 - a0) * 1000)}_{e_ms}.m4a"
            out += [f"#EXTINF:{p1 - p0:.3f},", f"{base}/{name}"]
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", removed


def audio_segment(url: str, headers: dict, n: int, piece: int, start_ms: int | None, end_ms: int | None,
                  windows) -> bytes:
    """Audio chunk n (or the part from start_ms to end_ms within it), on the cut timeline."""
    _, segs = dash.index(url, headers)
    chunk_start = _starts(segs)[n]
    ss = start_ms / 1000 if start_ms else None
    to = end_ms / 1000 if end_ms is not None else None
    out = _remux(_chunk(url, headers, "mp4", n), "a", "mp4", ss, to)
    ts = timescale(init_segment(url, headers, "a"))
    start = chunk_start + (start_ms or 0) / 1000
    return restamp(out, n * 4 + piece + 1, round((start - removed_before(start, windows)) * ts))
