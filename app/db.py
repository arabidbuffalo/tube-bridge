import sqlite3
import threading

from . import config

_lock = threading.Lock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS subs(
    id INTEGER PRIMARY KEY,
    url TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    channel_id TEXT,
    description TEXT,
    avatar TEXT,
    banner TEXT,
    added TEXT DEFAULT CURRENT_TIMESTAMP,
    last_sync TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS twitch(
    id INTEGER PRIMARY KEY,
    login TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    avatar TEXT,
    banner TEXT,
    vods INTEGER NOT NULL DEFAULT 1,
    max_height INTEGER,
    live_id TEXT,               -- stream id while live, else NULL
    live_title TEXT,
    live_game TEXT,
    live_path TEXT,             -- its "Live now" episode
    last_sync TEXT,
    last_error TEXT
);
-- YouTube videos/playlists from Patreon posts, pasted by hand
CREATE TABLE IF NOT EXISTS pt_links(
    id INTEGER PRIMARY KEY,
    url TEXT UNIQUE NOT NULL,   -- video id or playlist address
    kind TEXT NOT NULL,         -- 'video' or 'playlist'
    creator TEXT NOT NULL,
    name TEXT,
    last_sync TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
-- path = '' marks an item we permanently skipped (private, members-only, ...)
CREATE TABLE IF NOT EXISTS items(
    source TEXT NOT NULL,       -- 'yt', 'fp', 'pt' or 'tw'
    item_id TEXT NOT NULL,      -- YouTube video id / Floatplane video attachment id
    grp TEXT,                   -- yt/tw/pt: row id of the channel or link, fp: show name
    path TEXT,
    published TEXT,
    PRIMARY KEY(source, item_id)
);
"""


def init():
    global _conn
    if _conn is None:
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(config.CONFIG_DIR / "bridge.db"), check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
        cols = {r[1] for r in _conn.execute("PRAGMA table_info(subs)")}
        if "max_height" not in cols:  # per-channel resolution limit (NULL = default)
            _conn.execute("ALTER TABLE subs ADD COLUMN max_height INTEGER")
            _conn.commit()
    return _conn


def q(sql, args=()):
    with _lock:
        c = init()
        cur = c.execute(sql, args)
        rows = cur.fetchall()
        c.commit()
        return rows


def get_setting(key):
    rows = q("SELECT value FROM settings WHERE key=?", (key,))
    if rows and rows[0]["value"] is not None:
        return rows[0]["value"]
    return ""


def set_setting(key, value):
    q("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
      (key, str(value)))
