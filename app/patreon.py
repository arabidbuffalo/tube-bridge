"""Patreon creators' YouTube videos, added by hand.

tube-bridge doesn't connect to Patreon. You paste the YouTube link from a creator's post (a video,
or a playlist to follow) and it's filed under that creator in the Patreon library.
"""
import logging
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config, db, library, sync
from . import youtube as yt

log = logging.getLogger("patreon")
_OURS = {"tvshow.nfo", "poster.jpg", "fanart.jpg"}


class LinkError(Exception):
    pass


def parse_link(s: str) -> tuple[str, str]:
    """('video', id) or ('playlist', address) for a pasted YouTube link."""
    s = s.strip()
    if not re.match(r"https?://", s):
        s = "https://" + s
    u = urlparse(s)
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.").removeprefix("music.")
    if host == "patreon.com" or host.endswith(".patreon.com"):
        raise LinkError("That's a link to the Patreon post. Open the post, then copy the link of the YouTube video in it.")
    if host not in ("youtube.com", "youtu.be", "youtube-nocookie.com"):
        raise LinkError("Paste a YouTube video or playlist link.")
    q, parts = parse_qs(u.query), [p for p in u.path.split("/") if p]
    vid = (q.get("v") or [""])[0]
    if not vid and host == "youtu.be" and parts:
        vid = parts[0]
    if not vid and len(parts) > 1 and parts[0] in ("embed", "live", "shorts", "v") and parts[1] != "videoseries":
        vid = parts[1]
    if vid:
        if not re.fullmatch(r"[\w-]{11}", vid):
            raise LinkError("That YouTube link looks incomplete.")
        return "video", vid
    lst = (q.get("list") or [""])[0]
    if lst in ("WL", "LL"):
        raise LinkError("Add your own lists in the YouTube section.")
    if re.fullmatch(r"[\w-]{10,64}", lst):
        return "playlist", f"https://www.youtube.com/playlist?list={lst}"
    raise LinkError("That's not a video or playlist. Whole channels go in the YouTube section.")


def _root() -> Path:
    return config.LIBRARY_DIR / "patreon"


def _tidy(season: Path | None):
    """Remove folders that only hold our own metadata. Files you put there yourself stay."""
    if not season or not season.is_dir():
        return
    if {p.name for p in season.iterdir()} <= {"season.nfo"}:
        (season / "season.nfo").unlink(missing_ok=True)
        season.rmdir()
    show = season.parent
    if show.is_dir() and {p.name for p in show.iterdir()} <= _OURS:
        for p in show.iterdir():
            p.unlink()
        show.rmdir()


def _next_number(creator: str) -> int:
    """Permanent episode numbers, in the order videos are added (see library.write_episode)."""
    key = f"pt_number:{library.safe(creator).lower()}"
    n = int(db.get_setting(key) or 0) + 1
    db.set_setting(key, n)
    return n


def _show(creator: str, info: dict) -> Path:
    d = _root() / library.safe(creator)
    avatar = banner = None
    if not (d / "poster.jpg").exists():
        try:
            ch = yt.channel_info(info["channel_url"])
            avatar, banner = ch["avatar"], ch["banner"]
        except Exception as e:  # artwork is nice to have
            log.info("no artwork for %s: %s", creator, e)
    return library.write_show(_root(), creator, plot=f"Videos from {creator}'s Patreon posts.", poster_url=avatar,
                              fanart_url=banner, studio="Patreon", uid_type="patreon", uid=library.safe(creator))


def _add_video(link, info: dict) -> Path:
    pub = yt.published(info)
    vid = info["id"]
    path = library.write_episode(
        _show(link["creator"], info), uid_type="youtube", uid=vid, title=info.get("title") or vid,
        plot=info.get("description") or "", published=pub, runtime_s=sync._cut_length(vid, info.get("duration")),
        stream_url=library.stream_link(config.STRM_BASE, "yt", vid), thumb_url=info.get("thumbnail"),
        studio="Patreon", number=_next_number(link["creator"]))
    db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path,published) VALUES('pt',?,?,?,?)",
         (vid, str(link["id"]), str(path), pub.isoformat()))
    return path


