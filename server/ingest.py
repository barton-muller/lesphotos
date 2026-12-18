"""
Getting files into the index: scanning folders, receiving uploads, and
attaching thumbnails. Nothing here decodes an image or a video.

A photo's thumbnail and preview come from one of three places:
  1. the phone that uploaded it (sent along with the upload),
  2. the NAS's own thumbnails, if it made some (platform_hosts.py),
  3. later, from any client that can decode it (GET /pending, then PUT).
Until then the photo is listed with thumb=0 and clients show a placeholder.

The cache files are always called thumb.webp and preview.webp, whatever
format they hold (WebP or JPEG; clients sniff it). The fixed name lets
Synology Photos be told to ignore our cache by excluding the .webp extension.
"""

import hashlib
import os
import shutil
import sys
import time
from pathlib import Path

import media_info
import motion
import platform_hosts
import store
import thumb_shards
from config import SIDECAR_DIRNAME
from moment_dates import moment_sort_date

DERIVATIVES = {"thumb": ("thumb.webp", 2 << 20), "preview": ("preview.webp", 12 << 20)}
BATCH = 200


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def rel_path(library, path: Path) -> str:
    return path.relative_to(library.photos_root).as_posix()


def walk(root: Path):
    """(path, stat) of every photo/video below root, skipping our sidecar,
    dot-folders and host bookkeeping folders."""
    try:
        entries = os.scandir(root)
    except OSError:
        return
    with entries:
        for e in entries:
            if e.name.startswith(".") or e.name in platform_hosts.IGNORED_DIRNAMES:
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    yield from walk(Path(e.path))
                elif e.is_file(follow_symlinks=False) and media_info.is_media(Path(e.name)):
                    yield Path(e.path), e.stat()
            except OSError:
                continue


# ---------------------------------------------------------------------------
# Registering one file
# ---------------------------------------------------------------------------

def register(conn, library, path: Path, st, known_hash=None, mirrors=None):
    """
    Bring one file's row up to date. Returns its photo_id, or None when the
    file is a byte-identical copy of a photo that is already somewhere else
    (listed in `duplicates`, not indexed twice).
    """
    rel = rel_path(library, path)
    row = conn.execute(
        "SELECT p.content_hash, p.photo_id, m.mtime_ns, m.size FROM photos p "
        "LEFT JOIN media m USING (content_hash) WHERE p.path = ?", (rel,)
    ).fetchone()
    if row and row["mtime_ns"] == st.st_mtime_ns and row["size"] == st.st_size:
        return row["photo_id"]

    h = known_hash or sha256_of(path)
    same = conn.execute("SELECT path, photo_id FROM photos WHERE content_hash = ?", (h,)).fetchone()

    if same and same["path"] != rel:
        if (library.photos_root / same["path"]).exists():
            conn.execute("INSERT OR REPLACE INTO duplicates (path, content_hash) VALUES (?, ?)", (rel, h))
            return None
        # Moved outside the app (e.g. in Finder): same photo, new place.
        if row:
            forget(conn, library, row["content_hash"])
        conn.execute("UPDATE photos SET path = ? WHERE content_hash = ?", (rel, h))
        folder = str(Path(rel).parent)
        conn.execute(
            "UPDATE media SET folder = ?, moment_date = ?, mtime_ns = ?, size = ? WHERE content_hash = ?",
            (folder, moment_sort_date(folder), st.st_mtime_ns, st.st_size, h),
        )
        store.touch(conn, h)
        return same["photo_id"]

    if row and row["content_hash"] != h:
        # Same path, new contents (edited in place). Keep the id and the
        # favourite; drop the old facts and thumbnails.
        photo_id = row["photo_id"]
        conn.execute("DELETE FROM media WHERE content_hash = ?", (row["content_hash"],))
        conn.execute("DELETE FROM thumb_shard_members WHERE content_hash = ?", (row["content_hash"],))
        conn.execute("UPDATE photos SET content_hash = ? WHERE path = ?", (h, rel))
        shutil.rmtree(library.cache_root / photo_id, ignore_errors=True)
    elif row:
        photo_id = row["photo_id"]
    else:
        ids, favs = mirrors or ({}, set())
        photo_id = ids.get(h) or _new_id()
        conn.execute(
            "INSERT INTO photos (content_hash, path, favorite, photo_id) VALUES (?, ?, ?, ?)",
            (h, rel, 1 if h in favs else 0, photo_id),
        )

    info = media_info.probe(path)
    folder = str(Path(rel).parent)
    conn.execute(
        "INSERT INTO media (content_hash, mtime_ns, size, taken_at, width, height, is_video, "
        "duration, derived, motion_kind, motion_offset, moment_date, folder, changed_seq) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(content_hash) DO UPDATE SET "
        "mtime_ns=excluded.mtime_ns, size=excluded.size, taken_at=excluded.taken_at, "
        "width=excluded.width, height=excluded.height, is_video=excluded.is_video, "
        "duration=excluded.duration, motion_kind=excluded.motion_kind, "
        "motion_offset=excluded.motion_offset, moment_date=excluded.moment_date, "
        "folder=excluded.folder, changed_seq=excluded.changed_seq",
        (h, st.st_mtime_ns, st.st_size, info["taken_at"], info["width"], info["height"],
         info["is_video"], info["duration"], _has_thumb(library, photo_id),
         info["motion_kind"], info["motion_offset"], moment_sort_date(folder), folder,
         store.next_seq(conn)),
    )
    conn.execute("DELETE FROM failed_reads WHERE path = ?", (rel,))
    if not _has_thumb(library, photo_id):
        borrow_host_thumbs(conn, library, path, photo_id, h)
    return photo_id


