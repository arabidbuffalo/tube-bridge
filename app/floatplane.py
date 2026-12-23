"""Minimal Floatplane API v3 client, authenticated with your browser's `sails.sid` cookie."""
import html
import logging
import re
from datetime import datetime

import httpx

from . import config

API = "https://www.floatplane.com/api/v3"
log = logging.getLogger("floatplane")


class FloatplaneError(Exception):
    pass


def clean_sid(raw: str) -> str:
    raw = (raw or "").strip().strip(";")
    return raw.split("=", 1)[1] if raw.startswith("sails.sid=") else raw


class Client:
    def __init__(self, sid: str):
        self.sid = sid
        self.http = httpx.Client(base_url=API, timeout=30, follow_redirects=True,
                                 headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"},
                                 cookies={"sails.sid": sid})

    def _get(self, path, **params):
        r = self.http.get(path, params=params)
        if r.status_code in (401, 403):
            body = r.text[:2000].lower()
            if "<html" in body and ("cloudflare" in body or "cf-ray" in {k.lower() for k in r.headers}):
                raise FloatplaneError(f"Floatplane's firewall blocked the request (HTTP {r.status_code}). "
                                      "This isn't your cookie; try again later.")
            raise FloatplaneError(f"Floatplane rejected the login cookie (HTTP {r.status_code}). Copy a fresh "
                                  "sails.sid, put it in .env, and redeploy the stack (a plain restart doesn't reload .env).")
        r.raise_for_status()
        return r.json()

    def me(self) -> dict:
        return self._get("/user/self")

    def subscribed_creator_ids(self) -> list[str]:
        ids = []
        for s in self._get("/user/subscriptions") or []:
            c = s.get("creator") or (s.get("plan") or {}).get("creator")
            if isinstance(c, dict):
                c = c.get("id")
            if c and c not in ids:
                ids.append(c)
        return ids

    def creator(self, cid: str) -> dict:
        d = self._get("/creator/info", id=cid)
        return d[0] if isinstance(d, list) else d

    def video_posts(self, cid: str, limit: int) -> list[dict]:
        out, fetch_after = [], 0
        while len(out) < limit:
            page = self._get("/content/creator", id=cid, limit=20, fetchAfter=fetch_after)
            if not page:
                break
            out += [p for p in page if (p.get("metadata") or {}).get("hasVideo")]
            fetch_after += len(page)
            if len(page) < 20:
                break
        return out[:limit]

    def post(self, post_id: str) -> dict:
        return self._get("/content/post", id=post_id)

    def stream_url(self, video_id: str, max_h: int) -> str:
        return self.stream_urls(video_id, max_h)[0][1]

    def stream_urls(self, video_id: str, max_h: int) -> list[tuple[int, str]]:
        """[(height, address)], best first; versions above max_h only when there's nothing else."""
        d = self._get("/delivery/info", scenario="onDemand", entityId=video_id)
        cands = []
        for g in d.get("groups") or []:
            origins = [o["url"] for o in g.get("origins") or [] if o.get("url")]
            for v in g.get("variants") or []:
                if v.get("hidden") or v.get("enabled") is False or not v.get("url"):
                    continue
                cands.append((_height(v), v["url"], origins))
        if not cands:
            raise FloatplaneError("no playable variants (is this post included in your plan?)")
        ok = [c for c in cands if c[0] <= max_h]
        ordered = sorted(ok, key=lambda c: -c[0]) if ok else sorted(cands, key=lambda c: c[0])
        out, problem = [], ""
        for h, url, origins in ordered:
            for full in [url] if url.startswith("http") else [o.rstrip("/") + url for o in origins]:
                if "{" in full:
                    problem = f"unexpected templated stream URL from Floatplane: {full[:120]}"
                else:
                    out.append((h, full))
        if not out:
            raise FloatplaneError(problem or "variant has no origin")
        return out

    def is_gone(self, video_id: str) -> bool:
        """True only when Floatplane answers normally but this one video can't be played."""
        try:
            self.working_stream(video_id, 2160)
            return False
        except httpx.HTTPStatusError as e:
            if e.response.status_code not in (400, 404, 410):
                return False
        except FloatplaneError as e:
            if "firewall" in str(e) or re.search(r"HTTP (5\d\d|429)|failed \(", str(e)):
                return False  # trouble on the way, not a missing video
        except Exception:
            return False
        try:
            self.me()  # an expired login must never empty the library
            return True
        except Exception:
            return False

    def working_stream(self, video_id: str, max_h: int) -> tuple[int, str]:
        """The best version whose playlist can actually be read. Now and then one quality of a
        video is broken or not ready yet while the others are fine."""
        failed = []
        for h, url in self.stream_urls(video_id, max_h)[:8]:
            try:
                r = httpx.get(url, headers={"User-Agent": config.USER_AGENT}, cookies={"sails.sid": self.sid},
                              timeout=15, follow_redirects=True)
                if r.status_code == 200 and r.text.lstrip().startswith("#EXTM3U"):
                    if failed:
                        log.warning("Floatplane %s: playing %sp because %s", video_id, h, "; ".join(failed))
                    return h, url
                failed.append(f"{h}p gave HTTP {r.status_code}" + ("" if r.status_code != 200 else " without a playlist"))
            except httpx.HTTPError as e:
                failed.append(f"{h}p failed ({type(e).__name__})")
        raise FloatplaneError("no version of this video could be read: " + "; ".join(failed))


