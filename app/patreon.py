"""Patreon: every creator you're a member of, one show per creator.

Login is your browser's `session_id` cookie (PATREON_SESSION_ID). Requests use Patreon's
mobile-app identity, as yt-dlp does: with a session cookie that avoids Cloudflare's bot
checks and gets the higher-resolution streams. Video posts can be Patreon's own videos
(HLS) or embedded YouTube / Vimeo videos; yt-dlp resolves all of them.
"""
import html
import json
import logging
import re
from datetime import datetime
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import urlencode

import yt_dlp
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, RequestError

from . import config

log = logging.getLogger("patreon")

API = "https://www.patreon.com/api"
APP_UA = "Patreon/126.9.0.15 (Android; Android 14; Scale/2.10)"
LIVE_TITLE = re.compile(r"(?i)\b(live ?stream|stream vod|livestream vod|live vod)\b")


class PatreonError(Exception):
    pass


class LoginError(PatreonError):
    """Patreon says we aren't logged in."""


def cookie_hint() -> str:
    """What looks wrong with the pasted cookie, if anything (never includes the value)."""
    v = config.PATREON_SESSION_ID
    if re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", v):
        return "The value in .env looks like a different cookie: copy the one named exactly session_id."
    if re.search(r"\s|…|\.\.\.|[<>]", v) or len(v) < 20:
        return f"The value in .env looks incomplete ({len(v)} characters): copy the whole session_id value."
    return ""


class Client:
    """Requests go through yt-dlp's own networking, exactly as its Patreon support does."""

    def __init__(self, session_id: str):
        self.ydl = yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "socket_timeout": 30})
        self.ydl.cookiejar.set_cookie(Cookie(0, "session_id", session_id, None, False, ".patreon.com", True, True,
                                             "/", True, True, None, False, None, None, {}))

    def _get(self, path: str, **params):
        params["json-api-version"] = "1.0"
        try:
            with self.ydl.urlopen(Request(f"{API}{path}?{urlencode(params)}", headers={"User-Agent": APP_UA})) as r:
                return json.loads(r.read())
        except HTTPError as e:
            body = e.response.read(20000).decode(errors="replace")
            try:
                err = (json.loads(body).get("errors") or [{}])[0]
                detail = err.get("detail") or err.get("title") or ""
            except (ValueError, AttributeError, IndexError):
                detail = None  # not Patreon's API answering
            if e.status == 401:
                raise LoginError("Patreon says this login isn't valid (401). "
                                 + (cookie_hint() or "Log in at patreon.com again and copy a fresh session_id into .env."))
            if detail is None and e.status in (403, 429, 503):
                raise PatreonError(f"Patreon's bot protection blocked tube-bridge ({e.status}). "
                                   "This isn't necessarily a problem with your cookie.")
            raise PatreonError(f"Patreon refused {path} ({e.status}): {detail or 'no reason given'}")
        except (RequestError, ValueError) as e:
            raise PatreonError(f"Couldn't reach Patreon: {str(e)[:200]}")

    def me(self) -> str:
        d = self._get("/current_user", **{"fields[user]": "full_name"})
        return ((d.get("data") or {}).get("attributes") or {}).get("full_name") or "connected"

    def _memberships(self) -> dict:
        """{campaign id: attributes}. Patreon doesn't document this for logged-in browsers, so a
        few forms are tried, then the home feed (which also has creators you only follow)."""
        found, errors = {}, []
        for include in ("active_memberships.campaign", "memberships.campaign", "pledges.campaign"):
            try:
                d = self._get("/current_user", include=include)
            except LoginError:
                raise
            except PatreonError as e:
                errors.append(str(e))
                continue
            for inc in d.get("included") or []:
                if inc.get("type") == "campaign" and inc.get("id"):
                    found.setdefault(str(inc["id"]), inc.get("attributes") or {})
            if found:
                return found
        cursor = None
        for _ in range(5):
            params = {"include": "campaign", "fields[campaign]": "name,url,avatar_photo_url",
                      "fields[post]": "title", "filter[is_following]": "true", "sort": "-published_at",
                      "json-api-use-default-includes": "false"}
            if cursor:
                params["page[cursor]"] = cursor
            try:
                d = self._get("/stream", **params)
            except PatreonError as e:
                errors.append(str(e))
                break
            for inc in d.get("included") or []:
                if inc.get("type") == "campaign" and inc.get("id"):
                    found.setdefault(str(inc["id"]), {})
            cursor = (((d.get("meta") or {}).get("pagination") or {}).get("cursors") or {}).get("next")
            if not cursor:
                break
        if not found and errors:
            raise PatreonError("Logged in, but couldn't list your creators. " + errors[-1])
        return found

    def campaigns(self) -> list[dict]:
        """Every creator you're a member of (paid or free)."""
        found = {} if not config.PATREON_CREATORS_EXTRA else {c: {} for c in config.PATREON_CREATORS_EXTRA}
        try:
            found = {**found, **self._memberships()}
        except LoginError:
            raise
        except PatreonError as e:
            if not found:
                raise
            log.warning("%s", e)
        out = []
        for cid, attrs in found.items():
            if not attrs.get("name") or not attrs.get("summary"):
                try:
                    attrs = (self._get(f"/campaigns/{cid}", **{
                        "fields[campaign]": "name,summary,url,avatar_photo_url,cover_photo_url",
                        "json-api-use-default-includes": "false"}).get("data") or {}).get("attributes") or attrs
                except Exception as e:
                    log.warning("campaign %s: %s", cid, e)
            out.append({"id": cid, "name": attrs.get("name") or f"Patreon {cid}",
                        "summary": html_to_text(attrs.get("summary")),
                        "avatar": attrs.get("avatar_photo_url"),
                        "cover": attrs.get("cover_photo_url")})
        return out

    def video_posts(self, campaign_id: str, limit: int) -> list[dict]:
        """Newest posts you can watch that contain a video."""
        out, cursor, pages = [], None, 0
        while len(out) < limit and pages < 15:
            params = {"filter[campaign_id]": campaign_id, "filter[is_draft]": "false", "sort": "-published_at",
                      "json-api-use-default-includes": "false",
                      "fields[post]": "title,published_at,post_type,current_user_can_view,image,content,"
                                      "teaser_text,embed,post_file,patreon_url"}
            if cursor:
                params["page[cursor]"] = cursor
            d = self._get("/posts", **params)
            pages += 1
            for item in d.get("data") or []:
                a = item.get("attributes") or {}
                if a.get("current_user_can_view") and is_video(a):
                    out.append({"id": item["id"], **a})
            cursor = (((d.get("meta") or {}).get("pagination") or {}).get("cursors") or {}).get("next")
            if not cursor:
                break
        return out[:limit]


