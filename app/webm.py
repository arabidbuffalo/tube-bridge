"""YouTube VP9 (WebM) as HLS.

HLS can't carry WebM, so for VP9 we read the WebM file's index (the Cues element at the
start of YouTube's DASH files: every cluster's position and start time) and serve each
cluster as an fMP4 fragment, repackaged on request with `ffmpeg -c copy` (no re-encoding).
The init segment (ftyp+moov) comes from repackaging the first cluster.
"""
import logging
import struct
import subprocess
import threading
import time

from . import config, dash

log = logging.getLogger("webm")

EBML, SEGMENT, SEEKHEAD, INFO, TRACKS, CUES, CLUSTER = (
    0x1A45DFA3, 0x18538067, 0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B, 0x1F43B675)
TIMECODE_SCALE, DURATION = 0x2AD7B1, 0x4489
CUE_POINT, CUE_TIME, CUE_TRACK_POSITIONS, CUE_CLUSTER_POSITION = 0xBB, 0xB3, 0xB7, 0xF1

_cache: dict = {}
_init_cache: dict = {}
_lock = threading.Lock()


def _read_id(b: bytes, i: int):
    first = b[i]
    length = 1
    mask = 0x80
    while length <= 4 and not first & mask:
        mask >>= 1
        length += 1
    return int.from_bytes(b[i:i + length], "big"), i + length


def _read_size(b: bytes, i: int):
    first = b[i]
    length = 1
    mask = 0x80
    while length <= 8 and not first & mask:
        mask >>= 1
        length += 1
    value = first & (mask - 1)
    for k in range(1, length):
        value = (value << 8) | b[i + k]
    unknown = value == (1 << (7 * length)) - 1
    return (None if unknown else value), i + length


def _children(b: bytes, start: int, end: int):
    i = start
    while i < end and i < len(b):
        eid, j = _read_id(b, i)
        size, k = _read_size(b, j)
        yield eid, i, k, (k + size if size is not None else None)
        if size is None:
            return
        i = k + size


def _uint(b: bytes) -> int:
    return int.from_bytes(b, "big") if b else 0


def _float(b: bytes) -> float:
    return struct.unpack(">f", b)[0] if len(b) == 4 else struct.unpack(">d", b)[0]


def index(url: str, headers: dict):
    """Returns (init_len, [(offset, size, seconds)]) for a WebM file with front Cues."""
    now = time.time()
    with _lock:
        hit = _cache.get(url)
        if hit and hit[0] > now:
            return hit[1]
    data = dash._fetch(url, headers, 0, 131071)
    _, i = _read_id(data, 0)            # EBML header
    size, i = _read_size(data, i)
    i += size
    seg_id, j = _read_id(data, i)
    if seg_id != SEGMENT:
        raise RuntimeError("not a WebM file")
    _, seg_data = _read_size(data, j)
    timescale, duration, init_len, cues = 1_000_000, None, None, None
    for eid, start, body, end in _children(data, seg_data, 1 << 62):
        if eid == INFO:
            for cid, _, cb, ce in _children(data, body, end):
                if cid == TIMECODE_SCALE:
                    timescale = _uint(data[cb:ce])
                elif cid == DURATION:
                    duration = _float(data[cb:ce])
        elif eid == TRACKS:
            init_len = end
        elif eid == CUES:
            if end > len(data):
                data += dash._fetch(url, headers, len(data), end - 1)
            cues = (body, end)
        elif eid == CLUSTER:
            break
        if end is None or end > len(data) and eid != CUES:
            break
    if init_len is None or cues is None:
        raise RuntimeError("WebM file has no index at the start")
    points = {}
    for cid, _, cb, ce in _children(data, *cues):
        if cid != CUE_POINT:
            continue
        t = pos = None
        for pid, _, pb, pe in _children(data, cb, ce):
            if pid == CUE_TIME:
                t = _uint(data[pb:pe])
            elif pid == CUE_TRACK_POSITIONS:
                for qid, _, qb, qe in _children(data, pb, pe):
                    if qid == CUE_CLUSTER_POSITION:
                        pos = _uint(data[qb:qe])
        if t is not None and pos is not None:
            points.setdefault(seg_data + pos, t)
    if not points:
        raise RuntimeError("WebM index is empty")
    total = dash.content_length(url, headers)
    offsets = sorted(points)
    segs = []
    for n, off in enumerate(offsets):
        nxt = offsets[n + 1] if n + 1 < len(offsets) else total
        start_s = points[off] * timescale / 1e9
        if n + 1 < len(offsets):
            secs = points[offsets[n + 1]] * timescale / 1e9 - start_s
        else:
            secs = max(0.1, (duration or 0) * timescale / 1e9 - start_s) if duration else 5.0
        segs.append((off, nxt - off, secs))
    result = (init_len, segs)
    with _lock:
        _cache[url] = (now + config.STREAM_CACHE_SECONDS, result)
    return result


