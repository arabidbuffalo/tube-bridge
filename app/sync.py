import logging
import re
import threading
import time
from collections import deque
from datetime import datetime

import httpx

from . import config, db, library, sponsorblock
from . import floatplane as fp
from . import patreon as pt
from . import youtube as yt

log = logging.getLogger("sync")
_lock = threading.Lock()
status = {"running": False, "last_run": None, "log": deque(maxlen=150)}


def note(msg):
    status["log"].append(f"{datetime.now():%m-%d %H:%M:%S}  {msg}")
    log.info(msg)


def start_background():
    threading.Thread(target=run_sync, daemon=True).start()


def scheduler_loop():
    time.sleep(10)
    while True:
        run_sync()
        time.sleep(max(5, config.SYNC_INTERVAL_MINUTES) * 60)


def run_sync() -> bool:
    if not _lock.acquire(blocking=False):
        return False
    status["running"] = True
    try:
        note("Sync started")
        touched: set = set()
        sweep_watched(touched)
        added = sync_youtube(touched) + sync_floatplane(touched) + sync_patreon(touched)
        from . import twitch_sync  # imports this module
        added += twitch_sync.sync_all()
        removed_any = None in touched
        touched.discard(None)
        renumbered = sum(library.renumber(d) for d in touched if d.exists())
        note(f"Sync finished: {added} new item(s)")
        if added or renumbered or removed_any:
            refresh_jellyfin()
    except Exception as e:
        log.exception("sync failed")
        note(f"Sync failed: {e}")
    finally:
        status["running"] = False
        status["last_run"] = datetime.now().isoformat(timespec="seconds")
        _lock.release()
    return True


def _known(source):
    """Ids already handled. Videos skipped by a setting ('skip:short' etc.) only count while
    that setting is on, so turning it off brings them in at the next sync."""
    active = {"skip:short": config.YT_SKIP_SHORTS, "skip:live": config.YT_SKIP_LIVE,
              "skip:fplive": config.FLOATPLANE_SKIP_LIVE, "skip:ptlive": config.PATREON_SKIP_LIVE}
    return {r["item_id"] for r in db.q("SELECT item_id, path FROM items WHERE source=?", (source,))
            if not (r["path"] or "").startswith("skip:") or active.get(r["path"], True)}


def _now():
    return datetime.now().isoformat(timespec="seconds")


def sync_youtube(touched: set) -> int:
    backfill = config.BACKFILL
    known, added = _known("yt"), 0
    root = config.LIBRARY_DIR / "youtube"
    for sub in db.q("SELECT * FROM subs"):
        name, gid = sub["name"], str(sub["id"])
        try:
            playlist = yt.is_playlist(sub["url"])
            limit = config.PLAYLIST_LIMIT if playlist else backfill
            current = yt.list_video_ids(sub["url"], limit)
            if playlist and len(current) < limit:
                # mirror the playlist: drop videos that were removed from it on YouTube
                gone = [r for r in db.q("SELECT item_id, path FROM items WHERE source='yt' AND grp=?", (gid,))
                        if r["item_id"] not in set(current)]
                for r in gone:
                    if r["path"]:
                        season = library.remove_episode(r["path"])
                        if season and season.exists():
                            touched.add(season)
                    db.q("DELETE FROM items WHERE source='yt' AND item_id=?", (r["item_id"],))
                    known.discard(r["item_id"])
                if gone:
                    note(f"{name}: removed {len(gone)} video(s) no longer in the playlist")
                    touched.add(None)
            new = [v for v in current if v not in known]
            show_dir = library.write_show(root, name, plot=sub["description"], poster_url=sub["avatar"],
                                          fanart_url=sub["banner"], studio="YouTube",
                                          uid_type="youtube", uid=sub["channel_id"])
            if new:
                note(f"{name}: {len(new)} new video(s)")
            infos, skipped = [], {}
            for vid in new:
                try:
                    info = yt.video_info(vid)
                except Exception as e:
                    msg = str(e)
                    if yt.is_permanent_error(msg):
                        db.q("INSERT OR IGNORE INTO items(source,item_id,grp,path) VALUES('yt',?,?,'')", (vid, gid))
                        known.add(vid)
                    note(f"  skipped {vid}: {msg[:140]}")
                    continue
                if info.get("live_status") == "is_upcoming":
                    continue  # pick it up once the premiere is over
                reason = yt.skip_reason(info)
                if reason:
                    db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path) VALUES('yt',?,?,?)",
                         (vid, gid, f"skip:{reason}"))
                    known.add(vid)
                    skipped[reason] = skipped.get(reason, 0) + 1
                    continue
                if info.get("live_status") == "is_live":
                    continue  # still streaming; pick it up once it's over
                infos.append((yt.published(info), vid, info))
            if skipped:
                note(f"  {name}: left out " + ", ".join(f"{n} {'Short' if k == 'short' else 'live stream'}"
                                                     f"{'s' if n > 1 else ''}" for k, n in skipped.items()))
            # write oldest first so each new episode gets its final number straight away
            for pub, vid, info in sorted(infos, key=lambda t: t[0].timestamp()):
                path = library.write_episode(
                    show_dir, uid_type="youtube", uid=vid, title=info.get("title") or vid,
                    plot=info.get("description") or "", published=pub, runtime_s=_cut_length(vid, info.get("duration")),
                    stream_url=library.stream_link(config.STRM_BASE, "yt", vid), thumb_url=info.get("thumbnail"),
                    studio="YouTube")
                touched.add(path.parent)
                db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path,published) VALUES('yt',?,?,?,?)",
                     (vid, gid, str(path), pub.isoformat()))
                known.add(vid)
                added += 1
            db.q("UPDATE subs SET last_sync=?, last_error=NULL WHERE id=?", (_now(), sub["id"]))
        except Exception as e:
            db.q("UPDATE subs SET last_error=? WHERE id=?", (str(e)[:300], sub["id"]))
            note(f"{name}: {e}")
    return added