def is_video(a: dict) -> bool:
    t = (a.get("post_type") or "").lower()
    pf = a.get("post_file") or {}
    embed = a.get("embed") or {}
    return (t.startswith("video") or t.startswith("livestream")
            or pf.get("name") == "video" or str(pf.get("url", "")).split("?")[0].endswith(".m3u8")
            or bool(re.search(r"youtube\.com|youtu\.be|vimeo\.com", str(embed.get("url") or ""))))


def is_live_recording(a: dict) -> bool:
    return (a.get("post_type") or "").lower().startswith("livestream") or bool(LIVE_TITLE.search(a.get("title") or ""))


def html_to_text(s) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>", "\n", s or "")
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def parse_date(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()


def thumb(a: dict):
    img = a.get("image") or {}
    return img.get("large_url") or img.get("url")


def post_url(post_id: str) -> str:
    return f"https://www.patreon.com/posts/{post_id}"


def cookiefile() -> Path:
    """yt-dlp cookies: the Patreon session plus your YouTube cookies (for YouTube embeds)."""
    p = config.CONFIG_DIR / ".patreon_cookies.txt"
    lines = ["# Netscape HTTP Cookie File"]
    yt_file = config.youtube_cookiefile()
    if yt_file and yt_file.exists():
        lines += [l for l in yt_file.read_text().splitlines() if l and not l.startswith("# Netscape")]
    lines.append("\t".join([".patreon.com", "TRUE", "/", "TRUE", "2147483647", "session_id",
                            config.PATREON_SESSION_ID]))
    p.write_text("\n".join(lines) + "\n")
    p.chmod(0o600)
    return p


def post_info(post_id: str) -> dict:
    """yt-dlp's full view of a post (formats, duration, …). Multi-video posts: the first video."""
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "cookiefile": str(cookiefile())}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(post_url(post_id), download=False)
    if info.get("_type") == "playlist" or info.get("entries"):
        entries = [e for e in info.get("entries") or [] if e and e.get("formats")]
        if not entries:
            raise PatreonError("post has no playable video")
        videos = [e for e in entries if any(f.get("vcodec") not in ("none",) for f in e["formats"])]
        info = (videos or entries)[0]
    return info


def youtube_id(info: dict) -> str | None:
    """The YouTube id when the post is an embedded YouTube video (handled by the YouTube path)."""
    if str(info.get("extractor_key", "")).lower().startswith("youtube") and re.fullmatch(r"[\w-]{11}", info.get("id", "")):
        return info["id"]
    return None
