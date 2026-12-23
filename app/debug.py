"""Plain-text diagnostics, opened in a browser: /debug/yt/<id> and /debug/fp/<id>.

They try each way of fetching a stream and report the HTTP status of every attempt,
so a playback failure can be pinned down without guessing. Cookies and tokens are
never printed: URLs are shortened to host + path.
"""
import io
import logging
import re
import tempfile
import traceback
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yt_dlp

from . import config, dash, db, proxy
from . import floatplane as fp
from . import twitch as tw
from . import youtube as yt


def _short(url: str) -> str:
    u = urlparse(url)
    return f"{u.hostname}{u.path[:50]}"


def _try(label, url, headers, out, method="GET", rng="bytes=0-1023"):
    h = dict(headers or {})
    if rng:
        h["Range"] = rng
    try:
        with httpx.stream(method, url, headers=h, timeout=15, follow_redirects=True) as r:
            first = next(r.iter_bytes(), b"")[:8]
            out.append(f"  {label:<38} HTTP {r.status_code}  len={r.headers.get('content-length', '?')}  starts={first!r}")
            return r.status_code
    except Exception as e:
        out.append(f"  {label:<38} ERROR {type(e).__name__}: {str(e)[:120]}")
        return None


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def youtube_report(vid: str) -> str:
    out = [f"tube-bridge YouTube diagnostics for {vid}", f"yt-dlp {yt_dlp.version.__version__}",
           f"cookies: {config.youtube_cookie_mode() or 'none'}", f"max height: {config.youtube_max_height()}, codecs: {','.join(config.YT_VIDEO_CODECS)}", ""]
    warnings = io.StringIO()

    class Log:
        def debug(self, m): pass
        def info(self, m): pass
        def warning(self, m): warnings.write(f"  WARNING {m}\n")
        def error(self, m): warnings.write(f"  ERROR {m}\n")

    try:
        opts = yt._opts(logger=Log())
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    except Exception as e:
        return "\n".join(out + [f"yt-dlp extraction failed: {e}", warnings.getvalue()])

    fmts = info.get("formats") or []
    protos = {}
    for f in fmts:
        protos.setdefault(f.get("protocol"), 0)
        protos[f.get("protocol")] += 1
    out.append(f"formats: {len(fmts)}  by protocol: {protos}")
    if warnings.getvalue():
        out.append("yt-dlp said:\n" + warnings.getvalue().rstrip())
    out.append("")
    try:
        r = yt.pick_stream(info, config.youtube_max_height())
    except Exception as e:
        return "\n".join(out + [f"no playable format: {e}"])
    out.append(f"chosen: {r['kind']} – {r.get('desc')}")
    import time as _t
    avail = max((f.get("available_at") or 0) for f in fmts) if fmts else 0
    wait = avail - _t.time()
    out.append(f"YouTube wait before links work: {max(0, wait):.0f}s" + (" – waiting…" if wait > 0 else ""))
    if wait > 0:
        _t.sleep(min(wait + 0.5, 90))

    if r["kind"] == "hls":
        out.append(f"  playlist {_short(r['url'])}")
        _try("playlist fetch", r["url"], proxy.clean_headers(r.get("headers")), out, rng=None)
    elif r["kind"] in ("dash", "mux"):
        pairs = [("video", r["video"]), ("audio", r["audio"])] if r["kind"] == "dash" else \
                [("video", {"url": r["video"], "headers": r.get("headers")}), ("audio", {"url": r["audio"], "headers": r.get("headers")})]
        for name, f in pairs:
            url, hdrs = f["url"], f.get("headers") or {}
            m = re.search(r"itag=(\d+)", url)
            out.append(f"{name}: {_short(url)}  (itag {m.group(1) if m else '?'})")
            out.append(f"  headers yt-dlp gave: {sorted(hdrs)}")
            _try("Range header, UA only", url, {"User-Agent": hdrs.get("User-Agent", config.USER_AGENT)}, out)
            _try("Range header, all yt-dlp headers", url, proxy.clean_headers(hdrs), out)
            _try("range= parameter, all headers", dash.range_url(url, 0, 1023), proxy.clean_headers(hdrs), out, rng=None)
            _try("no range (what ffmpeg does)", url, proxy.clean_headers(hdrs), out, rng=None)
            try:
                init, segs = dash.index_for(f if r["kind"] == "dash" else {"url": url}, proxy.clean_headers(hdrs))
                out.append(f"  chunk index: OK, {len(segs)} chunks, init {init} bytes")
            except Exception as e:
                out.append(f"  chunk index: FAILED – {e}")
        out.append("")
        out.append("yt-dlp's own downloader (first ~100 KB of the video):")
        try:
            fid = r["video"].get("format_id") if r["kind"] == "dash" else None
            with tempfile.TemporaryDirectory() as tmp, yt_dlp.YoutubeDL(yt._opts(
                    logger=Log(), skip_download=False, test=True, format=fid or "bv*",
                    outtmpl=f"{tmp}/t.%(ext)s", noprogress=True)) as y:
                y.download([f"https://www.youtube.com/watch?v={vid}"])
            out.append("  OK – yt-dlp could download it")
        except Exception as e:
            out.append(f"  FAILED – {str(e)[:300]}")
    return "\n".join(out) + "\n"


