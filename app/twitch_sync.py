"""Keeps the Twitch library up to date.

One show, "Twitch Live", has an episode for every channel that is live right now (grey artwork
when nobody is). Channels with VODs switched on also get a show of their own for past broadcasts.
"""
import hashlib
import logging
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import config, db, library, sync
from . import twitch as tw

log = logging.getLogger("twitch")
_lock = threading.RLock()       # the live checker and the sync both change the library
_offline: dict = {}             # login -> checks in a row that said "offline"
_vods_due: dict = {}            # channel id -> when to look for the finished broadcast
LIVE_SHOW = "Twitch Live"
STATIC = Path(__file__).parent / "static"
_problem = {"live": ""}
_wake = threading.Event()


def live_interval() -> int:
    """Seconds between live checks: the web UI's setting, else the .env default."""
    return max(30, int(db.get_setting("tw_live_seconds") or config.TWITCH_LIVE_CHECK_SECONDS))


def set_live_interval(seconds: int):
    db.set_setting("tw_live_seconds", seconds)
    _wake.set()  # apply now rather than after the old interval


def channels():
    return db.q("SELECT * FROM twitch ORDER BY name COLLATE NOCASE")


def _root() -> Path:
    return config.LIBRARY_DIR / "twitch"


def show_dir(ch) -> Path:
    return _root() / library.safe(ch["name"])


def live_dir() -> Path:
    return _root() / LIVE_SHOW


def _tidy(season):
    """Renumber a season, or delete it when no episodes are left."""
    if season and season.is_dir():
        if any(season.glob("*.strm")):
            library.renumber(season)
        else:
            for f in season.iterdir():
                f.unlink()
            season.rmdir()


def _artwork(d: Path, key: str, poster, fanart, grey: bool = False) -> bool:
    """Show artwork, in colour or grey. Sources are links or local files."""
    changed = False
    keep = config.CONFIG_DIR / "twitch"
    keep.mkdir(parents=True, exist_ok=True)
    want = "grey" if grey else "colour"
    for kind, source in (("poster", poster), ("fanart", fanart)):
        original, out, mark = keep / f"{key}-{kind}", d / f"{kind}.jpg", keep / f"{key}-{kind}.shown"
        if isinstance(source, Path):
            original = source
        else:
            library.fetch_image(source, original)
        if not original.exists() or (out.exists() and mark.exists() and mark.read_text() == want):
            continue
        data = original.read_bytes()
        if grey:
            p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-frames:v", "1",
                                "-vf", "hue=s=0,eq=brightness=-0.12:contrast=0.8", "-f", "mjpeg", "-q:v", "3", "pipe:1"],
                               input=data, capture_output=True, timeout=30)
            if not p.stdout:
                log.warning("greying %s failed: %s", original.name, p.stderr.decode(errors="replace")[:150])
                continue
            data = p.stdout
        out.write_bytes(data)
        mark.write_text(want)
        changed = True
    return changed


def _live_show() -> Path:
    return library.write_show(_root(), LIVE_SHOW, plot="Every Twitch channel you follow here that is live right now.",
                              studio="Twitch", uid_type="twitch", uid="tube-bridge-live")


def _next_number() -> int:
    """A new episode number for every stream, never used again: Jellyfin ties watch progress to it."""
    n = int(db.get_setting("tw_live_number") or 100) + 1
    db.set_setting("tw_live_number", n)
    return n


def _update_live_show() -> bool:
    """The Twitch Live show exists while you have channels, and is grey when nobody is live."""
    chans = channels()
    if not chans:
        existed = live_dir().is_dir()
        shutil.rmtree(live_dir(), ignore_errors=True)
        return existed
    return _artwork(_live_show(), "_live", STATIC / "twitch-live-poster.jpg", STATIC / "twitch-live-fanart.jpg",
                    grey=not any(c["live_id"] for c in chans))


def _show(ch) -> Path:
    return library.write_show(_root(), ch["name"], plot=ch["description"], studio="Twitch",
                              uid_type="twitch", uid=ch["login"])


def _remove_live(ch):
    if ch["live_path"]:
        _tidy(library.remove_episode(ch["live_path"]))
    db.q("UPDATE twitch SET live_id=NULL, live_title=NULL, live_game=NULL, live_path=NULL WHERE id=?", (ch["id"],))


