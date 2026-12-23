"""Writes a Jellyfin "Shows" library made of .strm files + NFO metadata + artwork.

Layout:
  <root>/<Show>/tvshow.nfo, poster.jpg, fanart.jpg
  <root>/<Show>/Season 2026/S2026E12 -- Title [id].strm (+ .nfo, -thumb.jpg)

Episode numbers are permanent: the file name and the NFO agree, and a number is never reused.
Jellyfin ties watch progress to the number, and merges files whose names carry the same date
into versions of one episode, so names must not start with the upload date.
"""
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import httpx

from . import config, db

log = logging.getLogger("library")
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe(name: str, maxlen: int = 120) -> str:
    name = _BAD.sub("", name or "")
    name = re.sub(r"\s+", " ", name).strip().rstrip(".")
    return name[:maxlen].strip() or "Untitled"


def _x(s) -> str:
    return escape(str(s or ""))


def fetch_image(url, dest: Path):
    if not url or dest.exists():
        return
    try:
        r = httpx.get(url, headers={"User-Agent": config.USER_AGENT}, timeout=30, follow_redirects=True)
        r.raise_for_status()
        dest.write_bytes(r.content)
    except Exception as e:  # artwork is nice-to-have
        log.warning("image %s failed: %s", url, e)


def write_show(root: Path, show: str, *, plot="", poster_url=None, fanart_url=None,
               studio="", uid_type="", uid="") -> Path:
    d = root / safe(show)
    d.mkdir(parents=True, exist_ok=True)
    nfo = d / "tvshow.nfo"
    if not nfo.exists():
        nfo.write_text(
            "<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<tvshow>\n"
            f"  <title>{_x(show)}</title>\n  <plot>{_x(plot)}</plot>\n  <studio>{_x(studio)}</studio>\n"
            f"  <genre>{_x(studio)}</genre>\n"
            f"  <uniqueid type=\"{_x(uid_type)}\" default=\"true\">{_x(uid)}</uniqueid>\n</tvshow>\n",
            encoding="utf-8")
    fetch_image(poster_url, d / "poster.jpg")
    fetch_image(fanart_url, d / "fanart.jpg")
    return d


def write_episode(show_dir: Path, *, uid_type, uid, title, plot, published: datetime,
                  runtime_s, stream_url, thumb_url, studio, file_title=None, number=None) -> Path:
    """Writes the .strm, its NFO (title + description shown in Jellyfin/Infuse) and thumbnail.
    Gets the season's next number unless `number` is given, so add videos oldest first."""
    sdir = show_dir / f"Season {published.year}"
    if not sdir.exists():
        sdir.mkdir(parents=True)
        (sdir / "season.nfo").write_text(
            "<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<season>\n"
            f"  <title>{published.year}</title>\n  <seasonnumber>{published.year}</seasonnumber>\n</season>\n",
            encoding="utf-8")
    episode = number or next_number(sdir)
    base = _name(published.year, episode, f"{safe(file_title or title, 100)} [{uid}]")
    (sdir / f"{base}.strm").write_text(stream_url + "\n", encoding="utf-8")
    runtime = f"  <runtime>{max(1, round(runtime_s / 60))}</runtime>\n" if runtime_s else ""
    (sdir / f"{base}.nfo").write_text(
        "<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<episodedetails>\n"
        f"  <title>{_x(title)}</title>\n  <plot>{_x(plot)}</plot>\n"
        f"  <aired>{published:%Y-%m-%d}</aired>\n  <premiered>{published:%Y-%m-%d}</premiered>\n"
        f"  <season>{published.year}</season>\n  <episode>{episode}</episode>\n{runtime}"
        f"  <studio>{_x(studio)}</studio>\n"
        f"  <uniqueid type=\"{_x(uid_type)}\" default=\"true\">{_x(uid)}</uniqueid>\n</episodedetails>\n",
        encoding="utf-8")
    fetch_image(thumb_url, sdir / f"{base}-thumb.jpg")
    return sdir / f"{base}.strm"