def sync_floatplane(touched: set) -> int:
    sid = config.FLOATPLANE_SAILS_SID
    if not sid:
        return 0
    backfill = config.BACKFILL
    known, added = _known("fp"), 0
    root = config.LIBRARY_DIR / "floatplane"
    client = fp.Client(sid)
    try:
        me = client.me()
        db.set_setting("fp_user", me.get("username") or me.get("email") or "connected")
        creators = client.subscribed_creator_ids()
        db.set_setting("fp_error", "")
    except Exception as e:
        db.set_setting("fp_error", str(e))
        note(f"Floatplane: {e}")
        return 0
    for cid in creators:
        try:
            creator = client.creator(cid)
            creator_added = creator_skipped = 0
            if config.FLOATPLANE_GROUP_BY != "channel":
                _merge_channels(root, creator, touched)
            posts = client.video_posts(cid, backfill)
            for post in sorted(posts, key=lambda p: p.get("releaseDate") or ""):  # oldest first
                atts = fp.video_ids(post)
                if not atts:
                    # the post list doesn't always include attachment ids; the post itself does
                    try:
                        atts = fp.video_ids(client.post(post["id"]))
                    except Exception as e:
                        note(f"  Floatplane post {post.get('id')}: {e}")
                    if not atts:
                        log.info("Floatplane post %s has no video ids; keys: %s", post.get("id"), sorted(post))
                        continue
                live = config.FLOATPLANE_SKIP_LIVE and fp.is_live_recording(post)
                for n, att in enumerate(atts, 1):
                    if att in known:
                        continue
                    if live:
                        db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path) VALUES('fp',?,?,'skip:fplive')",
                             (att, creator.get("title") or ""))
                        known.add(att)
                        creator_skipped += 1
                        continue
                    show = fp.show_for(creator, post)
                    show_dir = library.write_show(root, show["name"], plot=show["plot"], poster_url=show["poster"],
                                                  fanart_url=show["fanart"], studio="Floatplane",
                                                  uid_type="floatplane", uid=show["id"])
                    title = post.get("title") or att
                    if len(atts) > 1:
                        title += f" (Part {n})"
                    pub = fp.parse_date(post["releaseDate"])
                    path = library.write_episode(
                        show_dir, uid_type="floatplane", uid=att, title=title,
                        plot=fp.html_to_text(post.get("text")), published=pub,
                        runtime_s=(post.get("metadata") or {}).get("videoDuration"),
                        stream_url=library.stream_link(config.STRM_BASE, "fp", att), thumb_url=fp.thumb(post),
                        studio="Floatplane")
                    touched.add(path.parent)
                    db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path,published) VALUES('fp',?,?,?,?)",
                         (att, show["name"], str(path), pub.isoformat()))
                    known.add(att)
                    added += 1
                    creator_added += 1
            note(f"Floatplane {creator.get('title', cid)}: {creator_added} new video(s)"
                 + (f", left out {creator_skipped} live stream recording(s)" if creator_skipped else ""))
        except Exception as e:
            note(f"Floatplane creator {cid}: {e}")
    return added


