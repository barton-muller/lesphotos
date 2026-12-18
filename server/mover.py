"""
The only code that moves files. Everything is addressed by photo id or by
folder (relative to the library root); paths from clients are checked to
stay inside the library.

A move never overwrites: a name already taken in the destination gets a
suffix (IMG_0001-1.jpg). The bytes of a file are never changed.
A Live Photo's .MOV always travels with its still.
"""

import re
import shutil
import time
from datetime import date
from pathlib import Path, PurePosixPath

import platform_hosts
import store
from config import SIDECAR_DIRNAME
from ingest import _free_name
from moment_dates import date_prefix_str, has_date_prefix, moment_sort_date

UUID = re.compile(r"^[0-9a-fA-F-]{36}$")


class Refused(Exception):
    """The request cannot be done as asked (bad name, missing photo...)."""


def check_folder(library, folder: str, allow_trash=False) -> Path:
    """A client-supplied folder -> absolute path inside this library."""
    p = PurePosixPath(folder)
    if p.is_absolute() or not folder or folder in (".", ""):
        raise Refused("invalid folder")
    if any(part.startswith(".") or part in platform_hosts.IGNORED_DIRNAMES or part == ".."
           for part in p.parts):
        raise Refused("invalid folder")
    if p.parts[0] == "trash" and not allow_trash:
        raise Refused("invalid folder")
    full = (library.photos_root / folder).resolve()
    if not full.is_relative_to(library.photos_root) or SIDECAR_DIRNAME in full.parts:
        raise Refused("invalid folder")
    return full


def clean_label(label: str) -> str:
    """A label becomes part of a folder name: one safe path component."""
    label = "-".join(str(label).split())
    if len(label) > 100 or label.startswith(".") or any(c in label for c in '/\\:*?"<>|'):
        raise Refused("invalid name")
    return label


def _moment_name(day: str, label: str) -> str:
    try:
        date.fromisoformat(day)
    except ValueError:
        raise Refused("date must be YYYY-MM-DD")
    label = clean_label(label)
    return f"{day}-{label}" if label else day


def _rows(conn, ids):
    bad = [i for i in ids if not UUID.match(i)]
    if bad or not ids:
        raise Refused("invalid photo ids")
    q = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT p.photo_id, p.content_hash, p.path, m.motion_kind, m.motion_path "
        f"FROM photos p JOIN media m USING (content_hash) WHERE p.photo_id IN ({q})", list(ids)
    ).fetchall()
    if len(rows) != len(set(ids)):
        raise Refused("some photos no longer exist")
    return rows


def _move_one(conn, library, content_hash, rel: str, dest_dir: Path) -> str:
    src = library.photos_root / rel
    if not src.is_file():
        raise Refused(f"missing on disk: {rel}")
    if src.parent == dest_dir:
        return rel
    dest = _free_name(dest_dir, src.name)
    shutil.move(str(src), str(dest))
    _move_host_artifacts(src, dest)
    new_rel = dest.relative_to(library.photos_root).as_posix()
    folder = str(PurePosixPath(new_rel).parent)
    st = dest.stat()
    conn.execute("UPDATE photos SET path = ? WHERE content_hash = ?", (new_rel, content_hash))
    conn.execute(
        "UPDATE media SET folder = ?, moment_date = ?, mtime_ns = ?, size = ? WHERE content_hash = ?",
        (folder, moment_sort_date(folder), st.st_mtime_ns, st.st_size, content_hash),
    )
    store.touch(conn, content_hash)
    return new_rel


def _move_host_artifacts(src: Path, dest: Path):
    """Take the NAS's own thumbnails along (they are keyed by file name)."""
    old = src.parent / "@eaDir" / src.name
    if old.is_dir():
        new = dest.parent / "@eaDir" / dest.name
        try:
            new.parent.mkdir(exist_ok=True)
            if not new.exists():
                shutil.move(str(old), str(new))
        except OSError:
            pass


