"""Twitch: channel info, live status, past broadcasts, and stream resolution.

Info comes from the GraphQL API twitch.tv itself uses (no login or app registration needed).
Stream links come from yt-dlp. TWITCH_AUTH_TOKEN is optional: with it, Twitch treats playback
as yours, so subscriber perks apply. It is only ever sent to gql.twitch.tv.
"""
import json
import logging
import re
from datetime import datetime
from http.cookiejar import Cookie

import httpx
import yt_dlp

from . import config, db

log = logging.getLogger("twitch")

GQL = "https://gql.twitch.tv/gql"
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"         # twitch.tv's own web player
CLIENT_ID_LISTING = "kd1unb4b3q4t58fwlpcbzcbnm76a8fp"  # accepted for listing videos
_RESERVED = {"videos", "directory", "settings", "search", "downloads", "login", "signup", "p", "subscriptions"}


class TwitchError(Exception):
    pass


def normalize(s: str) -> str:
    """Channel login from a link, @name or plain name."""
    s = s.strip()
    m = re.match(r"(?i)^(?:https?://)?(?:(?:www|m|go)\.)?twitch\.tv/([^/?#]+)", s)
    login = (m.group(1) if m else s.lstrip("@")).lower()
    if not re.fullmatch(r"[a-z0-9_]{2,25}", login) or login in _RESERVED:
        raise TwitchError("That doesn't look like a Twitch channel. Use a link like twitch.tv/name, or just the name.")
    return login


def _gql(query: str, client_id: str = CLIENT_ID, token: str = "") -> dict:
    headers = {"Client-ID": client_id, "User-Agent": "Mozilla/5.0"}
    if token:
        headers["Authorization"] = f"OAuth {token}"
    r = httpx.post(GQL, json={"query": query}, headers=headers, timeout=20)
    if token and r.status_code in (400, 401):
        raise TwitchError("Twitch rejected the login cookie (it has probably expired) – "
                          "copy a fresh auth-token into .env and redeploy.")
    r.raise_for_status()
    d = r.json()
    if d.get("errors") or not isinstance(d.get("data"), dict):
        raise TwitchError(f"Twitch API: {json.dumps(d.get('errors') or d)[:200]}")
    return d["data"]


def account() -> str:
    """Name of the account TWITCH_AUTH_TOKEN belongs to."""
    user = _gql("{currentUser{login displayName}}", token=config.TWITCH_AUTH_TOKEN).get("currentUser")
    if not user:
        raise TwitchError("Twitch rejected the login cookie (it has probably expired) – "
                          "copy a fresh auth-token into .env and redeploy.")
    return user.get("displayName") or user.get("login") or "connected"


def channel_info(login: str) -> dict:
    u = _gql('{user(login:"%s"){id login displayName description profileImageURL(width:300)}}' % login).get("user")
    if not u:
        raise TwitchError(f"There's no Twitch channel called {login}")
    banner = None
    try:  # nice to have; asked separately so a problem here can't block adding the channel
        banner = (_gql('{user(login:"%s"){bannerImageURL}}' % login).get("user") or {}).get("bannerImageURL")
    except Exception as e:
        log.info("no banner for %s: %s", login, e)
    return {"login": u.get("login") or login, "name": u.get("displayName") or login,
            "description": u.get("description") or "", "avatar": u.get("profileImageURL"), "banner": banner}


def live_status(logins: list[str]) -> dict:
    """{login: None or {id, title, game, started}} for all channels at once. Channels Twitch
    returned nothing for (renamed, banned) are left out."""
    out = {}
    for i in range(0, len(logins), 30):
        part = logins[i:i + 30]
        q = "{" + " ".join(f'c{n}:user(login:"{name}"){{lastBroadcast{{title}} stream{{id type createdAt game{{name}}}}}}'
                           for n, name in enumerate(part)) + "}"
        data = _gql(q)
        for n, name in enumerate(part):
            u = data.get(f"c{n}")
            if not u:
                continue
            s = u.get("stream")
            out[name] = None if not s or s.get("type") == "rerun" else {
                "id": str(s["id"]), "title": (u.get("lastBroadcast") or {}).get("title") or "Live stream",
                "game": (s.get("game") or {}).get("name") or "", "started": s.get("createdAt")}
    return out


