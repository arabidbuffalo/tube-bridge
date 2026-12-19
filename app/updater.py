"""Daily yt-dlp self-update (default midnight, container local time).

yt-dlp is loaded into this process, so a new version only takes effect after a
restart. When the update installs a newer version we wait for any running sync
to finish, then exit cleanly and Docker's restart policy brings us back up.
"""
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

from . import config, sync

log = logging.getLogger("updater")


def installed_version() -> str:
    # ask a fresh interpreter, so we see what's on disk rather than what's loaded
    r = subprocess.run([sys.executable, "-c", "import importlib.metadata as m; print(m.version('yt-dlp'))"],
                       capture_output=True, text=True, timeout=60)
    return r.stdout.strip() or "unknown"


def update() -> tuple[str, str]:
    old = installed_version()
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "-U", "yt-dlp[default]"],
                       capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
    return old, installed_version()


def _seconds_until(hhmm: str) -> float:
    h, m = (int(x) for x in hhmm.split(":"))
    now = datetime.now()
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def loop():
    when = config.YTDLP_UPDATE_TIME
    if not when:
        log.info("daily yt-dlp update disabled")
        return
    while True:
        time.sleep(_seconds_until(when))
        try:
            sync.note("Daily yt-dlp update: checking…")
            old, new = update()
        except Exception as e:
            sync.note(f"yt-dlp update failed: {e}")
            time.sleep(60)
            continue
        if old == new:
            sync.note(f"yt-dlp {new} is already the latest")
            time.sleep(60)
            continue
        sync.note(f"yt-dlp updated {old} → {new}; restarting to load it")
        sync._lock.acquire(timeout=1800)  # let a running sync finish first
        os.kill(os.getpid(), signal.SIGTERM)  # graceful shutdown; Docker restarts the container
        return
