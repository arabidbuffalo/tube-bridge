"""Index reader for YouTube's VP9 (WebM) files.

HLS can't carry WebM, so for VP9 we read the WebM file's index (the Cues element at the
start of YouTube's DASH files: every cluster's position and start time); repack.py then
serves each cluster as an fMP4 fragment (`ffmpeg -c copy`, no re-encoding).
"""
import logging
import struct
import threading
import time

from . import config, dash

log = logging.getLogger("webm")

EBML, SEGMENT, SEEKHEAD, INFO, TRACKS, CUES, CLUSTER = (
    0x1A45DFA3, 0x18538067, 0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B, 0x1F43B675)
TIMECODE_SCALE, DURATION = 0x2AD7B1, 0x4489
CUE_POINT, CUE_TIME, CUE_TRACK_POSITIONS, CUE_CLUSTER_POSITION = 0xBB, 0xB3, 0xB7, 0xF1

_cache: dict = {}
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

