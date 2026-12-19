import logging
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urljoin

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel

from . import config, db, library, proxy, sponsorblock, sync, updater
from . import floatplane as fp
from . import youtube as yt

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bridge")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per video chunk is too noisy


class _QuietRelay(logging.Filter):
    """Hide access-log lines for relayed chunks and the UI's status polling."""
    def filter(self, record):
        msg = record.getMessage()
        return not any(x in msg for x in ('"GET /seg?', '"HEAD /seg?', '"GET /hls?', '"GET /api/state', '"GET /health'))


logging.getLogger("uvicorn.access").addFilter(_QuietRelay())


@asynccontextmanager
async def lifespan(app):
    db.init()
    config.reset_generated_cookies()
    if not config.FLOATPLANE_SAILS_SID:
        db.set_setting("fp_user", "")
    threading.Thread(target=sync.scheduler_loop, daemon=True).start()
    threading.Thread(target=updater.loop, daemon=True).start()
    yield


app = FastAPI(title="tube-bridge", lifespan=lifespan)
STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------------------------------------------------------- web UI / API

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/state")
def state():
    subs = [dict(r) for r in db.q(
        "SELECT s.id, s.url, s.name, s.avatar, s.last_sync, s.last_error, "
        "(SELECT COUNT(*) FROM items i WHERE i.source='yt' AND i.grp=CAST(s.id AS TEXT) AND i.path!='') AS count "
        "FROM subs s ORDER BY s.name COLLATE NOCASE")]
    fp_shows = [dict(r) for r in db.q(
        "SELECT grp AS name, COUNT(*) AS count FROM items WHERE source='fp' AND path!='' "
        "GROUP BY grp ORDER BY grp COLLATE NOCASE")]
    return {
        "public_url": config.PUBLIC_URL,
        "subs": subs,
        "floatplane": {"configured": bool(config.FLOATPLANE_SAILS_SID), "user": db.get_setting("fp_user"),
                       "error": db.get_setting("fp_error"), "shows": fp_shows},
        "youtube_cookies": config.youtube_cookie_mode(),
        "settings": {"max_height": config.MAX_HEIGHT, "backfill": config.BACKFILL,
                     "interval": config.SYNC_INTERVAL_MINUTES, "ytdlp": yt.yt_dlp.version.__version__,
                     "ytdlp_update": config.YTDLP_UPDATE_TIME,
                     "sponsorblock": config.SPONSORBLOCK_CATEGORIES},
        "sync": {"running": sync.status["running"], "last_run": sync.status["last_run"],
                 "log": list(sync.status["log"])[-60:]},
        "jellyfin": bool(config.JELLYFIN_URL and config.JELLYFIN_API_KEY),
    }


class SubIn(BaseModel):
    url: str


@app.post("/api/subs")
def add_sub(body: SubIn):
    url = yt.normalize(body.url)
    try:
        info = yt.channel_info(url)
    except Exception as e:
        raise HTTPException(400, f"Couldn't read that channel: {e}")
    try:
        db.q("INSERT INTO subs(url,name,channel_id,description,avatar,banner) VALUES(?,?,?,?,?,?)",
             (url, info["name"], info["channel_id"], info["description"], info["avatar"], info["banner"]))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "You're already subscribed to that")
    sync.start_background()
    return {"ok": True, "name": info["name"]}


@app.delete("/api/subs/{sub_id}")
def delete_sub(sub_id: int, purge: bool = True):
    rows = db.q("SELECT name FROM subs WHERE id=?", (sub_id,))
    if not rows:
        raise HTTPException(404, "Not found")
    db.q("DELETE FROM subs WHERE id=?", (sub_id,))
    if purge:
        shutil.rmtree(config.LIBRARY_DIR / "youtube" / library.safe(rows[0]["name"]), ignore_errors=True)
        db.q("DELETE FROM items WHERE source='yt' AND grp=?", (str(sub_id),))
        threading.Thread(target=sync.refresh_jellyfin, daemon=True).start()
    return {"ok": True}


@app.post("/api/sync")
def sync_now():
    started = not sync.status["running"]
    if started:
        sync.start_background()
    return {"started": started}


# ---------------------------------------------------------------- playback

_cache: dict = {}
_cache_lock = threading.Lock()


def _cached(key, fn, refresh=False):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now and not refresh:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now + config.STREAM_CACHE_SECONDS, val)
    return val


_URI_ATTR = re.compile(r'URI="([^"]+)"')