def _remove_if_empty(folder: Path, library):
    """Remove a folder emptied by a move (host clutter does not count)."""
    while folder != library.photos_root and folder.is_relative_to(library.photos_root):
        try:
            for e in folder.iterdir():
                if e.name in platform_hosts.IGNORED_DIRNAMES and e.is_dir() and not any(e.iterdir()):
                    e.rmdir()
                elif e.name == ".DS_Store":
                    e.unlink()
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def move(library, ids, folder: str, allow_trash=False) -> int:
    """Move photos into a folder (created if needed). Returns how many moved."""
    dest = check_folder(library, folder, allow_trash)
    with store.writing(library) as conn:
        rows = _rows(conn, ids)
        sources = set()
        for r in rows:
            sources.add((library.photos_root / r["path"]).parent)
        dest.mkdir(parents=True, exist_ok=True)
        moved = 0
        for r in rows:
            new_rel = _move_one(conn, library, r["content_hash"], r["path"], dest)
            moved += new_rel != r["path"]
            if r["motion_kind"] == "apple" and r["motion_path"]:
                clip = conn.execute("SELECT content_hash, path FROM photos WHERE path = ?",
                                    (r["motion_path"],)).fetchone()
                if clip:
                    clip_rel = _move_one(conn, library, clip["content_hash"], clip["path"], dest)
                    conn.execute("UPDATE media SET motion_path = ? WHERE content_hash = ?",
                                 (clip_rel, r["content_hash"]))
        for s in sources:
            _remove_if_empty(s, library)
    return moved


def create_moment(library, ids, day: str, label: str) -> str:
    folder = f"{day[:4]}/{_moment_name(day, label)}"
    move(library, ids, folder)
    return folder


def trash(library, ids) -> str:
    today = time.strftime("%Y-%m-%d")
    folder = f"trash/{today[:4]}/{today}"
    move(library, ids, folder, allow_trash=True)
    return folder


def rename_moment(library, folder: str, label: str, day: str | None = None) -> str:
    """Rename a moment folder; a new date can move it to another year folder."""
    src = check_folder(library, folder)
    if not src.is_dir():
        raise Refused("moment no longer exists")
    if day:
        name = _moment_name(day, label)
        # Moments live in year folders; a new year means another year folder.
        year_folder = src.parent.name.isdigit() and len(src.parent.name) == 4
        parent = src.parent.parent / day[:4] if year_folder else src.parent
    else:
        label = clean_label(label)
        prefix = date_prefix_str(src.name)
        name = f"{prefix}-{label}" if has_date_prefix(src.name) and label else (label or prefix)
        parent = src.parent
    dest = parent / name
    if dest.exists():
        raise Refused("a moment with that name already exists")
    old_rel, new_rel = folder.rstrip("/"), dest.relative_to(library.photos_root).as_posix()
    with store.writing(library) as conn:
        parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)
        _rewrite_prefix(conn, old_rel, new_rel)
        _remove_if_empty(src.parent, library)
    return new_rel


def _rewrite_prefix(conn, old: str, new: str):
    """Every row under folder `old` now lives under `new`."""
    n = len(old) + 1
    rows = conn.execute(
        "SELECT p.content_hash, p.path FROM photos p WHERE substr(p.path, 1, ?) = ?", (n, old + "/")
    ).fetchall()
    for r in rows:
        path = new + r["path"][len(old):]
        folder = str(PurePosixPath(path).parent)
        conn.execute("UPDATE photos SET path = ? WHERE content_hash = ?", (path, r["content_hash"]))
        conn.execute("UPDATE media SET folder = ?, moment_date = ? WHERE content_hash = ?",
                     (folder, moment_sort_date(folder), r["content_hash"]))
        store.touch(conn, r["content_hash"])
    conn.execute(
        "UPDATE media SET motion_path = ? || substr(motion_path, ?) WHERE substr(motion_path, 1, ?) = ?",
        (new, n, n, old + "/"),
    )


def merge_moments(library, folders: list[str], label: str) -> str:
    """All photos of several moments into one, named after the earliest date."""
    if len(folders) < 2:
        raise Refused("pick at least two moments")
    paths = [check_folder(library, f) for f in folders]
    earliest = min(paths, key=lambda p: moment_sort_date(p.relative_to(library.photos_root).as_posix()) or "9999")
    prefix = date_prefix_str(earliest.name)
    if not has_date_prefix(earliest.name):
        prefix = time.strftime("%Y-%m-%d")
    label = clean_label(label)
    dest = earliest.parent / (f"{prefix}-{label}" if label else prefix)
    with store.reading(library) as conn:
        ids = []
        for p in paths:
            rel = p.relative_to(library.photos_root).as_posix()
            ids += [r[0] for r in conn.execute(
                "SELECT p.photo_id FROM photos p JOIN media m USING (content_hash) "
                "WHERE m.folder = ? AND m.is_motion_clip = 0", (rel,))]
    if not ids:
        raise Refused("those moments are empty")
    move(library, ids, dest.relative_to(library.photos_root).as_posix())
    return dest.relative_to(library.photos_root).as_posix()


def set_favorite(library, ids, value: bool):
    with store.writing(library) as conn:
        for r in _rows(conn, ids):
            conn.execute("UPDATE photos SET favorite = ? WHERE content_hash = ?", (int(value), r["content_hash"]))
            store.touch(conn, r["content_hash"])
    store.dirty(library)
