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
from urllib.parse import urlparse

import httpx
import yt_dlp

from . import config, dash, proxy
from . import floatplane as fp
from . import patreon as pt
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


def patreon_report(pid: str) -> str:
    out = [f"tube-bridge Patreon diagnostics for post {pid}", f"session cookie set: {bool(config.PATREON_SESSION_ID)}", ""]
    if not config.PATREON_SESSION_ID:
        return "\n".join(out + ["PATREON_SESSION_ID is not set"])
    c = pt.Client(config.PATREON_SESSION_ID)
    try:
        out.append(f"logged in as: {c.me()}")
        camps = c.campaigns()
        out.append(f"memberships found: {len(camps)} – " + ", ".join(x["name"] for x in camps[:12]))
    except Exception as e:
        out.append(f"account lookup failed: {e}")
    try:
        info = pt.post_info(pid)
    except Exception as e:
        return "\n".join(out + [f"yt-dlp couldn't read the post: {str(e)[:400]}"])
    out.append(f"post handled by: {info.get('extractor_key')}  title: {info.get('title')}  length: {info.get('duration')}s")
    ytid = pt.youtube_id(info)
    if ytid:
        return "\n".join(out + [f"embedded YouTube video {ytid}: see /debug/yt/{ytid}"]) + "\n"
    fmts = info.get("formats") or []
    out.append(f"formats: {len(fmts)}  " + ", ".join(sorted({str(f.get('protocol')) for f in fmts})))
    try:
        r = yt.pick_stream(info, config.MAX_HEIGHT)
        out.append(f"chosen: {r['kind']} – {r.get('desc')}")
        if r["kind"] == "hls":
            _try("playlist fetch", r["url"], proxy.clean_headers(r.get("headers")), out, rng=None)
    except Exception as e:
        out.append(f"no playable format: {e}")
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


def patreon_login_report() -> str:
    """Safe to share: says how the cookie looks and what Patreon answered, never its value."""
    v = config.PATREON_SESSION_ID
    out = ["tube-bridge Patreon login check", ""]
    if not v:
        return "\n".join(out + ["PATREON_SESSION_ID is empty. Check .env, then Update."]) + "\n"
    out.append(f"cookie: {len(v)} characters; {pt.cookie_hint() or 'its format looks fine'}")
    c = pt.Client(v)

    def step(label, fn):
        try:
            out.append(f"{label}: {fn()}")
            return True
        except Exception as e:
            out.append(f"{label}: FAILED – {str(e)[:300]}")
            return False

    def includes(path, **params):
        d = c._get(path, **params)
        return f"ok, {sum(1 for i in d.get('included') or [] if i.get('type') == 'campaign')} creator(s)"
    if step("login", lambda: "ok" if c.me() else "?"):
        for inc in ("active_memberships.campaign", "memberships.campaign", "pledges.campaign"):
            step(f"creators via {inc.split('.')[0]}", lambda: includes("/current_user", include=inc))
        step("creators via home feed", lambda: includes("/stream", include="campaign", **{"filter[is_following]": "true"}))
        camps = []
        step("creators found", lambda: camps.extend(c.campaigns()) or len(camps))
        for x in camps[:5]:
            step(f"  creator {x['id']}: videos you can watch (up to 5)", lambda: len(c.video_posts(x["id"], 5)))
    return "\n".join(out) + "\n"