def video_ids(post: dict) -> list[str]:
    ids = []
    for a in post.get("videoAttachments") or []:
        i = a if isinstance(a, str) else (a or {}).get("id")
        if i and i not in ids:
            ids.append(i)
    return ids


def _height(v: dict) -> int:
    h = ((v.get("meta") or {}).get("video") or {}).get("height")
    if h:
        return int(h)
    m = re.search(r"(\d{3,4})", f"{v.get('name', '')} {v.get('label', '')}")
    return int(m.group(1)) if m else 0


def _img(obj):
    return obj.get("path") if isinstance(obj, dict) else None


def is_live_recording(post: dict) -> bool:
    return bool(re.search(config.FLOATPLANE_LIVE_PATTERN, post.get("title") or ""))


def channel_titles(creator: dict) -> list[str]:
    return [c["title"] for c in creator.get("channels") or [] if isinstance(c, dict) and c.get("title")]


def show_for(creator: dict, post: dict) -> dict:
    """One show per creator (default) or per Floatplane channel (FLOATPLANE_GROUP_BY=channel)."""
    if config.FLOATPLANE_GROUP_BY != "channel":
        return {"name": creator.get("title") or "Floatplane", "id": creator.get("id"),
                "poster": _img(creator.get("icon")), "fanart": _img(creator.get("cover")),
                "plot": creator.get("description") or ""}
    ch = post.get("channel")
    if isinstance(ch, str):
        ch = next((c for c in creator.get("channels") or [] if isinstance(c, dict) and c.get("id") == ch), None)
    if isinstance(ch, dict) and ch.get("title"):
        return {"name": ch["title"], "id": ch.get("id") or creator.get("id"),
                "poster": _img(ch.get("icon")) or _img(creator.get("icon")),
                "fanart": _img(ch.get("cover")) or _img(creator.get("cover")),
                "plot": ch.get("about") or creator.get("description") or ""}
    return {"name": creator.get("title") or "Floatplane", "id": creator.get("id"),
            "poster": _img(creator.get("icon")), "fanart": _img(creator.get("cover")),
            "plot": creator.get("description") or ""}


def html_to_text(s: str) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>", "\n", s or "")
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def parse_date(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()


def thumb(post: dict):
    t = post.get("thumbnail") or {}
    return t.get("path")
