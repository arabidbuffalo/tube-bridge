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
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel

from . import config, dash, db, debug, library, proxy, repack, sponsorblock, sync, updater
from . import floatplane as fp
from . import patreon as pt
from . import youtube as yt

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bridge")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per video chunk is too noisy


class _QuietRelay(logging.Filter):
    """Hide successful access-log lines for relayed chunks and the UI's status polling (errors still show)."""
    def filter(self, record):
        msg = record.getMessage()
        noisy = any(x in msg for x in ('/seg', '/hls', '/dash', '/vp9', '/vid', '/aud', '"GET /api/state', '"GET /health'))
        ok = any(x in msg for x in ('" 200', '" 206', '" 304'))
        return not (noisy and ok)


logging.getLogger("uvicorn.access").addFilter(_QuietRelay())


@asynccontextmanager
async def lifespan(app):
    db.init()
    config.reset_generated_cookies()
    if not config.FLOATPLANE_SAILS_SID:
        db.set_setting("fp_user", "")
    def fix_library():
        links = library.update_stream_links(config.LIBRARY_DIR, config.STRM_BASE)
        if links:
            sync.note(f"Updated {links} stream link(s) to {'the remote address' if config.REMOTE_URL else 'the local address'}")
        changed = library.renumber_all(config.LIBRARY_DIR)
        if changed:
            sync.note(f"Fixed episode numbers in {changed} file(s)")
        if links or changed:
            sync.refresh_jellyfin()
    threading.Thread(target=fix_library, daemon=True).start()
    threading.Thread(target=sync.scheduler_loop, daemon=True).start()
    threading.Thread(target=updater.loop, daemon=True).start()
    yield


app = FastAPI(title="tube-bridge", lifespan=lifespan)
STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")
# Browser players (Jellyfin's web client uses hls.js) fetch our playlists and chunks
# from the Jellyfin page's origin, which browsers only allow with CORS headers.
_trace_file = None


def _trace_log():
    """With LOG_RELAY on, everything tube-bridge logs also goes to /config/trace.log
    (reachable over your file share), restarted fresh on each container start."""
    global _trace_file
    if _trace_file is None and config.LOG_RELAY:
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _trace_file = logging.FileHandler(config.CONFIG_DIR / "trace.log", mode="w", encoding="utf-8")
        _trace_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(_trace_file)
        logging.getLogger("uvicorn.access").addHandler(_trace_file)


_trace_log()


@app.middleware("http")
async def _trace(request: Request, call_next):
    if not config.LOG_RELAY or not request.url.path.startswith(("/play", "/seg", "/hls", "/dash", "/vp9", "/vid", "/aud")):
        return await call_next(request)
    started = time.time()
    try:
        response = await call_next(request)
    except Exception as e:
        log.warning("TRACE %s %s -> crashed: %s", request.method, request.url.path[:60], e)
        raise
    log.info("TRACE %s %s %s | range=%s | %s %s %s | %.1fs | %s",
             request.client.host if request.client else "?", request.method, request.url.path[:60],
             request.headers.get("range", "-"), response.status_code,
             response.headers.get("content-type", "-"), response.headers.get("content-length", "-"),
             time.time() - started, request.headers.get("user-agent", "-")[:60])
    return response


PLAYBACK = ("/play/", "/seg/", "/hls/", "/dash/", "/vid/", "/vp9/", "/aud/")
_home_ip = {"ip": None, "at": 0.0}


def _public_ip():
    """This server's public IPv4 address (cached), to recognise requests from home."""
    if time.time() - _home_ip["at"] > 600:
        try:
            _home_ip["ip"] = httpx.get("https://api.ipify.org", timeout=5).text.strip()
        except Exception:
            pass
        _home_ip["at"] = time.time()
    return _home_ip["ip"]


def _client_ip(request: Request) -> str:
    """The viewer's real address as reported by the tunnel/proxy ('' if it didn't say).
    The connection itself always comes from the proxy, so it can't be used."""
    return (request.headers.get("cf-connecting-ip")
            or (request.headers.get("x-real-ip") or "").strip()
            or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip())


