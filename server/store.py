"""
One library's database: opening it, migrating it, and the change counter.

The database lives at <library>/.lesphotos/appdb.sqlite3 and is an index of
the folders, nothing more: delete it and a scan rebuilds it. Two things have
no other source and are mirrored to plain files next to it: favourites
(stars.json) and photo ids (ids.json).

Paths are stored relative to the library root ("2024/2024-06-12-x/IMG.jpg"),
so the library can move to another disk or machine without a rebuild.

Every change a client must hear about gets a new, unique `changed_seq` from
one counter (`meta.seq`). Clients ask for "everything after N". Deleted
photos leave a row in `tombstones` with their own seq, so that is heard too.
"""

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    content_hash TEXT PRIMARY KEY,      -- SHA-256 of the whole file
    path TEXT NOT NULL UNIQUE,          -- relative to the library root
    favorite INTEGER NOT NULL DEFAULT 0,
    photo_id TEXT                       -- permanent UUID, survives moves
);
CREATE TABLE IF NOT EXISTS media (
    content_hash TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    taken_at TEXT NOT NULL,             -- local wall time, ISO, no zone
    width INTEGER,
    height INTEGER,
    is_video INTEGER NOT NULL DEFAULT 0,
    duration REAL,                      -- seconds
    derived INTEGER NOT NULL DEFAULT 0, -- 1 once cache/<id>/thumb.webp exists
    motion_kind TEXT,                   -- 'apple' (sibling .MOV) or 'google' (embedded)
    motion_path TEXT,                   -- apple: relative path of the clip
    motion_offset INTEGER,              -- google: byte offset of the clip
    is_motion_clip INTEGER NOT NULL DEFAULT 0,  -- the hidden .MOV half of a pair
    moment_date TEXT,                   -- sort date of the folder, see moment_dates.py
    changed_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tombstones (photo_id TEXT PRIMARY KEY, seq INTEGER NOT NULL);
-- Files whose bytes are already in the library under another path. Not indexed
-- (one photo, one row), listed so nothing is silently ignored.
CREATE TABLE IF NOT EXISTS duplicates (path TEXT PRIMARY KEY, content_hash TEXT NOT NULL);
-- Which phone file became which photo, so a phone can tell what is backed up.
CREATE TABLE IF NOT EXISTS uploads (
    device_id TEXT NOT NULL, local_id TEXT NOT NULL, photo_id TEXT NOT NULL,
    PRIMARY KEY (device_id, local_id)
);
CREATE TABLE IF NOT EXISTS failed_reads (
    path TEXT PRIMARY KEY, error TEXT NOT NULL,
    first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS thumb_shards (
    shard INTEGER PRIMARY KEY, frozen INTEGER NOT NULL DEFAULT 0,
    member_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS thumb_shard_members (
    content_hash TEXT PRIMARY KEY, shard INTEGER NOT NULL, photo_id TEXT NOT NULL
);
"""

# Columns added after the first release; ALTER TABLE for older databases.
_MEDIA_COLUMNS = {
    "motion_kind": "TEXT", "motion_path": "TEXT", "motion_offset": "INTEGER",
    "is_motion_clip": "INTEGER NOT NULL DEFAULT 0", "moment_date": "TEXT",
    "changed_seq": "INTEGER NOT NULL DEFAULT 0", "folder": "TEXT",
}

INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_photo_id ON photos(photo_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_media_changed_seq_u ON media(changed_seq);
CREATE INDEX IF NOT EXISTS idx_media_folder ON media(folder);
CREATE INDEX IF NOT EXISTS idx_media_derived ON media(derived);
CREATE INDEX IF NOT EXISTS idx_tombstones_seq ON tombstones(seq);
CREATE INDEX IF NOT EXISTS idx_thumb_shard_members_shard ON thumb_shard_members(shard);
"""

SCHEMA_VERSION = "2"


class Conn(sqlite3.Connection):
    """A connection that knows its library (sqlite3.Connection has no __dict__)."""
    library = None


def connect(library) -> Conn:
    library.ensure_dirs()
    conn = sqlite3.connect(library.db_path, factory=Conn, timeout=30)
    conn.library = library
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-8000")  # 8 MB page cache, the server's main memory use
    conn.executescript(SCHEMA)
    if _get(conn, "schema") != SCHEMA_VERSION:
        _migrate(conn)
    return conn


def _get(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def _migrate(conn):
    """From the v1 layout: absolute paths, shared seqs, seq 0 rows."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(media)")}
    for col, decl in _MEDIA_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE media ADD COLUMN {col} {decl}")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(photos)")}
    if "photo_id" not in have:
        conn.execute("ALTER TABLE photos ADD COLUMN photo_id TEXT")

    absolute = conn.execute("SELECT COUNT(*) FROM photos WHERE path LIKE '/%'").fetchone()[0]
    root = _old_root(conn) if absolute else ""
    if absolute:
        inside = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE substr(path, 1, ?) = ?", (len(root), root)
        ).fetchone()[0]
        if inside < absolute * 0.5:
            raise RuntimeError(
                f"refusing to migrate {conn.library.db_path}: only {inside} of {absolute} "
                f"stored paths are under {root}. Was the library moved?"
            )
        n = len(root) + 1
        for table in ("photos", "failed_reads"):
            conn.execute(f"DELETE FROM {table} WHERE path LIKE '/%' AND substr(path, 1, ?) != ?", (len(root), root))
            conn.execute(f"UPDATE {table} SET path = substr(path, ?) WHERE path LIKE '/%'", (n,))
        conn.execute(
            "UPDATE media SET motion_path = substr(motion_path, ?) WHERE substr(motion_path, 1, ?) = ?",
            (n, len(root), root),
        )
        conn.execute("DELETE FROM media WHERE content_hash NOT IN (SELECT content_hash FROM photos)")

    for row in conn.execute("SELECT content_hash FROM photos WHERE photo_id IS NULL").fetchall():
        conn.execute("UPDATE photos SET photo_id = ? WHERE content_hash = ?", (str(uuid.uuid4()), row[0]))

    # folder and moment_date from the path, for every row (cheap: no file access).
    from moment_dates import moment_sort_date
    rows = conn.execute(
        "SELECT p.content_hash, p.path FROM photos p JOIN media m USING (content_hash)"
    ).fetchall()
    for r in rows:
        folder = str(Path(r["path"]).parent)
        conn.execute(
            "UPDATE media SET folder = ?, moment_date = ? WHERE content_hash = ?",
            (folder, moment_sort_date(folder), r["content_hash"]),
        )

    # Unique seqs: v1 gave whole groups one shared value, which made the
    # change feed skip rows at a page boundary. Renumber everything once.
    conn.execute("DROP INDEX IF EXISTS idx_media_changed_seq")
    conn.execute("DROP TABLE IF EXISTS temp.renumber")
    conn.execute(
        "CREATE TEMP TABLE renumber (content_hash TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID"
    )
    conn.execute(
        "INSERT INTO temp.renumber SELECT content_hash, ROW_NUMBER() OVER "
        "(ORDER BY changed_seq, rowid) FROM media"
    )
    conn.execute(
        "UPDATE media SET changed_seq = "
        "(SELECT n FROM temp.renumber r WHERE r.content_hash = media.content_hash)"
    )
    conn.execute("DROP TABLE temp.renumber")
    count = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
    _set(conn, "seq", count)
    # A new epoch tells every client its copy is from another numbering: start over.
    _set(conn, "epoch", uuid.uuid4().hex[:12])
    _set(conn, "schema", SCHEMA_VERSION)
    conn.executescript(INDEXES)
    conn.commit()
    export_mirrors(conn)


def _old_root(conn) -> str:
    """
    The library root the v1 paths were stored under, ending in "/". Usually
    this library's own root; if the library was moved (or copied), find the
    old root by asking which tail of a stored path exists here.
    """
    here = conn.library.photos_root
    for (path,) in conn.execute("SELECT path FROM photos WHERE path LIKE '/%' LIMIT 50"):
        parts = Path(path).parts
        for i in range(1, len(parts)):
            if (here / Path(*parts[i:])).is_file():
                return str(Path(*parts[:i])) + "/"
    return str(here) + "/"


def next_seq(conn) -> int:
    return conn.execute(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'seq' RETURNING CAST(value AS INTEGER)"
    ).fetchone()[0]


def touch(conn, content_hash):
    """Mark one photo as changed, so clients fetch it again."""
    conn.execute(
        "UPDATE media SET changed_seq = ? WHERE content_hash = ?", (next_seq(conn), content_hash)
    )


def epoch(conn) -> str:
    return _get(conn, "epoch")


def head(conn) -> dict:
    seq = int(_get(conn, "seq", 0))
    count = conn.execute(
        "SELECT COUNT(*) FROM media m JOIN photos p USING (content_hash) "
        "WHERE m.is_motion_clip = 0 AND p.path NOT LIKE 'trash/%'"
    ).fetchone()[0]
    return {"seq": seq, "epoch": epoch(conn), "count": count}


# One writer at a time per library. Reads never wait (WAL).
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


@contextmanager
def writing(library):
    with _locks_guard:
        lock = _locks.setdefault(str(library.photos_root), threading.Lock())
    with lock:
        conn = connect(library)
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


@contextmanager
def reading(library):
    conn = connect(library)
    try:
        yield conn
    finally:
        conn.close()


def export_mirrors(conn):
    """
    Plain-text copies of what the folders cannot tell us: favourites and ids.
    Keyed by content hash, so a rebuilt database can take both back.
    """
    side = conn.library.sidecar
    favs = {
        r["content_hash"]: {"path": r["path"], "favorite": True}
        for r in conn.execute("SELECT content_hash, path FROM photos WHERE favorite = 1")
    }
    _write_atomic(side / "stars.json", json.dumps(favs, indent=1, sort_keys=True))
    ids = {r["content_hash"]: r["photo_id"] for r in conn.execute("SELECT content_hash, photo_id FROM photos")}
    _write_atomic(side / "ids.json", json.dumps(ids, separators=(",", ":"), sort_keys=True))


_dirty: dict[str, object] = {}


def dirty(library):
    """Favourites or ids changed: rewrite the plain-text copies soon (see flush)."""
    _dirty[str(library.photos_root)] = library


def flush_mirrors():
    """Called by the server's background loop, so many quick changes cost one write."""
    while _dirty:
        _, library = _dirty.popitem()
        with writing(library) as conn:
            export_mirrors(conn)


def load_mirrors(library) -> tuple[dict, set]:
    """(hash -> photo_id, favourite hashes) from the plain-text copies."""
    ids, favs = {}, set()
    try:
        ids = json.loads((library.sidecar / "ids.json").read_text())
    except (OSError, ValueError):
        pass
    try:
        favs = set(json.loads((library.sidecar / "stars.json").read_text()))
    except (OSError, ValueError):
        pass
    return ids, favs


def _write_atomic(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)