def floatplane_report(vid: str) -> str:
    out = [f"tube-bridge Floatplane diagnostics for {vid}", f"cookie set: {bool(config.FLOATPLANE_SAILS_SID)}", ""]
    sid = config.FLOATPLANE_SAILS_SID
    if not sid:
        return "\n".join(out + ["FLOATPLANE_SAILS_SID is not set"])
    try:
        client = fp.Client(sid)
        d = client._get("/delivery/info", scenario="onDemand", entityId=vid)
        for g in d.get("groups") or []:
            out.append("origins: " + ", ".join(_short(o.get("url", "")) for o in g.get("origins") or []))
            for v in g.get("variants") or []:
                out.append(f"  variant {v.get('name')} {v.get('label')} enabled={v.get('enabled')} hidden={v.get('hidden')} "
                           f"mime={v.get('mimeType')} url_starts={str(v.get('url'))[:40]!r}")
        try:
            h, url = client.working_stream(vid, config.MAX_HEIGHT)
            out.append(f"\nbest version that can be read: {h}p")
        except fp.FloatplaneError as e:
            out.append(f"\n{e}")
            url = client.stream_url(vid, config.MAX_HEIGHT)
        out.append(f"\nchosen playlist: {_short(url)}")
    except Exception as e:
        return "\n".join(out + [f"delivery lookup failed: {e}", traceback.format_exc(limit=2)])

    h = proxy.clean_headers({})
    try:
        r = httpx.get(url, headers=h, cookies={"sails.sid": sid}, timeout=15, follow_redirects=True)
        out.append(f"playlist fetch: HTTP {r.status_code}, {len(r.text)} bytes")
        text = r.text
        out.append("playlist head:\n  " + "\n  ".join(
            (l if not l.startswith("http") else _short(l)) for l in text.splitlines()[:12]))
    except Exception as e:
        return "\n".join(out + [f"playlist fetch failed: {e}"])

    base = str(r.url)
    from urllib.parse import urljoin
    key = re.search(r'#EXT-X-KEY:[^\n]*URI="([^"]+)"', text)
    if key:
        kurl = urljoin(base, key.group(1))
        out.append(f"\nkey: {_short(kurl)}")
        _try("key, no login", kurl, h, out, rng=None)
        _try("key, with login (what tube-bridge sends)", kurl, {**h, **proxy._auth_headers({'a': 'fp'}, kurl)}, out, rng=None)
    seg = next((l for l in text.splitlines() if l.strip() and not l.startswith("#")), None)
    if seg:
        surl = urljoin(base, seg.strip())
        out.append(f"\nfirst chunk: {_short(surl)}")
        _try("chunk, no login", surl, h, out, rng=None)
        _try("chunk, with login", surl, {**h, **proxy._auth_headers({'a': 'fp'}, surl)}, out, rng=None)
    return "\n".join(out) + "\n"