_EP = re.compile(r"<episode>\d+</episode>")
_AIRED = re.compile(r"<aired>([\d-]+)</aired>")
# "S2026E12 -- Title [id]", or "Show S2026E101 - Title [id]" from an earlier version
_FIXED = re.compile(r"^(?!\d{4}-\d\d-\d\d_)(?:.*? )??S\d{4}E(\d+) --? ")
_DATED = re.compile(r"^\d{4}-\d\d-\d\d_\d{4} - ")
_number_lock = threading.Lock()


def _name(year, number: int, rest: str) -> str:
    # " -- " because "S2026E12 - E3 recap" would read as episodes 12 to 3
    return f"S{year}E{number} -- {rest}"


def fixed_number(path) -> int | None:
    """The permanent episode number in a file name, if it has one."""
    m = _FIXED.match(Path(path).name)
    return int(m.group(1)) if m else None


def _use_number(season_dir: Path, number: int):
    key = f"number:{season_dir.relative_to(config.LIBRARY_DIR)}"
    db.set_setting(key, max(number, int(db.get_setting(key) or 0)))


def next_number(season_dir: Path) -> int:
    """A number this season has never used, even for a video that's gone since."""
    with _number_lock:
        used = [fixed_number(p) or 0 for p in season_dir.glob("*.strm")]
        n = max([int(db.get_setting(f"number:{season_dir.relative_to(config.LIBRARY_DIR)}") or 0), *used]) + 1
        _use_number(season_dir, n)
        return n


def _rename(strm: Path, target_dir: Path, number: int) -> Path:
    """Move an episode's files to `target_dir` under a new number, and update our records."""
    year = target_dir.name.removeprefix("Season ")
    rest = _DATED.sub("", strm.stem) if _DATED.match(strm.stem) else _FIXED.sub("", strm.stem)
    new = target_dir / f"{_name(year, number, rest)}.strm"
    nfo = strm.with_name(strm.stem + ".nfo")
    if nfo.exists():
        nfo.write_text(_EP.sub(f"<episode>{number}</episode>", nfo.read_text(encoding="utf-8"), count=1), encoding="utf-8")
        nfo.rename(new.with_name(new.stem + ".nfo"))
    thumb = strm.with_name(strm.stem + "-thumb.jpg")
    if thumb.exists():
        thumb.rename(new.with_name(new.stem + "-thumb.jpg"))
    strm.rename(new)
    db.q("UPDATE items SET path=? WHERE path=?", (str(new), str(strm)))
    db.q("UPDATE twitch SET live_path=? WHERE live_path=?", (str(new), str(strm)))
    return new


def fix_names(root: Path) -> int:
    """Give files named by date (older versions) permanent numbers, keeping the number each
    one has now so watch progress stays with it. Returns how many were renamed."""
    renamed = 0
    for season in root.glob("*/*/Season */"):
        files = sorted(season.glob("*.strm"))
        used = {fixed_number(p) for p in files} - {None}
        dated = [p for p in files if _DATED.match(p.name)]
        if not dated:
            continue
        numbers = {}
        for p in dated:
            nfo = p.with_name(p.stem + ".nfo")
            m = _EP.search(nfo.read_text(encoding="utf-8")) if nfo.exists() else None
            n = int(re.search(r"\d+", m.group(0)).group(0)) if m else 0
            if n and n not in used:
                numbers[p] = n
                used.add(n)
        if used:
            _use_number(season, max(used))
        for p in dated:
            _rename(p, season, numbers.get(p) or next_number(season))
            renamed += 1
    return renamed


_PLAY = re.compile(r"^(?P<base>https?://\S+?)/play/(?P<src>yt|fp|twlive|tw)/(?P<id>[\w-]+?)(?:\.m3u8)?\s*$")


def stream_link(public_url: str, src: str, vid: str) -> str:
    return f"{public_url}/play/{src}/{vid}.m3u8"