def past_broadcasts(login: str, limit: int) -> list[dict]:
    """Newest first; a broadcast that is still being recorded has recording=True."""
    d = _gql('{user(login:"%s"){videos(first:%d,type:ARCHIVE,sort:TIME){edges{node{id title description createdAt '
             'lengthSeconds status previewThumbnailURL(width:1280,height:720) game{displayName}}}}}}'
             % (login, min(limit, 100)), CLIENT_ID_LISTING)
    if not d.get("user") or not isinstance((d["user"].get("videos") or {}).get("edges"), list):
        raise TwitchError(f"couldn't list past broadcasts of {login}")
    out = []
    for e in d["user"]["videos"]["edges"]:
        n = e.get("node") or {}
        if not n.get("id"):
            continue
        thumb = n.get("previewThumbnailURL") or ""
        processing = "404_processing" in thumb
        out.append({"id": str(n["id"]), "title": (n.get("title") or "Untitled broadcast").strip(),
                    "description": n.get("description") or "", "created": n["createdAt"],
                    "duration": n.get("lengthSeconds"), "game": (n.get("game") or {}).get("displayName") or "",
                    "thumb": None if processing else thumb or None,
                    "recording": processing or n.get("status") == "RECORDING"})
    return out


def parse_date(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()


def live_thumb(login: str) -> str:
    return f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-1280x720.jpg"


def is_sub_only(err) -> bool:
    return "subscriber-only" in str(err)


def _extract(url: str, token: str) -> dict:
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as y:
        if token:
            y.cookiejar.set_cookie(Cookie(0, "auth-token", token, None, False, ".twitch.tv", True, True, "/", True,
                                          True, None, False, None, None, {}))
        return y.extract_info(url, download=False)


def formats(url: str) -> list[dict]:
    try:
        info = _extract(url, config.TWITCH_AUTH_TOKEN)
    except Exception as e:
        # an expired cookie must not stop public streams from playing
        if not (config.TWITCH_AUTH_TOKEN and "401" in str(e)):
            raise
        db.set_setting("tw_error", "The Twitch login cookie has expired; playing without it")
        info = _extract(url, "")
    return [f for f in info.get("formats") or []
            if str(f.get("protocol", "")).startswith("m3u8") and f.get("vcodec") not in (None, "none")]


def pick(fmts: list[dict], max_h: int, codecs=None) -> dict:
    """Best resolution up to max_h; H.264 wins ties."""
    codecs = codecs or config.TWITCH_VIDEO_CODECS

    def rank(f):
        return next((i for i, c in enumerate(codecs) if str(f["vcodec"]).startswith(c)), None)
    ok = [f for f in fmts if rank(f) is not None]
    if not ok:
        raise TwitchError("no playable format")
    fit = [f for f in ok if (f.get("height") or 0) <= max_h]
    f = max(fit, key=lambda f: (f.get("height") or 0, f.get("fps") or 0, -rank(f), f.get("tbr") or 0)) if fit \
        else min(ok, key=lambda f: f.get("height") or 0)
    return {"kind": "hls", "url": f["url"], "headers": f.get("http_headers") or {},
            "height": f.get("height"), "width": f.get("width"), "fps": f.get("fps"), "tbr": f.get("tbr"),
            "codecs": ",".join(c for c in (f.get("vcodec"), f.get("acodec")) if c and c != "none"),
            "desc": f"Twitch {f.get('height')}p{round(f['fps']) if f.get('fps') else ''} {str(f['vcodec']).split('.')[0]}"}


def resolve_vod(vod_id: str, max_h: int) -> dict:
    return pick(formats(f"https://www.twitch.tv/videos/{vod_id}"), max_h)


def resolve_live(login: str, max_h: int, codecs=None) -> dict:
    return pick(formats(f"https://www.twitch.tv/{login}"), max_h, codecs)