def twitch_report(name: str) -> str:
    """`name`: a channel, or the number of a past broadcast."""
    out = [f"tube-bridge Twitch diagnostics for {name}", f"login cookie set: {bool(config.TWITCH_AUTH_TOKEN)}", ""]

    def step(label, fn):
        try:
            v = fn()
            out.append(f"{label}: {v}")
            return True
        except Exception as e:
            out.append(f"{label}: FAILED – {str(e)[:300]}")
            return False
    if config.TWITCH_AUTH_TOKEN:
        step("logged in as", tw.account)
    if name.isdigit():
        url = f"https://www.twitch.tv/videos/{name}"
    else:
        url = f"https://www.twitch.tv/{name}"
        step("channel", lambda: tw.channel_info(name)["name"])
        state = {}
        step("live", lambda: state.setdefault("s", tw.live_status([name]).get(name)) or "no")
        step("past broadcasts", lambda: len(tw.past_broadcasts(name, 25)))
        if not state.get("s"):
            return "\n".join(out) + "\n"
    try:
        fmts = tw.formats(url)
        out.append("formats: " + ", ".join(f"{f.get('height')}p {f['vcodec']}" for f in fmts))
        r = tw.pick(fmts, config.MAX_HEIGHT)
        out.append(f"chosen: {r['desc']}")
        _try("playlist fetch", r["url"], proxy.clean_headers(r["headers"]), out, rng=None)
        text = httpx.get(r["url"], headers=proxy.clean_headers(r["headers"]), timeout=15).text
        out.append(f"chunk type: {'MP4 with header' if '#EXT-X-MAP' in text else 'TS'}")
        out.append(f"ad in the stream right now: {'twitch-stitched-ad' in text}")
    except Exception as e:
        out.append(f"stream: FAILED – {str(e)[:300]}")
    return "\n".join(out) + "\n"


def floatplane_list_report() -> str:
    """The newest posts of every subscribed creator, and what tube-bridge did with each."""
    out = ["tube-bridge: newest Floatplane posts and what happened to each", ""]
    if not config.FLOATPLANE_SAILS_SID:
        return "\n".join(out + ["FLOATPLANE_SAILS_SID is not set"]) + "\n"
    items = {r["item_id"]: r["path"] or "" for r in db.q("SELECT item_id, path FROM items WHERE source='fp'")}

    def fate(vid):
        if vid not in items:
            return "NOT ADDED YET (press Sync now)"
        p = items[vid]
        if p == "skip:fplive":
            return "left out: looks like a live stream recording" if config.FLOATPLANE_SKIP_LIVE \
                else "was left out as a live stream; comes back at the next sync"
        if not p:
            return "left out for good"
        return f"in library: {Path(p).name[:14]}…" if Path(p).exists() else "FILE IS MISSING from the library folder"
    try:
        c = fp.Client(config.FLOATPLANE_SAILS_SID)
        for cid in c.subscribed_creator_ids():
            creator = c.creator(cid)
            chans = {x["id"]: x.get("title") for x in creator.get("channels") or [] if isinstance(x, dict) and x.get("id")}
            out.append(f"== {creator.get('title')} ({len(chans)} channel(s))")
            for post in c._get("/content/creator", id=cid, limit=20, fetchAfter=0) or []:
                ch = post.get("channel")
                ch = ch.get("title") if isinstance(ch, dict) else chans.get(ch, "?")
                line = f"{(post.get('releaseDate') or '')[:16]}  {ch}: {(post.get('title') or '')[:70]}"
                if not (post.get("metadata") or {}).get("hasVideo"):
                    out.append(f"{line}\n      no video in this post, according to Floatplane")
                    continue
                try:
                    vids = fp.video_ids(post) or fp.video_ids(c.post(post["id"]))
                    out.append(f"{line}\n      " + ("\n      ".join(f"{fate(v)}\n      if it won't play: /debug/fp/{v}" for v in vids) or "Floatplane lists no video files for it"))
                except Exception as e:
                    out.append(f"{line}\n      couldn't open the post: {str(e)[:150]}")
            out.append("")
    except Exception as e:
        out.append(f"FAILED – {str(e)[:300]}")
    return "\n".join(out) + "\n"