def _apply_live(ch, stream) -> bool:
    """Make the library match a channel's live state. Returns True if anything changed."""
    changed = False
    if stream is None:
        if ch["live_id"]:
            _offline[ch["login"]] = _offline.get(ch["login"], 0) + 1
            if _offline[ch["login"]] < 2:
                return False  # brief dropouts are common: wait for a second check
            _remove_live(ch)
            if ch["vods"]:
                _vods_due[ch["id"]] = time.time() + 300
            sync.note(f"Twitch {ch['name']}: stream ended")
            changed = True
    else:
        _offline.pop(ch["login"], None)
        old = Path(ch["live_path"]) if ch["live_path"] else None
        same = ch["live_id"] == stream["id"] and old and old.exists() and old.is_relative_to(live_dir()) \
            and library.fixed_number(old)
        if not same or ch["live_title"] != stream["title"]:
            if old:
                season = library.remove_episode(str(old))
                if not old.is_relative_to(live_dir()):  # older versions kept it in the channel's show
                    _tidy(season)
            started = tw.parse_date(stream["started"]) if stream.get("started") else datetime.now().astimezone()
            plot = f"{ch['name']} is live" + (f", streaming {stream['game']}" if stream["game"] else "") + \
                   f".\n\n{stream['title']}\n\nStarted {started:%B %-d at %-I:%M %p}."
            path = library.write_episode(
                _live_show(), uid_type="twitch", uid=f"live-{stream['id']}", title=f"🔴 {ch['name']}: {stream['title']}",
                file_title=f"{ch['name']} live", number=library.fixed_number(old) if same else _next_number(), plot=plot, published=started, runtime_s=None,
                stream_url=library.stream_link(config.STRM_BASE, "twlive", ch["login"]),
                thumb_url=tw.live_thumb(ch["login"]), studio="Twitch")
            _tidy(path.parent)
            db.q("UPDATE twitch SET live_id=?, live_title=?, live_game=?, live_path=? WHERE id=?",
                 (stream["id"], stream["title"], stream["game"], str(path), ch["id"]))
            if not same:
                sync.note(f"Twitch {ch['name']}: live now")
            changed = True
    return changed


def _finish(ch_id: int, changed: bool) -> bool:
    ch = _row(ch_id)
    if ch is None:
        return changed
    if ch["vods"]:
        return _artwork(_show(ch), ch["login"], ch["avatar"], ch["banner"]) or changed
    if show_dir(ch).is_dir():  # only past broadcasts live there
        shutil.rmtree(show_dir(ch), ignore_errors=True)
        return True
    return changed


def _row(ch_id):
    rows = db.q("SELECT * FROM twitch WHERE id=?", (ch_id,))
    return rows[0] if rows else None


def check_live(only: int | None = None):
    chans = [c for c in channels() if only is None or c["id"] == only]
    if not chans:
        return
    states = tw.live_status([c["login"] for c in chans])
    live_changed = False
    for c in chans:
        if c["login"] not in states:
            continue
        with _lock:
            ch = _row(c["id"])  # may have been removed meanwhile
            if ch is None:
                continue
            live_changed = _apply_live(ch, states[ch["login"]]) or live_changed
            changed = _finish(ch["id"], False)
        if changed:
            sync.jellyfin_file_changed(show_dir(ch) / "tvshow.nfo")
    with _lock:
        live_changed = _update_live_show() or live_changed
    if live_changed:
        sync.jellyfin_file_changed(live_dir() / "tvshow.nfo")


def live_loop():
    time.sleep(5)
    while True:
        try:
            check_live()
            _problem["live"] = ""
        except Exception as e:
            if _problem["live"] != str(e):  # say it once, not every minute
                sync.note(f"Twitch live check failed: {e}")
            _problem["live"] = str(e)
        for cid, due in list(_vods_due.items()):
            if time.time() >= due:
                _vods_due.pop(cid, None)
                ch = _row(cid)
                if ch and sync_channel(ch):
                    sync.jellyfin_file_changed(show_dir(ch) / "tvshow.nfo")
        _wake.wait(live_interval())
        _wake.clear()


def check_account():
    mark = hashlib.sha256(config.TWITCH_AUTH_TOKEN.encode()).hexdigest()[:12]
    if db.get_setting("tw_login") != mark:  # different login: subscriber-only VODs may be open now
        db.q("DELETE FROM items WHERE source='tw' AND path='skip:twsub'")
        db.set_setting("tw_login", mark)
    if not config.TWITCH_AUTH_TOKEN:
        db.set_setting("tw_user", "")
        db.set_setting("tw_error", "")
        return
    try:
        db.set_setting("tw_user", tw.account())
        db.set_setting("tw_error", "")
    except Exception as e:
        db.set_setting("tw_error", str(e))
        sync.note(f"Twitch: {e}")


def _remove_vod(row):
    _tidy(library.remove_episode(row["path"]) if row["path"] else None)
    db.q("DELETE FROM items WHERE source='tw' AND item_id=?", (row["item_id"],))