def _new_id():
    import uuid
    return str(uuid.uuid4())


def _has_thumb(library, photo_id) -> int:
    return int((library.cache_root / photo_id / "thumb.webp").is_file())


def forget(conn, library, content_hash):
    """A photo is gone from disk: drop it and leave a tombstone for clients."""
    row = conn.execute(
        "SELECT p.photo_id, m.motion_kind, m.motion_path FROM photos p "
        "LEFT JOIN media m USING (content_hash) WHERE p.content_hash = ?", (content_hash,)
    ).fetchone()
    if not row:
        return
    conn.execute("INSERT OR REPLACE INTO tombstones (photo_id, seq) VALUES (?, ?)",
                 (row["photo_id"], store.next_seq(conn)))
    for table in ("media", "photos", "thumb_shard_members"):
        conn.execute(f"DELETE FROM {table} WHERE content_hash = ?", (content_hash,))
    if row["motion_kind"] == "apple" and row["motion_path"]:
        # Its clip was hidden as part of a pair: show it again on its own.
        clip = conn.execute("SELECT content_hash FROM photos WHERE path = ?", (row["motion_path"],)).fetchone()
        if clip:
            conn.execute("UPDATE media SET is_motion_clip = 0 WHERE content_hash = ?", (clip[0],))
            store.touch(conn, clip[0])
    shutil.rmtree(library.cache_root / row["photo_id"], ignore_errors=True)


# ---------------------------------------------------------------------------
# Thumbnails
# ---------------------------------------------------------------------------

def _sniff_ok(data: bytes) -> bool:
    return (data[:3] == b"\xff\xd8\xff"
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            or data[:8] == b"\x89PNG\r\n\x1a\n")


def _write(dest: Path, data: bytes):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)


def _thumb_ready(conn, library, photo_id, content_hash):
    """The thumbnail exists now: list it, add it to the bulk-download zips."""
    conn.execute("UPDATE media SET derived = 1 WHERE content_hash = ?", (content_hash,))
    store.touch(conn, content_hash)
    thumb_shards.assign_and_append(conn, library, content_hash, photo_id,
                                   library.cache_root / photo_id / "thumb.webp")


def borrow_host_thumbs(conn, library, path: Path, photo_id, content_hash) -> bool:
    found = platform_hosts.existing_thumbs(path)
    if not found:
        return False
    small, large = found
    out = library.cache_root / photo_id
    _write(out / "preview.webp", large.read_bytes())
    _write(out / "thumb.webp", small.read_bytes())
    _thumb_ready(conn, library, photo_id, content_hash)
    return True


def store_derivative(library, photo_id: str, kind: str, data: bytes, replace=False) -> bool:
    """
    A client sends a thumbnail or preview it made. Returns False if one is
    already there and replace was not asked for.
    """
    name, limit = DERIVATIVES[kind]
    if len(data) > limit or not _sniff_ok(data):
        raise ValueError("not a JPEG, WebP or PNG image of acceptable size")
    with store.writing(library) as conn:
        row = conn.execute("SELECT content_hash FROM photos WHERE photo_id = ?", (photo_id,)).fetchone()
        if not row:
            raise LookupError(photo_id)
        dest = library.cache_root / photo_id / name
        if dest.is_file() and not replace:
            return False
        _write(dest, data)
        if kind == "thumb":
            conn.execute("DELETE FROM thumb_shard_members WHERE content_hash = ?", (row[0],))
            _thumb_ready(conn, library, photo_id, row[0])
        else:
            store.touch(conn, row[0])
    return True


def pending(conn, limit=200) -> list[dict]:
    """Photos nobody has made a thumbnail for yet."""
    rows = conn.execute(
        "SELECT p.photo_id, p.path, m.is_video FROM media m JOIN photos p USING (content_hash) "
        "WHERE m.derived = 0 AND m.is_motion_clip = 0 AND p.path NOT LIKE 'trash/%' "
        "ORDER BY m.taken_at DESC LIMIT ?", (limit,)
    ).fetchall()
    return [{"id": r["photo_id"], "name": Path(r["path"]).name, "video": r["is_video"]} for r in rows]