def _rewrite(text: str, base: str, headers: dict) -> str:
    """Make every URI absolute and, when PROXY_SEGMENTS is on, route it back through us."""
    def fix(uri):
        absolute = urljoin(base, uri)
        return proxy.link(absolute, headers) if config.PROXY_SEGMENTS else absolute

    out = []
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(fix(s))
        elif s.startswith("#") and 'URI="' in s:
            out.append(_URI_ATTR.sub(lambda m: f'URI="{fix(m.group(1))}"', s))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def _playlist(url, headers=None, cookies=None, skip=None, label="") -> str:
    """Fetch an HLS playlist, rewrite its URIs, and cut SponsorBlock segments."""
    h = proxy.clean_headers(headers)
    r = httpx.get(url, headers=h, cookies=cookies, timeout=20, follow_redirects=True)
    r.raise_for_status()
    text = _rewrite(r.text, str(r.url), h)
    if skip:
        text, removed = sponsorblock.cut_playlist(text, skip)
        if removed:
            log.info("SponsorBlock: cut %.0fs from %s", removed, label)
    return text


def _mux(r):
    ua = (r.get("headers") or {}).get("User-Agent", config.USER_AGENT)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-user_agent", ua, "-i", r["video"], "-user_agent", ua, "-i", r["audio"],
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-f", "mpegts", "pipe:1"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while chunk := p.stdout.read(256 * 1024):
            yield chunk
    finally:
        p.kill()
        p.wait()


def _serve(key, resolver, request: Request):
    for attempt in (0, 1):
        try:
            r = _cached(key, resolver, refresh=attempt == 1)
        except Exception as e:
            log.warning("resolve %s failed: %s", key, e)
            raise HTTPException(502, f"Could not resolve stream: {e}")
        if r["kind"] == "hls":
            try:
                text = _playlist(r["url"], r.get("headers"), r.get("cookies"), r.get("skip"), label=str(key[1]))
            except httpx.HTTPError as e:
                if attempt == 0:
                    continue  # link probably expired, resolve again
                raise HTTPException(502, f"Upstream playlist failed: {e}")
            if request.method == "GET":
                log.info("play %s: HLS playlist sent (%s)", key[1],
                         "chunks relayed" if config.PROXY_SEGMENTS else "direct chunks")
            return Response(text if request.method == "GET" else b"",
                            media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
        if r["kind"] == "direct":
            return RedirectResponse(r["url"], status_code=302)
        if r["kind"] == "mux":
            if request.method == "HEAD":
                return Response(b"", media_type="video/mp2t")
            return StreamingResponse(_mux(r), media_type="video/mp2t")
    raise HTTPException(502, "Could not play")


@app.api_route("/play/yt/{vid}", methods=["GET", "HEAD"])
def play_youtube(vid: str, request: Request):
    if not re.fullmatch(r"[\w-]{11}", vid):
        raise HTTPException(400, "bad id")
    max_h = config.MAX_HEIGHT

    def resolve():
        r = yt.resolve_stream(vid, max_h)
        if r["kind"] == "hls":
            r["skip"] = sponsorblock.skip_ranges(vid)
        return r

    return _serve(("yt", vid), resolve, request)


@app.api_route("/play/fp/{vid}", methods=["GET", "HEAD"])
def play_floatplane(vid: str, request: Request):
    if not re.fullmatch(r"[\w-]{4,64}", vid):
        raise HTTPException(400, "bad id")
    sid = config.FLOATPLANE_SAILS_SID
    if not sid:
        raise HTTPException(401, "FLOATPLANE_SAILS_SID is not set")
    max_h = config.MAX_HEIGHT

    def resolve():
        return {"kind": "hls", "url": fp.Client(sid).stream_url(vid, max_h), "cookies": {"sails.sid": sid}}

    return _serve(("fp", vid), resolve, request)


@app.api_route("/seg", methods=["GET", "HEAD"])
async def relay_segment(p: str, s: str, request: Request):
    return await proxy.relay_segment(p, s, request)


@app.api_route("/hls", methods=["GET", "HEAD"])
def relay_playlist(p: str, s: str, request: Request):
    d = proxy.decode(p, s)
    try:
        r = httpx.get(d["u"], headers=d.get("h") or {}, timeout=20, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Upstream playlist failed: {e}")
    text = _rewrite(r.text, str(r.url), d.get("h") or {})
    return Response(text if request.method == "GET" else b"",
                    media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@app.get("/health")
def health():
    return {"ok": True}
