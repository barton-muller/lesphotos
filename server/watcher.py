"""
Moves photos that a phone backup app (e.g. Synology Photos) drops into a
watched folder into the library, filed under YYYY/YYYY-MM/ by their date.

Runs as root, separately from the server, for one reason: the backup app
writes files readable only by their owner, and only root can hand them to
the lesphotos group. It never touches the database. For every file it moves
it appends the new path to a note in <library>/.lesphotos/inbox/, which the
server picks up within 15 seconds and indexes.

A file whose bytes are already in the library (both the phone app and
ReFra backed it up) is moved to trash/duplicates/ by the server.

Polls every 10 s rather than using inotify: one dependency fewer, and a
backup folder that is emptied as it is read is cheap to list.
"""

import grp
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import auth
import ingest
import media_info

log = logging.getLogger("watcher")
GROUP = "lesphotos-service"
SYNOINDEX = "/usr/syno/bin/synoindex"


def _gid():
    try:
        return grp.getgrnam(GROUP).gr_gid
    except KeyError:
        return None


def _settled(path: Path, seconds=10) -> bool:
    """Not written to for a while: the phone has finished sending it."""
    try:
        return time.time() - path.stat().st_mtime > seconds
    except OSError:
        return False


def _note(library, paths, gid):
    inbox = library.sidecar / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    note = inbox / f"{time.time_ns()}.txt"
    note.write_text("".join(f"{p}\n" for p in paths))
    for f in (inbox, note):
        if gid is not None:
            os.chown(f, -1, gid)
    inbox.chmod(0o2775)
    note.chmod(0o664)


def _mkdirs(root: Path, folder: Path, gid):
    """Create folders the server (not root) can later move photos out of."""
    target, missing = folder, []
    while not folder.exists() and folder != root:
        missing.append(folder)
        folder = folder.parent
    for d in reversed(missing):
        d.mkdir()
        if gid is not None:
            os.chown(d, -1, gid)
        d.chmod(0o2775)
    # A folder an older watcher made as root without group write (2026-10..12
    # on the first NAS): the server could not move or trash anything in it.
    st = target.stat()
    if st.st_uid == 0 and not st.st_mode & 0o020:
        if gid is not None:
            os.chown(target, -1, gid)
        target.chmod(0o2775)


def handle(library, path: Path, gid) -> Path:
    taken = media_info.probe(path)["taken_at"]
    folder = library.photos_root / taken[:4] / taken[:7]
    _mkdirs(library.photos_root, folder, gid)
    dest = ingest._free_name(folder, path.name)
    shutil.move(str(path), str(dest))
    if gid is not None:
        os.chown(dest, -1, gid)
        dest.chmod(dest.stat().st_mode | 0o040)
    if Path(SYNOINDEX).exists():
        subprocess.run([SYNOINDEX, "-n", str(dest), str(path)], capture_output=True, timeout=30)
    log.info("moved %s -> %s", path, dest)
    return dest


def sweep(gid, skipped: set):
    conn = auth.connect()
    jobs = [(auth.library_for(u), Path(w)) for u in auth.list_users(conn)
            for w in auth.get_watch_paths(conn, u["name"])]
    conn.close()
    for library, watched in jobs:
        moved = []
        for path, _ in ingest.walk(watched):
            if path in skipped or not _settled(path):
                continue
            try:
                moved.append(handle(library, path, gid))
            except Exception:
                log.exception("could not file %s", path)
                skipped.add(path)
        if moved:
            _note(library, moved, gid)


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.umask(0o022)
    gid, skipped = _gid(), set()
    while True:
        sweep(gid, skipped)
        time.sleep(10)


if __name__ == "__main__":
    main()