def retry_host_thumbs(library) -> int:
    """The NAS makes its thumbnails some time after a file arrives: look again."""
    with store.reading(library) as conn:
        rows = conn.execute(
            "SELECT p.photo_id, p.path, p.content_hash FROM media m JOIN photos p USING (content_hash) "
            "WHERE m.derived = 0 AND m.is_motion_clip = 0"
        ).fetchall()
    found = [r for r in rows if platform_hosts.existing_thumbs(library.photos_root / r["path"])]
    if found:
        with store.writing(library) as conn:
            for r in found:
                borrow_host_thumbs(conn, library, library.photos_root / r["path"], r["photo_id"], r["content_hash"])
    return len(found)


# ---------------------------------------------------------------------------
# Live Photos: an Apple still and its .MOV share a content identifier
# ---------------------------------------------------------------------------

_STILL_EXTS = {".heic", ".heif", ".jpg", ".jpeg"}


def pair_motion(conn, library, folders):
    for folder in folders:
        rows = conn.execute(
            "SELECT p.content_hash, p.path, m.is_video FROM media m JOIN photos p USING (content_hash) "
            "WHERE m.folder = ? AND m.motion_kind IS NULL AND m.is_motion_clip = 0", (folder,)
        ).fetchall()
        stills = {}
        for r in rows:
            if not r["is_video"] and Path(r["path"]).suffix.lower() in _STILL_EXTS:
                cid = motion.apple_content_id(library.photos_root / r["path"])
                if cid:
                    stills[cid] = r
        if not stills:
            continue
        for r in rows:
            if r["is_video"] and Path(r["path"]).suffix.lower() in (".mov", ".mp4"):
                still = stills.get(motion.quicktime_content_id(library.photos_root / r["path"]))
                if still:
                    conn.execute("UPDATE media SET motion_kind = 'apple', motion_path = ? WHERE content_hash = ?",
                                 (r["path"], still["content_hash"]))
                    conn.execute("UPDATE media SET is_motion_clip = 1 WHERE content_hash = ?", (r["content_hash"],))
                    store.touch(conn, still["content_hash"])
                    store.touch(conn, r["content_hash"])


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def scan(library, root: Path | None = None, verbose=False) -> dict:
    """
    Index everything below root (default: the whole library). Unchanged
    files cost one stat and one indexed lookup. Files that vanished are
    forgotten afterwards (after, so a file moved elsewhere is seen as moved).
    """
    root = Path(root or library.photos_root)
    prefix = "" if root == library.photos_root else rel_path(library, root) + "/"
    t0 = time.monotonic()
    seen, changed = set(), []
    with store.reading(library) as conn:
        for path, st in walk(root):
            rel = rel_path(library, path)
            seen.add(rel)
            row = conn.execute(
                "SELECT m.mtime_ns, m.size FROM photos p JOIN media m USING (content_hash) WHERE p.path = ?",
                (rel,),
            ).fetchone()
            if row and row["mtime_ns"] == st.st_mtime_ns and row["size"] == st.st_size:
                continue
            if not row and conn.execute("SELECT 1 FROM duplicates WHERE path = ?", (rel,)).fetchone():
                continue
            changed.append((path, st))
        known = [r[0] for r in conn.execute(
            "SELECT path FROM photos WHERE substr(path, 1, ?) = ?", (len(prefix), prefix))]
    if verbose:
        print(f"{len(seen)} files, {len(changed)} new or changed", file=sys.stderr)

    mirrors = store.load_mirrors(library)
    failed = 0
    folders = set()
    for i in range(0, len(changed), BATCH):
        with store.writing(library) as conn:
            for path, st in changed[i:i + BATCH]:
                try:
                    register(conn, library, path, st, mirrors=mirrors)
                    folders.add(str(Path(rel_path(library, path)).parent))
                except Exception as e:
                    failed += 1
                    now = time.strftime("%Y-%m-%dT%H:%M:%S")
                    conn.execute(
                        "INSERT INTO failed_reads VALUES (?, ?, ?, ?) ON CONFLICT(path) DO UPDATE "
                        "SET error = excluded.error, last_seen_at = excluded.last_seen_at",
                        (rel_path(library, path), f"{type(e).__name__}: {e}", now, now),
                    )
        if verbose:
            print(f"  {min(i + BATCH, len(changed))}/{len(changed)}", file=sys.stderr)

    gone = [p for p in known if p not in seen and not (library.photos_root / p).exists()]
    with store.writing(library) as conn:
        for p in gone:
            row = conn.execute("SELECT content_hash FROM photos WHERE path = ?", (p,)).fetchone()
            if row:
                forget(conn, library, row[0])
        for (p,) in conn.execute("SELECT path FROM duplicates WHERE substr(path, 1, ?) = ?",
                                 (len(prefix), prefix)).fetchall():
            if p not in seen:
                conn.execute("DELETE FROM duplicates WHERE path = ?", (p,))
        pair_motion(conn, library, folders)
        if changed or gone:
            store.export_mirrors(conn)
    return {"seen": len(seen), "indexed": len(changed) - failed, "failed": failed,
            "forgotten": len(gone), "seconds": round(time.monotonic() - t0, 1)}


