"""SponsorBlock support: looks up community-submitted segments for a YouTube video
and removes them from the HLS playlist, so every player (Infuse included) skips them.

Uses SponsorBlock's privacy-preserving lookup: only the first 4 characters of the
video id's SHA-256 hash are sent, so the server never learns which video you watch.
"""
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


def cut_playlist(text: str, ranges) -> tuple[str, float]:
    """Drops media segments that are at least half inside a skip range.
    Cuts are accurate to roughly one segment (a few seconds)."""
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
            overlap = sum(max(0.0, min(end, b) - max(start, a)) for a, b in ranges)
            if dur > 0 and overlap >= dur / 2:
                removed += dur
                need_discontinuity = True
            else:
                if need_discontinuity:
                    out.append("#EXT-X-DISCONTINUITY")
                    need_discontinuity = False
                out.extend(block)
            block = None
    return "\n".join(out) + "\n", removed