@app.middleware("http")
async def _remote_access(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if not config.REMOTE_HOST or host != config.REMOTE_HOST:
        return await call_next(request)
    prefix = f"/k/{config.REMOTE_KEY}"
    path = request.scope["path"]
    inner = path[len(prefix):] if path.startswith(prefix + "/") else ""
    if not inner.startswith(PLAYBACK):  # no key, or not a playback address: nothing to see
        return Response("Not found", status_code=404)
    if inner.startswith("/play/") and config.LAN_SHORTCUT:
        ip = _client_ip(request)
        home = await run_in_threadpool(_public_ip)
        # only when the proxy says the viewer is on our own internet connection
        if ip and home and ip == home:
            log.info("remote play from home (%s): sending to the local address", ip)
            q = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"{config.PUBLIC_URL}{inner}{q}", status_code=302)
        log.info("remote play from %s (home is %s): streaming through %s", ip or "unknown", home or "unknown",
                 config.REMOTE_URL)
    request.scope["path"] = inner
    request.scope["raw_path"] = inner.encode()
    token = config._base.set(config.REMOTE_BASE)
    try:
        return await call_next(request)
    finally:
        config._base.reset(token)


app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "HEAD", "OPTIONS"],
                   allow_headers=["*"], expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"])


# ---------------------------------------------------------------- web UI / API

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/state")
def state():
    subs = [dict(r) for r in db.q(
        "SELECT s.id, s.url, s.name, s.avatar, s.last_sync, s.last_error, s.max_height, "
        "(SELECT COUNT(*) FROM items i WHERE i.source='yt' AND i.grp=CAST(s.id AS TEXT) AND i.path LIKE '%.strm') AS count "
        "FROM subs s ORDER BY s.name COLLATE NOCASE")]
    fp_shows = [dict(r) for r in db.q(
        "SELECT grp AS name, COUNT(*) AS count FROM items WHERE source='fp' AND path LIKE '%.strm' "
        "GROUP BY grp ORDER BY grp COLLATE NOCASE")]
    return {
        "public_url": config.PUBLIC_URL,
        "remote_url": config.REMOTE_URL,
        "subs": subs,
        "floatplane": {"configured": bool(config.FLOATPLANE_SAILS_SID), "user": db.get_setting("fp_user"),
                       "error": db.get_setting("fp_error"), "shows": fp_shows},
        "patreon": {"configured": bool(config.PATREON_SESSION_ID), "user": db.get_setting("pt_user"),
                    "error": db.get_setting("pt_error"), "shows": [dict(r) for r in db.q(
                        "SELECT grp AS name, COUNT(*) AS count FROM items WHERE source='pt' AND path LIKE '%.strm' "
                        "GROUP BY grp ORDER BY grp COLLATE NOCASE")]},
        "youtube_cookies": config.youtube_cookie_mode(),
        "youtube_default_height": config.youtube_max_height(),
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


class SubUpdate(BaseModel):
    max_height: int | None = None


@app.patch("/api/subs/{sub_id}")
def update_sub(sub_id: int, body: SubUpdate):
    h = body.max_height
    if h is not None and h not in (360, 480, 720, 1080, 1440, 2160):
        raise HTTPException(400, "unsupported resolution")
    if not db.q("SELECT id FROM subs WHERE id=?", (sub_id,)):
        raise HTTPException(404, "Not found")
    db.q("UPDATE subs SET max_height=? WHERE id=?", (h, sub_id))
    return {"ok": True}


def youtube_height_for(vid: str) -> int:
    """The video's channel setting if it has one (never above MAX_HEIGHT), else the default."""
    rows = db.q("SELECT s.max_height FROM items i JOIN subs s ON CAST(s.id AS TEXT)=i.grp "
                "WHERE i.source='yt' AND i.item_id=? AND s.max_height IS NOT NULL", (vid,))
    if rows:
        return min(int(rows[0]["max_height"]), config.MAX_HEIGHT)
    return config.youtube_max_height()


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


_key_locks: dict = {}


def _cached(key, fn, refresh=False):
    with _cache_lock:
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:  # players often ask several times at once; resolve each video only once
        now = time.time()
        with _cache_lock:
            hit = _cache.get(key)
            if hit and hit[0] > now and not refresh:
                return hit[1]
        val = fn()
        with _cache_lock:
            _cache[key] = (time.time() + config.STREAM_CACHE_SECONDS, val)
        return val


_URI_ATTR = re.compile(r'URI="([^"]+)"')


_RES = re.compile(r"RESOLUTION=\d+x(\d+)")


def _limit_variants(text: str, max_h: int) -> str:
    """Drop master-playlist variants taller than max_h (keeping at least the smallest)."""
    if "#EXT-X-STREAM-INF" not in text or not max_h:
        return text
    lines, out, variants = text.splitlines(), [], []
    i = 0
    while i < len(lines):
        if lines[i].startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            m = _RES.search(lines[i])
            variants.append((int(m.group(1)) if m else 0, lines[i], lines[i + 1]))
            i += 2
            continue
        out.append(lines[i])
        i += 1
    keep = [v for v in variants if v[0] <= max_h] or [min(variants)]
    for _, a, b in keep:
        out += [a, b]
    return "\n".join(out) + "\n"


def _rewrite(text: str, base: str, headers: dict, skip=None, auth=None) -> str:
    """Make every URI absolute and, when PROXY_SEGMENTS is on, route it back through us."""
    def fix(uri):
        absolute = urljoin(base, uri)
        return proxy.link(absolute, headers, skip=skip, auth=auth) if config.PROXY_SEGMENTS else absolute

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


def _cut(text: str, skip, label: str, exact: bool = False) -> str:
    if skip:
        text, removed = sponsorblock.cut_playlist(text, skip, exact=exact)
        if removed:
            log.info("SponsorBlock: cut %.0fs from %s", removed, label)
    return text


def _playlist(url, headers=None, cookies=None, skip=None, label="", max_h=None) -> str:
    """Fetch an HLS playlist, rewrite its URIs, and cut SponsorBlock segments."""
    h = proxy.clean_headers(headers)
    r = httpx.get(url, headers=h, cookies=cookies, timeout=20, follow_redirects=True)
    r.raise_for_status()
    text = _limit_variants(r.text, max_h) if max_h else r.text
    if "#EXT-X-KEY" in text:
        log.info("%s: stream is encrypted (key requests relayed%s)", label, " with login" if cookies else "")
    return _cut(_rewrite(text, str(r.url), h, skip, auth="fp" if cookies else None), skip, label)


def _mux(r):
    ua = (r.get("headers") or {}).get("User-Agent", config.USER_AGENT)
    net = ["-user_agent", ua, "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", *net, "-i", r["video"], *net, "-i", r["audio"],
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-f", "mpegts", "pipe:1"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def errors():
        for line in p.stderr:
            log.warning("ffmpeg: %s", line.decode(errors="replace").strip()[:300])
    threading.Thread(target=errors, daemon=True).start()
    try:
        while chunk := p.stdout.read(256 * 1024):
            yield chunk
    finally:
        p.kill()
        p.wait()


def _update_length(vid: str, seconds: float):
    """Keep Jellyfin's runtime equal to the (SponsorBlock-shortened) stream, so finishing
    a video marks it played and resume percentages are right."""
    try:
        for row in db.q("SELECT path FROM items WHERE source='yt' AND item_id=? AND path LIKE '%.strm'", (vid,)):
            if library.set_runtime(row["path"], seconds):
                log.info("play %s: length is now %.0f min after SponsorBlock cuts; updating Jellyfin", vid, seconds / 60)
                sync.jellyfin_file_changed(row["path"])  # the .strm is the item Jellyfin tracks
    except Exception as e:
        log.warning("updating length for %s failed: %s", vid, e)


def _serve(key, resolver, request: Request):
    for attempt in (0, 1):
        try:
            r = _cached(key, resolver, refresh=attempt == 1)
        except Exception as e:
            log.warning("resolve %s failed: %s", key, e)
            raise HTTPException(502, f"Could not resolve stream: {e}")
        if r["kind"] == "hls":
            try:
                text = _playlist(r["url"], r.get("headers"), r.get("cookies"), r.get("skip"),
                                 label=str(key[1]), max_h=r.get("max_h"))
            except httpx.HTTPError as e:
                if attempt == 0:
                    continue  # link probably expired, resolve again
                raise HTTPException(502, f"Upstream playlist failed: {e}")
            if request.method == "GET":
                log.info("play %s: %s, playlist sent", key[1], r.get("desc", "HLS"))
            return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
        if r["kind"] == "dash":
            try:  # make sure both files can be indexed before handing out the playlist
                _, vsegs = dash.index_for(r["video"], proxy.clean_headers(r["video"].get("headers")))
                _, asegs = dash.index_for(r["audio"], proxy.clean_headers(r["audio"].get("headers")))
                if r.get("skip") and "windows" not in r:
                    # cut on the video's chunk boundaries; audio is trimmed to the same instants
                    r["windows"] = sponsorblock.video_windows(r["skip"], [x[2] for x in vsegs])
                if "length_checked" not in r:
                    r["length_checked"] = True
                    length = sum(x[2] for x in vsegs) - sponsorblock.total(r.get("windows"))
                    threading.Thread(target=_update_length, args=(key[1], length), daemon=True).start()
            except Exception as e:
                log.warning("play %s: reading YouTube's chunk index failed (%s); using ffmpeg remux instead", key[1], e)
                r = {"kind": "mux", "video": r["video"]["url"], "audio": r["audio"]["url"],
                     "headers": r["video"].get("headers") or {}, "desc": "ffmpeg remux (fallback)"}
                with _cache_lock:
                    _cache[key] = (time.time() + config.STREAM_CACHE_SECONDS, r)
        if r["kind"] == "dash":
            if request.method == "GET":
                log.info("play %s: %s (YouTube DASH as HLS), playlist sent", key[1], r.get("desc"))
            text = dash.master_playlist(r["video"], r["audio"], r.get("headers") or {},
                                        r.get("windows", r.get("skip")), exact="windows" in r)
            return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
        if r["kind"] == "direct":
            log.info("play %s: %s", key[1], r.get("desc"))
            return RedirectResponse(r["url"], status_code=302)
        if r["kind"] == "mux":
            log.info("play %s: %s", key[1], r.get("desc"))
            if request.method == "HEAD":
                return Response(b"", media_type="video/mp2t")
            return StreamingResponse(_mux(r), media_type="video/mp2t")
    raise HTTPException(502, "Could not play")


@app.api_route("/play/yt/{vid}", methods=["GET", "HEAD"])
def play_youtube(vid: str, request: Request):
    if not vid.endswith(".m3u8"):
        # old-style link (e.g. Jellyfin hasn't rescanned yet): players such as Infuse only
        # treat the stream as HLS when the address ends in .m3u8
        return RedirectResponse(library.stream_link(config.base(), "yt", vid), status_code=302)
    vid = vid.removesuffix(".m3u8")  # .strm links end in .m3u8 so players know it's HLS
    if not re.fullmatch(r"[\w-]{11}", vid):
        raise HTTPException(400, "bad id")
    max_h = youtube_height_for(vid)
    return _serve(("yt", vid, max_h), lambda: _resolve_youtube(vid, max_h), request)  # setting changes apply at once


def _resolve_youtube(vid: str, max_h: int) -> dict:
    skip = sponsorblock.skip_ranges(vid)
    r = yt.resolve_stream(vid, max_h, prefer_dash=bool(skip))
    if r["kind"] in ("hls", "dash"):
        r["skip"] = skip
    # YouTube's links only start working after the pre-roll ad time; yt-dlp waits too
    wait = (r.get("available_at") or 0) - time.time()
    if wait > 0:
        log.info("play %s: YouTube requires a %.0fs wait before the stream is available", vid, wait)
        time.sleep(min(wait + 0.5, 90))
    return r


@app.api_route("/play/pt/{pid}", methods=["GET", "HEAD"])
def play_patreon(pid: str, request: Request):
    if not pid.endswith(".m3u8"):
        return RedirectResponse(library.stream_link(config.base(), "pt", pid), status_code=302)
    pid = pid.removesuffix(".m3u8")
    if not re.fullmatch(r"\d{1,15}", pid):
        raise HTTPException(400, "bad id")
    if not config.PATREON_SESSION_ID:
        raise HTTPException(401, "PATREON_SESSION_ID is not set")
    max_h = config.MAX_HEIGHT

    def resolve():
        info = pt.post_info(pid)
        ytid = pt.youtube_id(info)
        if ytid:  # embedded YouTube video: same path as YouTube (SponsorBlock, waits, …)
            log.info("play %s: Patreon post embeds YouTube video %s", pid, ytid)
            return _resolve_youtube(ytid, max_h)
        r = yt.pick_stream(info, max_h)
        r["desc"] = f"Patreon ({info.get('extractor_key', 'video')}): {r.get('desc', r['kind'])}"
        return r

    return _serve(("pt", pid), resolve, request)


@app.api_route("/play/fp/{vid}", methods=["GET", "HEAD"])
def play_floatplane(vid: str, request: Request):
    if not vid.endswith(".m3u8"):
        # old-style link (e.g. Jellyfin hasn't rescanned yet): players such as Infuse only
        # treat the stream as HLS when the address ends in .m3u8
        return RedirectResponse(library.stream_link(config.base(), "fp", vid), status_code=302)
    vid = vid.removesuffix(".m3u8")
    if not re.fullmatch(r"[\w-]{4,64}", vid):
        raise HTTPException(400, "bad id")
    sid = config.FLOATPLANE_SAILS_SID
    if not sid:
        raise HTTPException(401, "FLOATPLANE_SAILS_SID is not set")
    max_h = config.MAX_HEIGHT

    def resolve():
        return {"kind": "hls", "url": fp.Client(sid).stream_url(vid, max_h), "cookies": {"sails.sid": sid},
                "desc": "Floatplane HLS"}

    return _serve(("fp", vid), resolve, request)


@app.api_route("/seg", methods=["GET", "HEAD"])
async def relay_segment(p: str, s: str, request: Request):
    return await proxy.relay_segment(p, s, request)


@app.api_route("/seg/{s}/{p}/{name}", methods=["GET", "HEAD"])
async def relay_segment_path(s: str, p: str, name: str, request: Request):
    return await proxy.relay_segment(p, s, request)


@app.api_route("/seg/{lid}/{name}", methods=["GET", "HEAD"])
async def relay_segment_id(lid: str, name: str, request: Request):
    return await proxy.relay(proxy.lookup(lid), request)


@app.api_route("/hls/{lid}/{name}", methods=["GET", "HEAD"])
def relay_playlist_id(lid: str, name: str, request: Request):
    return _relay_playlist(proxy.lookup(lid), request)


@app.api_route("/hls/{s}/{p}/{name}", methods=["GET", "HEAD"])
@app.api_route("/hls", methods=["GET", "HEAD"])
def relay_playlist(p: str, s: str, request: Request, name: str = ""):
    return _relay_playlist(proxy.decode(p, s), request)


def _relay_playlist(d: dict, request: Request):
    try:
        r = httpx.get(d["u"], headers=proxy.upstream_headers(d), timeout=20, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("sub-playlist fetch failed: %s", e)
        raise HTTPException(502, f"Upstream playlist failed: {e}")
    text = _cut(_rewrite(r.text, str(r.url), d.get("h") or {}, d.get("k"), d.get("a")), d.get("k"), "sub-playlist")
    return Response(text,
                    media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@app.api_route("/aud/{lid}/{name}", methods=["GET", "HEAD"])
def relay_audio(lid: str, name: str, request: Request):
    d = proxy.lookup(lid)
    h = proxy.upstream_headers(d)
    windows = d.get("k") or []
    try:
        if name == "index.m3u8":
            text, removed = repack.audio_playlist(lid, d["u"], h, windows)
            if removed:
                log.info("SponsorBlock: cut %.1fs of audio to match the video", removed)
            return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
        if name == "init.mp4":
            return Response(repack.init_segment(d["u"], h, "a"), media_type="audio/mp4")
        m = re.fullmatch(r"(\d+)(?:_(\d+)_(\d+)_(\d*))?\.m4a", name)
        if not m:
            raise HTTPException(404, "not found")
        n, piece = int(m.group(1)), int(m.group(2) or 0)
        start = int(m.group(3)) if m.group(3) else None
        end = int(m.group(4)) if m.group(4) else None
        return Response(repack.audio_segment(d["u"], h, n, piece, start, end, windows), media_type="audio/mp4")
    except HTTPException:
        raise
    except Exception as e:
        log.warning("audio %s failed: %s", name, e)
        raise HTTPException(502, f"audio repackaging failed: {e}")


@app.api_route("/vid/{lid}/{name}", methods=["GET", "HEAD"])
@app.api_route("/vp9/{lid}/{name}", methods=["GET", "HEAD"])
def relay_video(lid: str, name: str, request: Request):
    d = proxy.lookup(lid)
    h = proxy.upstream_headers(d)
    src = d.get("src") or "mp4"
    windows = d.get("k") or []
    try:
        if name == "index.m3u8":
            text, removed = repack.video_playlist(lid, d["u"], h, src, windows)
            if removed:
                log.info("SponsorBlock: cut %.1fs of video", removed)
            return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
        if name == "init.mp4":
            return Response(repack.init_segment(d["u"], h, "v", src), media_type="video/mp4")
        n = name.removesuffix(".mp4")
        if not n.isdigit():
            raise HTTPException(404, "not found")
        return Response(repack.video_segment(d["u"], h, src, int(n), windows), media_type="video/mp4")
    except HTTPException:
        raise
    except Exception as e:
        log.warning("video %s failed: %s", name, e)
        raise HTTPException(502, f"video repackaging failed: {e}")


@app.api_route("/dash/{lid}/{name}", methods=["GET", "HEAD"])
def relay_dash_id(lid: str, name: str, request: Request):
    return _relay_dash(proxy.lookup(lid), request)


@app.api_route("/dash/{s}/{p}/{name}", methods=["GET", "HEAD"])
@app.api_route("/dash", methods=["GET", "HEAD"])
def relay_dash(p: str, s: str, request: Request, name: str = ""):
    return _relay_dash(proxy.decode(p, s), request)


def _relay_dash(d: dict, request: Request):
    try:
        text = dash.media_playlist(d["u"], d.get("h") or {}, d.get("x") or "mp4")
    except Exception as e:
        log.warning("building playlist from YouTube's index failed: %s", e)
        raise HTTPException(502, f"Could not read stream index: {e}")
    text = _cut(text, d.get("k"), "stream", exact=bool(d.get("kx")))
    return Response(text,
                    media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@app.get("/debug/yt/{vid}")
def debug_youtube(vid: str):
    if not re.fullmatch(r"[\w-]{11}", vid):
        raise HTTPException(400, "bad id")
    return Response(debug.youtube_report(vid), media_type="text/plain; charset=utf-8")


@app.get("/debug/pt/{pid}")
def debug_patreon(pid: str):
    if not re.fullmatch(r"\d{1,15}", pid):
        raise HTTPException(400, "bad id")
    return Response(debug.patreon_report(pid), media_type="text/plain; charset=utf-8")


@app.get("/debug/fp/{vid}")
def debug_floatplane(vid: str):
    if not re.fullmatch(r"[\w-]{4,64}", vid):
        raise HTTPException(400, "bad id")
    return Response(debug.floatplane_report(vid), media_type="text/plain; charset=utf-8")


@app.get("/health")
def health():
    return {"ok": True}