def register_paths(library, paths) -> int:
    """Index a few known files (from the watcher's notes)."""
    done, folders = 0, set()
    with store.writing(library) as conn:
        for path in paths:
            path = Path(path)
            try:
                if not path.resolve().is_relative_to(library.photos_root) or not path.is_file():
                    continue
                if SIDECAR_DIRNAME in path.parts or not media_info.is_media(path):
                    continue
                if register(conn, library, path, path.stat()):
                    done += 1
                    folders.add(str(Path(rel_path(library, path)).parent))
                elif not rel_path(library, path).startswith("trash/"):
                    # Already in the library under another name (the phone
                    # app and ReFra both backed it up): keep one.
                    today = time.strftime("%Y-%m-%d")
                    bin_ = library.photos_root / "trash" / "duplicates" / today
                    bin_.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(path), str(_free_name(bin_, path.name)))
            except OSError:
                continue
        pair_motion(conn, library, folders)
    if done:
        store.dirty(library)
    return done


def process_inbox(library) -> int:
    """
    The watcher (which runs as root, to read files the phone app wrote) moves
    new files into the library and leaves a note of their paths in
    .lesphotos/inbox/. Only the server writes the database.
    """
    inbox = library.sidecar / "inbox"
    if not inbox.is_dir():
        return 0
    total = 0
    for note in sorted(inbox.glob("*.txt")):
        try:
            paths = [line for line in note.read_text().splitlines() if line.strip()]
        except OSError:
            continue
        total += register_paths(library, paths)
        note.unlink(missing_ok=True)
    return total


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------

def incoming(library) -> Path:
    d = library.sidecar / "incoming"
    d.mkdir(parents=True, exist_ok=True)
    return d


def clean_incoming(library, max_age_s=86400):
    d = library.sidecar / "incoming"
    if not d.is_dir():
        return
    cutoff = time.time() - max_age_s
    for f in d.iterdir():
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def stage_derivative(library, sha: str, kind: str, data: bytes):
    """A thumbnail sent before its original: kept until the original arrives."""
    _, limit = DERIVATIVES[kind]
    if len(data) > limit or not _sniff_ok(data):
        raise ValueError("not a JPEG, WebP or PNG image of acceptable size")
    _write(incoming(library) / f"{sha}.{kind}", data)


def _free_name(folder: Path, name: str) -> Path:
    dest, n = folder / name, 1
    while dest.exists():
        dest = folder / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    return dest


def finish_upload(library, sha: str, tmp: Path, name: str, mtime: float | None,
                  device_id: str | None, local_id: str | None) -> dict:
    """
    The original arrived (already hash-checked). File it under YYYY/YYYY-MM/
    by its own date, index it, and attach the staged thumbnails.
    """
    staged = {k: incoming(library) / f"{sha}.{k}" for k in DERIVATIVES}
    with store.writing(library) as conn:
        found = conn.execute("SELECT photo_id FROM photos WHERE content_hash = ?", (sha,)).fetchone()
        if found:
            tmp.unlink(missing_ok=True)
            photo_id, duplicate = found[0], True
        else:
            if mtime:
                os.utime(tmp, (mtime, mtime))
            taken = media_info.probe(tmp)["taken_at"]
            folder = library.photos_root / taken[:4] / taken[:7]
            folder.mkdir(parents=True, exist_ok=True)
            dest = _free_name(folder, name)
            os.replace(tmp, dest)
            photo_id = register(conn, library, dest, dest.stat(), known_hash=sha)
            duplicate = False
            pair_motion(conn, library, [str(folder.relative_to(library.photos_root))])
        content_hash = sha
        for kind, f in staged.items():
            if f.is_file():
                target = library.cache_root / photo_id / DERIVATIVES[kind][0]
                if not target.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(f, target)
                    if kind == "thumb":
                        _thumb_ready(conn, library, photo_id, content_hash)
                f.unlink(missing_ok=True)
        if device_id and local_id:
            conn.execute("INSERT OR REPLACE INTO uploads VALUES (?, ?, ?)", (device_id, local_id, photo_id))
        path = conn.execute("SELECT path FROM photos WHERE photo_id = ?", (photo_id,)).fetchone()[0]
    if not duplicate:
        store.dirty(library)
    return {"id": photo_id, "path": path, "duplicate": duplicate}