def _boxes(b: bytes):
    i = 0
    while i + 8 <= len(b):
        size, typ = struct.unpack(">I4s", b[i:i + 8])
        if size == 1:
            size = struct.unpack(">Q", b[i + 8:i + 16])[0]
        elif size == 0:
            size = len(b) - i
        yield typ, b[i:i + size]
        i += size


def _remux(webm_bytes: bytes) -> bytes:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "webm", "-i", "pipe:0",
           "-map", "0:v:0", "-c", "copy", "-copyts", "-video_track_timescale", "1000",
           "-f", "mp4", "-movflags", "+frag_keyframe+empty_moov+default_base_moof+skip_trailer", "pipe:1"]
    p = subprocess.run(cmd, input=webm_bytes, capture_output=True, timeout=60)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError("repackaging failed: " + p.stderr.decode(errors="replace").strip()[:200])
    return p.stdout


def _cluster(url, headers, n):
    init_len, segs = index(url, headers)
    off, size, _ = segs[n]
    head = dash._fetch(url, headers, 0, init_len - 1)
    body = dash._fetch(url, headers, off, off + size - 1)
    return head + body


def init_segment(url: str, headers: dict) -> bytes:
    with _lock:
        hit = _init_cache.get(url)
    if hit:
        return hit
    out = _remux(_cluster(url, headers, 0))
    init = b"".join(box for typ, box in _boxes(out) if typ in (b"ftyp", b"moov"))
    with _lock:
        _init_cache[url] = init
    return init


def _start_ms(url: str, headers: dict, n: int) -> int:
    _, segs = index(url, headers)
    return round(sum(s[2] for s in segs[:n]) * 1000)


def media_segment(url: str, headers: dict, n: int) -> bytes:
    """One cluster as fMP4 fragment(s), stamped with its real position in the video.
    ffmpeg restarts the clock at 0 for every chunk it repackages, so the decode time
    (tfdt, in the 1000/s timescale we ask for) and fragment numbers are rewritten here."""
    out = _remux(_cluster(url, headers, n))
    start = _start_ms(url, headers, n)
    frags, first_tfdt = [], None
    for typ, box in _boxes(out):
        if typ not in (b"moof", b"mdat"):
            continue
        if typ == b"moof":
            box = bytearray(box)
            k = box.find(b"mfhd")
            if k > 0:
                box[k + 8:k + 12] = struct.pack(">I", n + 1)
            k = box.find(b"tfdt")
            if k > 0:
                version = box[k + 4]
                fmt, width = (">Q", 8) if version == 1 else (">I", 4)
                old = struct.unpack(fmt, box[k + 8:k + 8 + width])[0]
                if first_tfdt is None:
                    first_tfdt = old
                new = start + (old - first_tfdt)
                if version == 0 and new >= 1 << 32:
                    raise RuntimeError("timestamp overflow")
                box[k + 8:k + 8 + width] = struct.pack(fmt, new)
            box = bytes(box)
        frags.append(box)
    if not frags:
        raise RuntimeError("repackaging produced no video")
    return b"".join(frags)


def media_playlist(lid: str, url: str, headers: dict) -> str:
    _, segs = index(url, headers)
    base = f"{config.PUBLIC_URL}/vp9/{lid}"
    target = max(1, int(max(s[2] for s in segs) + 0.999))
    out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-PLAYLIST-TYPE:VOD",
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-INDEPENDENT-SEGMENTS", f'#EXT-X-MAP:URI="{base}/init.mp4"']
    for n, (_, _, secs) in enumerate(segs):
        out += [f"#EXTINF:{secs:.3f},", f"{base}/{n}.mp4"]
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"
