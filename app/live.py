"""Live streams for players that only understand finished videos (Infuse).

A live HLS playlist is a short window that keeps moving. Infuse doesn't support those, so it
gets a normal-looking, hours-long playlist instead whose chunks are numbered in advance. A
Recorder watches the real playlist and notes which chunk is which number; asking for a chunk
that hasn't aired yet simply waits until it has. Nothing is stored except chunk addresses.

Twitch splices ads in with their own clock. Each chunk is passed through ffmpeg (copy, no
re-encoding) to put it on one continuous timeline, so ads and stream follow each other.
"""
import logging
import math
import re
import secrets
import subprocess
import threading
import time
from urllib.parse import urljoin, urlparse

import httpx

from . import config, proxy

log = logging.getLogger("live")
IDLE_SECONDS = 600        # keep following this long after the last request (pausing)
HOURS = 12                # how long the pretend video is
_recorders: dict = {}
_lock = threading.Lock()


class Gone(Exception):
    """The chunk will never exist: stream over, or skipped too far ahead."""


def parse(text: str, base: str) -> tuple[int, list, bool]:
    """(first sequence number, [(url, seconds, starts_new_clock, header url or None)], ended)"""
    seq, dur, disc, init, segs = 0, 2.0, False, None, []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXTINF:"):
            dur = float(re.match(r"#EXTINF:([\d.]+)", line).group(1))
        elif line == "#EXT-X-DISCONTINUITY":
            disc = True
        elif line.startswith("#EXT-X-MAP:"):  # MP4 chunks can't be read without this header
            init = urljoin(base, re.search(r'URI="([^"]+)"', line).group(1))
        elif line and not line.startswith("#"):
            url = urljoin(base, line)
            segs.append((url, dur, disc, None if urlparse(url).path.endswith(".ts") else init))
            disc = False
    return seq, segs, "#EXT-X-ENDLIST" in text


class Recorder:
    def __init__(self, label: str, url: str, headers: dict):
        self.id, self.label, self.url = secrets.token_hex(8), label, url
        self.headers = proxy.clean_headers(headers)
        self.http = httpx.Client(headers=self.headers, timeout=15, follow_redirects=True)
        self.segs: list = []       # (url, start on our timeline, index of the chunk its clock starts at, header url)
        self.clock = 0.0
        self.target = 2.0
        self.next_seq = None
        self.ended = False
        self.used = time.time()
        self.cond = threading.Condition()
        self.first_pts: dict = {}
        self.inits: dict = {}      # header url -> bytes
        self.pts_lock = threading.Lock()
        self._poll()               # raises if the stream can't be read
        if not self.segs:
            raise RuntimeError("the live playlist is empty")
        if self.ended:
            raise RuntimeError("that stream session is over")
        threading.Thread(target=self._run, daemon=True).start()

    def _poll(self):
        r = self.http.get(self.url)
        r.raise_for_status()
        seq, segs, ended = parse(r.text, str(r.url))
        with self.cond:
            for i, (url, dur, disc, init) in enumerate(segs):
                if self.next_seq is not None and seq + i < self.next_seq:
                    continue
                gap = self.next_seq is not None and seq + i > self.next_seq  # we missed some
                n = len(self.segs)
                run = n if disc or gap or not n or init != self.segs[-1][3] else self.segs[-1][2]
                self.segs.append((url, self.clock, run, init))
                self.clock += dur
                self.target = max(self.target, dur) if n < 10 else self.target
                self.next_seq = seq + i + 1
            self.ended = self.ended or ended
            self.cond.notify_all()

    def _run(self):
        failures = 0
        while not self.ended and time.time() - self.used < IDLE_SECONDS:
            time.sleep(min(2.0, self.target / 2))
            try:
                self._poll()
                failures = 0
            except Exception as e:
                failures += 1
                code = getattr(getattr(e, "response", None), "status_code", None)
                if failures >= (3 if code in (403, 404, 410) else 15):
                    log.info("live %s: stream is over (%s)", self.label, e)
                    break
        with self.cond:
            self.ended = True
            self.cond.notify_all()
        time.sleep(120)  # let the player finish what it has
        with _lock:
            _recorders.pop(self.id, None)
        self.http.close()

    def playlist(self) -> str:
        """Starts a few chunks behind live, for a buffer."""
        first = max(0, len(self.segs) - 6)
        step = self.clock / len(self.segs)
        name = f"{config.base()}/live/{self.id}"
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{math.ceil(max(self.target, step))}",
                 "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
        for n in range(first, first + int(HOURS * 3600 / step)):
            lines += [f"#EXTINF:{step:.3f},", f"{name}/{n}.ts"]
        return "\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n"

    def _fetch(self, n: int) -> bytes:
        """The chunk, with its header in front if it's an MP4 one."""
        url, _, _, init = self.segs[n]
        if init and init not in self.inits:
            self.inits[init] = self._get(init)
        return (self.inits[init] if init else b"") + self._get(url)

    def _get(self, url: str) -> bytes:
        for attempt in (0, 1, 2):
            try:
                r = self.http.get(url)
                r.raise_for_status()
                return r.content
            except httpx.HTTPError:
                if attempt == 2:
                    raise
                time.sleep(0.4)

    def _clock_start(self, run: int, data: bytes | None) -> float:
        """Timestamp the chunk at index `run` begins with, in its own clock."""
        with self.pts_lock:
            if run not in self.first_pts:
                p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0",
                                    "pipe:0"], input=data or self._fetch(run), capture_output=True, timeout=20)
                try:
                    self.first_pts[run] = float(p.stdout.decode().split()[0])
                except (IndexError, ValueError):
                    raise RuntimeError(f"unreadable chunk {urlparse(self.segs[run][0]).path[-30:]}: "
                                       f"{p.stderr.decode(errors='replace').strip()[-160:]}")
            return self.first_pts[run]

    def segment(self, n: int) -> bytes:
        self.used = time.time()
        with self.cond:
            if n > len(self.segs) + 30:
                raise Gone("not aired yet")
            self.cond.wait_for(lambda: len(self.segs) > n or self.ended, timeout=75)
            if len(self.segs) <= n:
                raise Gone("the stream has ended" if self.ended else "not aired yet")
            run = self.segs[n][2]
            run_start = self.segs[run][1]
        data = self._fetch(n)
        shift = 10 + run_start - self._clock_start(run, data if run == n else None)
        p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-copyts", "-i", "pipe:0",
                            "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-output_ts_offset", f"{shift:.6f}",
                            "-muxdelay", "0", "-muxpreload", "0", "-mpegts_flags", "+initial_discontinuity",
                            "-f", "mpegts", "pipe:1"], input=data, capture_output=True, timeout=30)
        if not p.stdout:
            raise RuntimeError(f"ffmpeg: {p.stderr.decode(errors='replace')[:200]}")
        return p.stdout


def start(label: str, url: str, headers: dict) -> Recorder:
    """The recorder following this stream address, started if needed."""
    with _lock:
        for r in _recorders.values():
            if r.url == url and not r.ended:
                r.used = time.time()
                return r
    r = Recorder(label, url, headers)
    with _lock:
        _recorders[r.id] = r
    return r


def get(rid: str) -> Recorder | None:
    with _lock:
        return _recorders.get(rid)