def sync_patreon(touched: set) -> int:
    if not config.PATREON_SESSION_ID:
        return 0
    known, added = _known("pt"), 0
    root = config.LIBRARY_DIR / "patreon"
    client = pt.Client(config.PATREON_SESSION_ID)
    try:
        db.set_setting("pt_user", client.me())
        campaigns = client.campaigns()
        db.set_setting("pt_error", "" if campaigns else "No memberships found")
    except Exception as e:
        db.set_setting("pt_error", str(e))
        note(f"Patreon: {e}")
        return 0
    for c in campaigns:
        try:
            new_added = skipped = 0
            posts = [p for p in client.video_posts(c["id"], config.BACKFILL) if p["id"] not in known]
            show_dir = None
            for post in sorted(posts, key=lambda p: p.get("published_at") or ""):  # oldest first
                if config.PATREON_SKIP_LIVE and pt.is_live_recording(post):
                    db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path) VALUES('pt',?,?,'skip:ptlive')",
                         (post["id"], c["name"]))
                    known.add(post["id"])
                    skipped += 1
                    continue
                try:
                    info = pt.post_info(post["id"])  # length + checks that it really plays
                except Exception as e:
                    note(f"  Patreon post {post['id']} skipped: {str(e)[:140]}")
                    continue
                if show_dir is None:
                    show_dir = library.write_show(root, c["name"], plot=c["summary"], poster_url=c["avatar"],
                                                  fanart_url=c["cover"], studio="Patreon",
                                                  uid_type="patreon", uid=c["id"])
                pub = pt.parse_date(post["published_at"])
                path = library.write_episode(
                    show_dir, uid_type="patreon", uid=post["id"], title=(post.get("title") or post["id"]).strip(),
                    plot=pt.html_to_text(post.get("content") or post.get("teaser_text")), published=pub,
                    runtime_s=info.get("duration"), stream_url=library.stream_link(config.STRM_BASE, "pt", post["id"]),
                    thumb_url=pt.thumb(post) or info.get("thumbnail"), studio="Patreon")
                touched.add(path.parent)
                db.q("INSERT OR REPLACE INTO items(source,item_id,grp,path,published) VALUES('pt',?,?,?,?)",
                     (post["id"], c["name"], str(path), pub.isoformat()))
                known.add(post["id"])
                added += 1
                new_added += 1
            note(f"Patreon {c['name']}: {new_added} new video(s)"
                 + (f", left out {skipped} live stream recording(s)" if skipped else ""))
        except Exception as e:
            note(f"Patreon {c.get('name', c['id'])}: {e}")
    return added


def _merge_channels(root, creator: dict, touched: set):
    """Fold per-channel Floatplane shows (from FLOATPLANE_GROUP_BY=channel or older versions)
    into the creator's show."""
    target = creator.get("title") or "Floatplane"
    olds = [t for t in fp.channel_titles(creator) if t != target and (root / library.safe(t)).is_dir()]
    if not olds:
        return
    show = fp.show_for(creator, {})
    new_dir = library.write_show(root, show["name"], plot=show["plot"], poster_url=show["poster"],
                                 fanart_url=show["fanart"], studio="Floatplane", uid_type="floatplane", uid=show["id"])
    total = 0
    for title in olds:
        moved = library.merge_show(root, title, new_dir)
        for old_path, new_path in moved.items():
            db.q("UPDATE items SET path=?, grp=? WHERE source='fp' AND path=?", (new_path, target, old_path))
        db.q("UPDATE items SET grp=? WHERE source='fp' AND grp=?", (target, title))
        total += len(moved)
    for season in new_dir.glob("Season *"):
        touched.add(season)
    touched.add(None)  # make sure Jellyfin rescans
    note(f"Floatplane: moved {total} video(s) from {', '.join(olds)} into {target}")