def update_stream_links(root: Path, public_url: str) -> int:
    """Rewrite .strm files to the current link format (and PUBLIC_URL, if it changed)."""
    changed = 0
    for p in root.rglob("*.strm"):
        try:
            text = p.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        m = _PLAY.match(text)
        if not m:
            continue
        new = stream_link(public_url, m["src"], m["id"])
        if new != text:
            p.write_text(new + "\n", encoding="utf-8")
            changed += 1
    return changed


def remove_episode(strm_path: str) -> Path | None:
    """Delete an episode's .strm, .nfo and thumbnail. Returns its season folder."""
    p = Path(strm_path)
    if not p.name.endswith(".strm"):
        return None
    stem = p.name[:-len(".strm")]
    for f in (p, p.with_name(stem + ".nfo"), p.with_name(stem + "-thumb.jpg")):
        f.unlink(missing_ok=True)
    return p.parent


_RUNTIME = re.compile(r"<runtime>\d+</runtime>")


def set_runtime(strm_path: str, seconds: float) -> bool:
    """Set an episode's length (Jellyfin uses it to decide 'played' vs 'resume').
    Returns True if the NFO changed."""
    nfo = Path(strm_path).with_suffix(".nfo")
    if not nfo.exists() or seconds <= 0:
        return False
    text = nfo.read_text(encoding="utf-8")
    tag = f"<runtime>{max(1, round(seconds / 60))}</runtime>"
    new = _RUNTIME.sub(tag, text, count=1) if _RUNTIME.search(text) else \
        text.replace("</episodedetails>", f"  {tag}\n</episodedetails>")
    if new == text:
        return False
    nfo.write_text(new, encoding="utf-8")
    return True


def merge_show(root: Path, old_name: str, new_dir: Path) -> dict:
    """Move every episode of show `old_name` into `new_dir` (same season folders) under new
    numbers, oldest first, and delete the old show. Returns {old .strm path: new .strm path}."""
    import shutil
    old_dir = root / safe(old_name)
    moved = {}
    if not old_dir.is_dir() or old_dir.resolve() == new_dir.resolve():
        return moved

    def aired(p):
        nfo = p.with_name(p.stem + ".nfo")
        m = _AIRED.search(nfo.read_text(encoding="utf-8")) if nfo.exists() else None
        return (m.group(1) if m else "", fixed_number(p) or 0, p.name)
    for season in old_dir.glob("Season *"):
        target = new_dir / season.name
        target.mkdir(parents=True, exist_ok=True)
        if (season / "season.nfo").exists() and not (target / "season.nfo").exists():
            shutil.move(str(season / "season.nfo"), str(target / "season.nfo"))
        for f in sorted(season.glob("*.strm"), key=aired):
            moved[str(f)] = str(_rename(f, target, next_number(target)))
    shutil.rmtree(old_dir, ignore_errors=True)
    return moved


def remove_patreon() -> int:
    """Clean up after the removed Patreon section: its episodes, records and empty folders.
    Files that tube-bridge didn't create are left alone."""
    rows = db.q("SELECT path FROM items WHERE source='pt'")
    for r in rows:
        if r["path"]:
            remove_episode(r["path"])
    db.q("DELETE FROM items WHERE source='pt'")
    db.q("DELETE FROM settings WHERE key LIKE 'pt\\_%' ESCAPE '\\'")
    db.q("DROP TABLE IF EXISTS pt_links")
    root = config.LIBRARY_DIR / "patreon"
    ours = {"season.nfo", "tvshow.nfo", "poster.jpg", "fanart.jpg"}
    if rows and root.is_dir():
        for d in [*root.glob("*/Season *"), *root.glob("*"), root]:
            if d.is_dir() and {p.name for p in d.iterdir()} <= ours:
                for p in d.iterdir():
                    p.unlink()
                d.rmdir()
    return len(rows)