def _remove_item(row):
    if row["path"]:
        _tidy(library.remove_episode(row["path"]))
    db.q("DELETE FROM items WHERE source='pt' AND item_id=?", (row["item_id"],))


def add(url: str, creator: str) -> dict:
    kind, target = parse_link(url)
    creator = re.sub(r"\s+", " ", creator).strip()
    same = db.q("SELECT creator FROM pt_links WHERE creator=? COLLATE NOCASE", (creator,))
    if same:
        creator = same[0]["creator"]  # "cool creator" and "Cool Creator" are one show
    if db.q("SELECT 1 FROM pt_links WHERE url=?", (target,)):
        raise LinkError("You already added that one")
    if kind == "video":
        if db.q("SELECT 1 FROM items WHERE source='pt' AND item_id=?", (target,)):
            raise LinkError("You already added that one")
        info = yt.video_info(target)
        if info.get("live_status") in ("is_live", "is_upcoming"):
            raise LinkError("That video is live or hasn't started yet. Add it once it's finished.")
        name, channel = info.get("title") or target, info.get("channel") or info.get("uploader")
    else:
        ch = yt.channel_info(target)
        info, name, channel = None, ch["name"], None
    creator = creator or channel or ""
    if not creator:
        raise LinkError("Type the creator's name too")
    db.q("INSERT INTO pt_links(url,kind,creator,name) VALUES(?,?,?,?)", (target, kind, creator, name))
    link = db.q("SELECT * FROM pt_links WHERE url=?", (target,))[0]
    if info:
        try:
            _add_video(link, info)
        except Exception:
            db.q("DELETE FROM pt_links WHERE id=?", (link["id"],))
            raise
        sync.note(f"Patreon {creator}: added {name}")
    return {"name": name, "creator": creator, "kind": kind}


def remove(link_id: int) -> bool:
    if not db.q("SELECT 1 FROM pt_links WHERE id=?", (link_id,)):
        return False
    db.q("DELETE FROM pt_links WHERE id=?", (link_id,))
    for r in db.q("SELECT item_id, path FROM items WHERE source='pt' AND grp=?", (str(link_id),)):
        _remove_item(r)
    return True


def sync_playlists() -> int:
    """New videos in the playlists you added. Returns how many episodes were added or removed."""
    changed = 0
    for link in db.q("SELECT * FROM pt_links WHERE kind='playlist'"):
        try:
            current = yt.list_video_ids(link["url"], config.PLAYLIST_LIMIT)
            if len(current) < config.PLAYLIST_LIMIT:
                for r in db.q("SELECT item_id, path FROM items WHERE source='pt' AND grp=?", (str(link["id"]),)):
                    if r["item_id"] not in current:
                        _remove_item(r)
                        changed += 1 if r["path"] else 0
            known = {r["item_id"] for r in db.q("SELECT item_id FROM items WHERE source='pt'")}
            infos = []
            for vid in dict.fromkeys(current):
                if vid in known:
                    continue
                try:
                    info = yt.video_info(vid)
                except Exception as e:
                    if yt.is_permanent_error(str(e)):
                        db.q("INSERT OR IGNORE INTO items(source,item_id,grp,path) VALUES('pt',?,?,'')", (vid, str(link["id"])))
                    sync.note(f"  skipped {vid}: {str(e)[:140]}")
                    continue
                if info.get("live_status") not in ("is_live", "is_upcoming"):
                    infos.append(info)
            if not db.q("SELECT 1 FROM pt_links WHERE id=?", (link["id"],)):
                continue  # removed while we were reading it
            for info in sorted(infos, key=lambda i: yt.published(i).timestamp()):
                _add_video(link, info)
            if infos:
                sync.note(f"Patreon {link['creator']}: {len(infos)} new video(s)")
            changed += len(infos)
            db.q("UPDATE pt_links SET last_error=NULL, last_sync=? WHERE id=?",
                 (datetime.now().isoformat(timespec="seconds"), link["id"]))
        except Exception as e:
            db.q("UPDATE pt_links SET last_error=? WHERE id=?", (str(e)[:300], link["id"]))
            sync.note(f"Patreon {link['creator']}: {e}")
    return changed