def _jf_headers():
    return {"Authorization": f'MediaBrowser Token="{config.JELLYFIN_API_KEY}"', "X-Emby-Token": config.JELLYFIN_API_KEY}


def watched_in_jellyfin(show_name: str) -> set:
    """YouTube ids of episodes in `show_name` that any Jellyfin user has marked played."""
    base, played = config.JELLYFIN_URL, set()
    with httpx.Client(headers=_jf_headers(), timeout=20) as c:
        users = c.get(f"{base}/Users").raise_for_status().json()
        for u in users:
            series = c.get(f"{base}/Items", params={"userId": u["Id"], "includeItemTypes": "Series",
                                                    "recursive": "true", "searchTerm": show_name}).raise_for_status().json()
            for sr in series.get("Items") or []:
                if sr.get("Name") != show_name:
                    continue
                eps = c.get(f"{base}/Shows/{sr['Id']}/Episodes",
                            params={"userId": u["Id"], "fields": "Path"}).raise_for_status().json()
                for ep in eps.get("Items") or []:
                    m = re.search(r"\[([\w-]{11})\]\.strm$", ep.get("Path") or "")
                    if m and (ep.get("UserData") or {}).get("Played"):
                        played.add(m.group(1))
    return played


def sweep_watched(touched: set) -> int:
    """Watch Later: remove videos Jellyfin marks played and remember them as dismissed
    (path '') so mirroring doesn't add them back while they're still on the YouTube list."""
    if not (config.REMOVE_WATCHED and config.JELLYFIN_URL and config.JELLYFIN_API_KEY):
        return 0
    removed = 0
    for sub in db.q("SELECT id, name FROM subs WHERE url=?", (yt.WATCH_LATER,)):
        try:
            played = watched_in_jellyfin(sub["name"])
        except Exception as e:
            note(f"Couldn't check watched videos in Jellyfin: {e}")
            continue
        for r in db.q("SELECT item_id, path FROM items WHERE source='yt' AND grp=? AND path LIKE '%.strm'", (str(sub["id"]),)):
            if r["item_id"] in played:
                season = library.remove_episode(r["path"])
                if season and season.exists():
                    touched.add(season)
                db.q("UPDATE items SET path='' WHERE source='yt' AND item_id=?", (r["item_id"],))
                removed += 1
        if removed:
            note(f"{sub['name']}: removed {removed} watched video(s)")
            touched.add(None)
    return removed


def _cut_length(vid: str, duration):
    """Length after SponsorBlock cuts (what the stream will actually be), so Jellyfin's
    'played' threshold matches. Corrected exactly when the video is first played."""
    if not duration:
        return duration
    return max(1, duration - sponsorblock.total(sponsorblock.skip_ranges(vid)))


def jellyfin_file_changed(local_path: str):
    """Ask Jellyfin to re-read one file (its metadata changed); full rescan as a fallback."""
    if not (config.JELLYFIN_URL and config.JELLYFIN_API_KEY):
        return
    rel = str(local_path).removeprefix(str(config.LIBRARY_DIR)).lstrip("/")
    path = f"{config.JELLYFIN_LIBRARY_PATH}/{rel}"
    try:
        httpx.post(f"{config.JELLYFIN_URL}/Library/Media/Updated", headers=_jf_headers(), timeout=15,
                   json={"Updates": [{"Path": path, "UpdateType": "Modified"}]}).raise_for_status()
    except Exception as e:
        log.info("targeted Jellyfin update failed (%s); doing a full rescan", e)
        refresh_jellyfin()


def refresh_jellyfin():
    if not (config.JELLYFIN_URL and config.JELLYFIN_API_KEY):
        return
    try:
        # Jellyfin 10.11+ only accepts the Authorization header; older versions also accept X-Emby-Token
        httpx.post(f"{config.JELLYFIN_URL}/Library/Refresh",
                   headers={"Authorization": f'MediaBrowser Token="{config.JELLYFIN_API_KEY}"',
                            "X-Emby-Token": config.JELLYFIN_API_KEY}, timeout=15).raise_for_status()
        note("Asked Jellyfin to rescan libraries")
    except Exception as e:
        note(f"Jellyfin refresh failed: {e}")