def remove_vods(ch):
    with _lock:
        for r in db.q("SELECT item_id, path FROM items WHERE source='tw' AND grp=?", (str(ch["id"]),)):
            _remove_vod(r)


def sync_channel(ch) -> int:
    """Past broadcasts of one channel. Returns how many episodes were added or removed."""
    if not ch["vods"]:
        return 0
    gid, changed = str(ch["id"]), 0
    try:
        vods = tw.past_broadcasts(ch["login"], 100)
        ids = {v["id"] for v in vods}
        rows = db.q("SELECT * FROM items WHERE source='tw' AND grp=?", (gid,))
        if len(vods) < 100:  # Twitch deletes past broadcasts after a while: they'd no longer play
            for r in rows:
                if r["item_id"] not in ids:
                    with _lock:
                        _remove_vod(r)
                    changed += 1 if r["path"].endswith(".strm") else 0
            if changed:
                sync.note(f"Twitch {ch['name']}: removed {changed} VOD(s) no longer on Twitch")
        day_ago = (datetime.now() - timedelta(days=1)).isoformat()
        known = {r["item_id"] for r in rows if r["path"] != "skip:twsub" or r["published"] > day_ago}
        added = locked = 0
        for v in reversed(vods[:config.BACKFILL]):  # oldest first
            if v["id"] in known or v["recording"]:
                continue
            try:
                tw.formats(f"https://www.twitch.tv/videos/{v['id']}")  # can we actually play it?
            except Exception as e:
                if tw.is_sub_only(e):  # asked again once a day, and when the login changes
                    db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path,published) VALUES('tw',?,?,'skip:twsub',?)",
                         (v["id"], gid, datetime.now().isoformat()))
                    locked += 1
                else:
                    sync.note(f"  Twitch VOD {v['id']} skipped: {str(e)[:140]}")
                continue
            with _lock:
                now = _row(ch["id"])
                if now is None or not now["vods"]:  # removed or switched off while we worked
                    return changed + added
                pub = tw.parse_date(v["created"])
                plot = "\n\n".join(x for x in (v["description"], v["game"] and f"Playing: {v['game']}") if x)
                path = library.write_episode(
                    _show(ch), uid_type="twitch", uid=v["id"], title=v["title"], plot=plot, published=pub,
                    runtime_s=v["duration"], stream_url=library.stream_link(config.STRM_BASE, "tw", v["id"]),
                    thumb_url=v["thumb"], studio="Twitch")
                _tidy(path.parent)
                db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path,published) VALUES('tw',?,?,?,?)",
                     (v["id"], gid, str(path), pub.isoformat()))
            added += 1
        if added or locked:
            sync.note(f"Twitch {ch['name']}: {added} new VOD(s)"
                      + (f", left out {locked} for subscribers only" if locked else ""))
        changed += added
        db.q("UPDATE twitch SET last_sync=?, last_error=NULL WHERE id=?",
             (datetime.now().isoformat(timespec="seconds"), ch["id"]))
    except Exception as e:
        db.q("UPDATE twitch SET last_error=? WHERE id=?", (str(e)[:300], ch["id"]))
        sync.note(f"Twitch {ch['name']}: {e}")
    return changed


def sync_all() -> int:
    chans = channels()
    if chans or config.TWITCH_AUTH_TOKEN:
        check_account()
    return sum(sync_channel(ch) for ch in chans)


def refresh_channel(ch_id: int):
    """After adding a channel or flipping its VOD switch."""
    ch = _row(ch_id)
    if ch is None:
        return
    if not ch["vods"]:
        remove_vods(ch)
    try:
        check_live(only=ch_id)
    except Exception as e:
        sync.note(f"Twitch {ch['name']}: live check failed: {e}")
        with _lock:
            _finish(ch_id, False)
            _update_live_show()
    sync_channel(ch)
    sync.refresh_jellyfin()


def remove_channel(ch):
    with _lock:
        if ch["live_path"]:
            _tidy(library.remove_episode(ch["live_path"]))
        db.q("DELETE FROM twitch WHERE id=?", (ch["id"],))
        db.q("DELETE FROM items WHERE source='tw' AND grp=?", (str(ch["id"]),))
        shutil.rmtree(show_dir(ch), ignore_errors=True)
        for f in (config.CONFIG_DIR / "twitch").glob(f"{ch['login']}-*"):
            if f.name in {f"{ch['login']}-{k}{s}" for k in ("poster", "fanart") for s in ("", ".shown")}:
                f.unlink()
        _update_live_show()
