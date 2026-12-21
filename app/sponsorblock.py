"""SponsorBlock support: looks up community-submitted segments for a YouTube video
and removes them from the HLS playlist, so every player (Infuse included) skips them.

Uses SponsorBlock's privacy-preserving lookup: only the first 4 characters of the
video id's SHA-256 hash are sent, so the server never learns which video you watch.
"""
import bisect
import hashlib
import json
import logging

import httpx

from . import config

log = logging.getLogger("sponsorblock")


def skip_ranges(video_id: str) -> list[tuple[float, float]]:
    cats = config.SPONSORBLOCK_CATEGORIES
    if not cats:
        return []
    prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]
    try:
        r = httpx.get(f"{config.SPONSORBLOCK_API}/api/skipSegments/{prefix}",
                      params={"categories": json.dumps(cats), "actionTypes": json.dumps(["skip"])},
                      headers={"User-Agent": config.USER_AGENT}, timeout=5)
        if r.status_code == 404:
            return []
        r.raise_for_status()
        segs = next((v.get("segments") or [] for v in r.json() if v.get("videoID") == video_id), [])
    except Exception as e:  # never block playback on SponsorBlock
        log.warning("lookup for %s failed: %s", video_id, e)
        return []
    ranges = sorted((float(s["segment"][0]), float(s["segment"][1])) for s in segs
                    if s.get("actionType", "skip") == "skip" and s.get("category") in cats
                    and float(s["segment"][1]) > float(s["segment"][0]))
    merged: list[tuple[float, float]] = []
    for a, b in ranges:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def total(ranges) -> float:
    """Seconds covered by (already merged) ranges."""
    return sum(max(0.0, b - a) for a, b in ranges or [])


def _bounds(durations) -> list[float]:
    t, out = 0.0, [0.0]
    for d in durations:
        t += d
        out.append(t)
    return out


def align(ranges, tracks, tol: float = 0.3):
    """Snap skip ranges to times where every track (e.g. video and audio) has a chunk
    boundary, so all tracks lose exactly the same stretch and stay in sync.
    `tracks` is a list of chunk-duration lists."""
    if not ranges or not tracks:
        return ranges
    bounds = [_bounds(t) for t in tracks if t]
    if not bounds:
        return ranges

    def gap(b, x):
        i = bisect.bisect_left(b, x)
        return min((abs(b[j] - x) for j in (i - 1, i) if 0 <= j < len(b)), default=1e9)

    coarse = max(bounds, key=lambda b: b[-1] / max(1, len(b) - 1))  # longest chunks
    common = [c for c in coarse if all(gap(b, c) <= tol for b in bounds)]
    if len(common) < 2:
        return []
    windows = []
    for a, b in ranges:
        start = min(common, key=lambda c: abs(c - a))
        end = min(common, key=lambda c: abs(c - b))
        if end - start > 0.5:
            windows.append((start, end))
    merged = []
    for a, b in sorted(windows):
        if merged and a <= merged[-1][1] + tol:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def video_windows(ranges, durations) -> list[tuple[float, float]]:
    """Cut windows on the video's own chunk boundaries: chunks at least half inside a skip
    range are cut, merged into contiguous windows. Audio is then trimmed to match exactly."""
    if not ranges or not durations:
        return []
    bounds = _bounds(durations)
    windows = []
    for i, d in enumerate(durations):
        start, end = bounds[i], bounds[i + 1]
        overlap = sum(max(0.0, min(end, b) - max(start, a)) for a, b in ranges)
        if d > 0 and overlap >= d / 2:
            if windows and abs(windows[-1][1] - start) < 1e-6:
                windows[-1] = (windows[-1][0], end)
            else:
                windows.append((start, end))
    return windows


def cut_playlist(text: str, ranges, exact: bool = False, tol: float = 0.3) -> tuple[str, float]:
    """Drops media segments inside skip ranges.
    Default: segments at least half inside a range (accurate to about one segment).
    exact=True: only segments wholly inside a range (use with align(), so every track of
    a stream cuts the same stretch)."""
    if not ranges or "#EXTINF" not in text:
        return text, 0.0
    out, block = [], None
    t = removed = dur = 0.0
    need_discontinuity = False
    for line in text.splitlines():
        s = line.strip()
        if block is None:
            if s.startswith("#EXTINF:"):
                try:
                    dur = float(s[8:].split(",")[0])
                except ValueError:
                    dur = 0.0
                block = [line]
            else:
                out.append(line)
            continue
        block.append(line)
        if s and not s.startswith("#"):  # the segment URI closes the block
            start, end = t, t + dur
            t = end
            if exact:
                drop = dur > 0 and any(start >= a - tol and end <= b + tol for a, b in ranges)
            else:
                overlap = sum(max(0.0, min(end, b) - max(start, a)) for a, b in ranges)
                drop = dur > 0 and overlap >= dur / 2
            if drop:
                removed += dur
                need_discontinuity = True
            else:
                if need_discontinuity:
                    out.append("#EXT-X-DISCONTINUITY")
                    need_discontinuity = False
                out.extend(block)
            block = None
    return "\n".join(out) + "\n", removed
