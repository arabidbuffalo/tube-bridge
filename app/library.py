"""Writes a Jellyfin "Shows" library made of .strm files + NFO metadata + artwork.

Layout:
  <root>/<Show>/tvshow.nfo, poster.jpg, fanart.jpg
  <root>/<Show>/Season 2026/2026-12-18 - Title [id].strm (+ .nfo, -thumb.jpg)
"""
import logging
import re
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import httpx

from . import config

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
    Episode numbers are placeholders until renumber() orders the season by date, unless a
    fixed `number` is given. That also goes in the file name (S2026E101) instead of the date:
    Jellyfin merges files with the same date in their name into versions of one episode."""
    sdir = show_dir / f"Season {published.year}"
    if not sdir.exists():
        sdir.mkdir(parents=True)
        (sdir / "season.nfo").write_text(
            "<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<season>\n"
            f"  <title>{published.year}</title>\n  <seasonnumber>{published.year}</seasonnumber>\n</season>\n",
            encoding="utf-8")
    # date + time prefix keeps files in upload order, which renumber() relies on
    base = f"{published:%Y-%m-%d_%H%M} - {safe(file_title or title, 100)} [{uid}]"
    # number it by date among the season's episodes right away (Jellyfin may read it immediately)
    names = sorted({p.stem for p in sdir.glob("*.nfo") if p.name != "season.nfo"} | {base})
    episode = names.index(base) + 1
    if number:
        episode = number
        base = f"{safe(show_dir.name)} S{published.year}E{number} - {safe(file_title or title, 100)} [{uid}]"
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
_FIXED = re.compile(r"^(?!\d{4}-\d\d-\d\d_).* S\d{4}E(\d+) - ")


def fixed_number(path) -> int | None:
    """The permanent episode number in a file name, if it has one."""
    m = _FIXED.match(Path(path).name)
    return int(m.group(1)) if m else None


def renumber(season_dir: Path) -> int:
    """Numbers a season's episodes 1..N, oldest first (file names start with date+time).
    Returns how many NFO files changed."""
    nfos = sorted(p for p in season_dir.glob("*.nfo") if p.name != "season.nfo" and not fixed_number(p))
    changed = 0
    for i, p in enumerate(nfos, 1):
        text = p.read_text(encoding="utf-8")
        new = _EP.sub(f"<episode>{i}</episode>", text, count=1)
        if new != text:
            p.write_text(new, encoding="utf-8")
            changed += 1
    return changed


def renumber_all(root: Path) -> int:
    return sum(renumber(d) for d in root.glob("*/*/*/") if d.name.startswith("Season "))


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
    """Move every episode file of show `old_name` into `new_dir` (same season folders) and
    delete the old show. Returns {old .strm path: new .strm path}."""
    import shutil
    old_dir = root / safe(old_name)
    moved = {}
    if not old_dir.is_dir() or old_dir.resolve() == new_dir.resolve():
        return moved
    for season in old_dir.glob("Season *"):
        target = new_dir / season.name
        if not target.exists():
            target.mkdir(parents=True)
        if (season / "season.nfo").exists() and not (target / "season.nfo").exists():
            shutil.move(str(season / "season.nfo"), str(target / "season.nfo"))
        for f in season.iterdir():
            if f.name == "season.nfo":
                continue
            dest = target / f.name
            shutil.move(str(f), str(dest))
            if f.suffix == ".strm":
                moved[str(f)] = str(dest)
    shutil.rmtree(old_dir, ignore_errors=True)
    return moved


def remove_patreon() -> int:
    """Clean up after the removed Patreon section: its episodes, records and empty folders.
    Files that tube-bridge didn't create are left alone."""
    from . import db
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
