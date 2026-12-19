"""
The HTTP API: one for the web app and the phone app alike. All under /api.

Every request except login, session and health needs a token, sent either as
"Authorization: Bearer <token>" (the phone) or as the auth-token cookie (the
browser, whose <img> and <video> tags cannot send headers). The token names
the user, and the user names the one library the request may touch: there
is no parameter anywhere that could name another library.

Endpoints, in the order a client uses them:

  POST /api/login                      {username, password} -> {token}
  GET  /api/changes/head               {seq, epoch, count}
  GET  /api/changes?since=N&limit=M    rows changed after N (the sync feed)
  GET  /api/moments                    one line per folder
  GET  /api/thumbs/shards[/{n}]        thumbnails in bulk, as zips
  GET  /api/photos/{id}/thumb|preview|original|play|compat|motion|info
  PUT  /api/photos/{id}/thumb|preview  a client made a missing thumbnail
  GET  /api/pending                    photos still without a thumbnail
  POST /api/photos/favorite|move|trash
  POST /api/moments | /api/moments/rename | /api/moments/merge
  POST /api/upload/check               which of these files do you have?
  PUT  /api/upload/{sha256}/thumb|preview, then PUT /api/upload/{sha256}
  POST /api/index                      rescan the folders
"""

import gzip
import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

import auth
import config
import ingest
import media_info
import mover
import mp4
import platform_hosts
import store
import thumb_shards
from moment_dates import moment_label

log = logging.getLogger("lesphotos")
SECRET = auth.load_secret(required=True)
VERSION = (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip() \
    if (Path(__file__).resolve().parent.parent / "VERSION").is_file() else "dev"
MAX_UPLOAD = int(os.environ.get("LESPHOTOS_MAX_UPLOAD", 20 << 30))
SHA = re.compile(r"^[0-9a-f]{64}$")
PRIVATE = {"Cache-Control": "private, max-age=31536000, immutable"}
NO_STORE = {"Cache-Control": "no-store"}


# ---------------------------------------------------------------------------
# Plumbing: who is asking, and turning results/errors into responses
# ---------------------------------------------------------------------------

def _token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.cookies.get("auth-token")


def _library(request: Request) -> config.Library:
    user = auth.user_for_token(SECRET, _token(request))
    if user is None:
        raise HTTPException(401, "not logged in")
    return auth.library_for(user)


def api(fn, body=False):
    """Wrap fn(request, library, body) -> dict|Response as a route handler.
    The work runs in a thread so slow disk never blocks other requests."""
    async def handler(request: Request):
        library = await run_in_threadpool(_library, request)
        data = None
        if body:
            try:
                data = await request.json()
            except ValueError:
                raise HTTPException(400, "body must be JSON")
            if not isinstance(data, dict):
                raise HTTPException(400, "body must be a JSON object")
        try:
            out = await run_in_threadpool(fn, request, library, data)
        except mover.Refused as e:
            raise HTTPException(409, str(e))
        except LookupError:
            raise HTTPException(404, "not found")
        except ValueError as e:
            raise HTTPException(400, str(e))
        if isinstance(out, Response):
            return out
        return _json(request, out)
    return handler


def _json(request: Request, data) -> Response:
    """JSON, gzipped when large: the change feed is ~250 bytes a photo and
    compresses about 5x, which matters on a phone over Tailscale."""
    body = json.dumps(data, separators=(",", ":")).encode()
    headers = dict(NO_STORE)
    if len(body) > 2048 and "gzip" in request.headers.get("accept-encoding", ""):
        body = gzip.compress(body, compresslevel=5)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
    return Response(body, media_type="application/json", headers=headers)


def _ids(data) -> list[str]:
    ids = data.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > 5000:
        raise ValueError("ids must be a list of photo ids")
    return ids


def _photo(library, photo_id: str):
    if not mover.UUID.match(photo_id):
        raise HTTPException(400, "invalid id")
    with store.reading(library) as conn:
        row = conn.execute(
            "SELECT p.*, m.* FROM photos p JOIN media m USING (content_hash) WHERE p.photo_id = ?",
            (photo_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "not found")
    return row


def _inside(library, path: Path) -> Path:
    """Re-check a path from our own database before reading it."""
    if not path.is_file() or not path.resolve().is_relative_to(library.photos_root):
        raise HTTPException(404, "not found")
    return path


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

async def login(request: Request):
    data = await request.json()
    def check():
        conn = auth.connect()
        try:
            return auth.authenticate(conn, str(data.get("username", "")), str(data.get("password", "")))
        finally:
            conn.close()
    user = await run_in_threadpool(check)
    if user is None:
        raise HTTPException(401, "wrong username or password")
    token = auth.mint_token(SECRET, user["id"], user["token_gen"])
    resp = JSONResponse({"ok": True, "username": user["name"], "token": token})
    resp.set_cookie("auth-token", token, max_age=auth.TOKEN_TTL_S, httponly=True, samesite="lax", path="/")
    return resp


async def session(request: Request):
    user = await run_in_threadpool(auth.user_for_token, SECRET, _token(request))
    if user is None:
        return JSONResponse({"authenticated": False}, headers=NO_STORE)
    return JSONResponse({"authenticated": True, "username": user["name"]}, headers=NO_STORE)


async def logout(request: Request):
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("auth-token", path="/")
    return resp


async def health(request: Request):
    return JSONResponse({"ok": True, "version": VERSION, "api": 2}, headers=NO_STORE)


# ---------------------------------------------------------------------------
# The change feed
# ---------------------------------------------------------------------------

def _row_json(r) -> dict:
    if r["is_motion_clip"] or r["path"].startswith("trash/"):
        return {"id": r["photo_id"], "seq": r["changed_seq"], "gone": 1}
    out = {
        "id": r["photo_id"], "seq": r["changed_seq"], "path": r["path"],
        "taken": r["taken_at"], "mdate": r["moment_date"],
        "w": r["width"], "h": r["height"], "size": r["size"],
        "fav": r["favorite"], "thumb": r["derived"],
    }
    label = moment_label(r["folder"] or "")
    if label:
        out["label"] = label
    if r["is_video"]:
        out["video"] = 1
        out["duration"] = r["duration"]
    if r["motion_kind"]:
        out["motion"] = 1
    return out


def changes_head(request, library, _):
    with store.reading(library) as conn:
        return store.head(conn)


def changes(request, library, _):
    """
    Every photo changed after `since`, in change order, plus tombstones for
    photos that are gone. A row with "gone": 1 means: drop it (deleted,
    trashed, or hidden as the video half of a Live Photo). Keep calling with
    since=next until more is false. If epoch differs from the one you have,
    the server's numbering started over: drop everything and sync from 0.
    """
    since = int(request.query_params.get("since", 0))
    limit = max(1, min(int(request.query_params.get("limit", 1000)), 5000))
    with store.reading(library) as conn:
        rows = conn.execute(
            "SELECT p.photo_id, p.path, p.favorite, m.* FROM media m JOIN photos p USING (content_hash) "
            "WHERE m.changed_seq > ? ORDER BY m.changed_seq LIMIT ?", (since, limit)
        ).fetchall()
        tombs = conn.execute(
            "SELECT photo_id, seq FROM tombstones WHERE seq > ? ORDER BY seq LIMIT ?", (since, limit)
        ).fetchall()
        epoch = store.epoch(conn)
    out = [_row_json(r) for r in rows] + [{"id": t["photo_id"], "seq": t["seq"], "gone": 1} for t in tombs]
    out.sort(key=lambda x: x["seq"])
    out = out[:limit]
    return {"epoch": epoch, "rows": out, "next": out[-1]["seq"] if out else since,
            "more": len(out) == limit}


def moments(request, library, _):
    with store.reading(library) as conn:
        rows = conn.execute(
            "SELECT m.folder, m.moment_date, COUNT(*) n, MAX(m.taken_at) newest, p.photo_id cover "
            "FROM media m JOIN photos p USING (content_hash) "
            "WHERE m.is_motion_clip = 0 AND m.folder NOT LIKE 'trash%' "
            "GROUP BY m.folder ORDER BY m.moment_date DESC"
        ).fetchall()
    return {"moments": [{"folder": r["folder"], "date": r["moment_date"], "label": moment_label(r["folder"]),
                         "count": r["n"], "cover": r["cover"]} for r in rows]}


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------

def _sniff_type(path: Path) -> str:
    with open(path, "rb") as f:
        head = f.read(12)
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:4] == b"\x89PNG":
        return "image/png"
    return "image/webp"


def derivative(kind):
    def get(request, library, _):
        photo_id = request.path_params["id"]
        if not mover.UUID.match(photo_id):
            raise HTTPException(400, "invalid id")
        f = library.cache_root / photo_id / ingest.DERIVATIVES[kind][0]
        if not f.is_file():
            raise HTTPException(404, "no thumbnail yet")
        return FileResponse(f, media_type=_sniff_type(f), headers={"Cache-Control": "private, max-age=86400"})
    return get


def put_derivative(kind):
    async def put(request: Request):
        library = await run_in_threadpool(_library, request)
        photo_id = request.path_params["id"]
        if not mover.UUID.match(photo_id):
            raise HTTPException(400, "invalid id")
        data = await request.body()
        replace = request.query_params.get("replace") == "1"
        try:
            stored = await run_in_threadpool(ingest.store_derivative, library, photo_id, kind, data, replace)
        except LookupError:
            raise HTTPException(404, "not found")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return JSONResponse({"ok": True, "stored": stored})
    return put


def original(request, library, _):
    row = _photo(library, request.path_params["id"])
    f = _inside(library, library.photos_root / row["path"])
    return FileResponse(f, headers=PRIVATE, filename=f.name, content_disposition_type="inline")


def play(request, library, _):
    """A video, with its index moved to the front if needed (see mp4.py)."""
    row = _photo(library, request.path_params["id"])
    f = _inside(library, library.photos_root / row["path"])
    parts = None
    if f.suffix.lower() in (".mp4", ".mov", ".m4v", ".3gp"):
        parts = mp4.play_layout(f, library.cache_root / row["photo_id"] / "play.moov")
    if parts is None:
        return FileResponse(f, headers=PRIVATE)
    mime = "video/quicktime" if f.suffix.lower() == ".mov" else "video/mp4"
    return _ranged(request, parts, mime)


def compat(request, library, _):
    row = _photo(library, request.path_params["id"])
    f = _inside(library, library.photos_root / row["path"])
    film = platform_hosts.existing_compat_video(f)
    if not film:
        raise HTTPException(404, "no compatible version")
    return FileResponse(film, media_type="video/mp4", headers=PRIVATE)


def motion_clip(request, library, _):
    """The moving half of a Live Photo (sibling .MOV) or Motion Photo (inside the JPEG)."""
    row = _photo(library, request.path_params["id"])
    if row["motion_kind"] == "apple" and row["motion_path"]:
        return FileResponse(_inside(library, library.photos_root / row["motion_path"]),
                            media_type="video/quicktime", headers=PRIVATE)
    if row["motion_kind"] == "google" and row["motion_offset"]:
        f = _inside(library, library.photos_root / row["path"])
        size = f.stat().st_size
        if 0 < row["motion_offset"] < size:
            return _ranged(request, [(f, row["motion_offset"], size - row["motion_offset"])], "video/mp4")
    raise HTTPException(404, "no motion")


def info(request, library, _):
    row = _photo(library, request.path_params["id"])
    f = _inside(library, library.photos_root / row["path"])
    return {"filename": f.name, "path": row["path"], "fileSize": row["size"], "width": row["width"],
            "height": row["height"], "isVideo": bool(row["is_video"]), "duration": row["duration"],
            "dateShot": row["taken_at"], **media_info.details(f)}


def _ranged(request: Request, parts, media_type: str):
    """Serve a file made of pieces of other files, with Range support."""
    total = sum(length for _, _, length in parts)
    start, end, status = 0, total - 1, 200
    rng = request.headers.get("range")
    if rng:
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m or (not m.group(1) and not m.group(2)):
            raise HTTPException(416, "bad range")
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
        else:
            start = max(0, total - int(m.group(2)))
        if start > end or start >= total:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
        status = 206

    def chunks():
        pos, want = start, end - start + 1
        for path, offset, length in parts:
            if pos >= length:
                pos -= length
                continue
            with open(path, "rb") as fh:
                fh.seek(offset + pos)
                left = min(length - pos, want)
                while left > 0:
                    chunk = fh.read(min(left, 1 << 18))
                    if not chunk:
                        return
                    left -= len(chunk)
                    want -= len(chunk)
                    yield chunk
            pos = 0
            if want <= 0:
                return

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1), **PRIVATE}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    return StreamingResponse(chunks(), status_code=status, media_type=media_type, headers=headers)


def pending(request, library, _):
    limit = max(1, min(int(request.query_params.get("limit", 200)), 1000))
    with store.reading(library) as conn:
        return {"pending": ingest.pending(conn, limit)}


def shards(request, library, _):
    with store.reading(library) as conn:
        return {"shards": thumb_shards.list_shards(conn, members=request.query_params.get("members") == "1")}


def shard_zip(request, library, _):
    n = int(request.path_params["n"])
    with store.reading(library) as conn:
        row = conn.execute("SELECT frozen FROM thumb_shards WHERE shard = ?", (n,)).fetchone()
    f = library.thumb_shards_dir / f"{n}.zip"
    if not row or not f.is_file():
        raise HTTPException(404, "not found")
    # A frozen zip never changes again; the open one still grows.
    headers = PRIVATE if row["frozen"] else NO_STORE
    return FileResponse(f, media_type="application/zip", headers=headers)


# ---------------------------------------------------------------------------
# Changes the user makes
# ---------------------------------------------------------------------------

def favorite(request, library, data):
    mover.set_favorite(library, _ids(data), bool(data.get("value")))
    return {"ok": True}


def move(request, library, data):
    n = mover.move(library, _ids(data), str(data.get("folder", "")))
    return {"ok": True, "moved": n}


def trash(request, library, data):
    return {"ok": True, "folder": mover.trash(library, _ids(data))}


def create_moment(request, library, data):
    folder = mover.create_moment(library, _ids(data), str(data.get("date", "")), str(data.get("label", "")))
    return {"ok": True, "folder": folder}


def rename_moment(request, library, data):
    folder = mover.rename_moment(library, str(data.get("folder", "")), str(data.get("label", "")),
                                 data.get("date") or None)
    return {"ok": True, "folder": folder}


def merge_moments(request, library, data):
    folders = data.get("folders")
    if not isinstance(folders, list):
        raise ValueError("folders must be a list")
    return {"ok": True, "folder": mover.merge_moments(library, [str(f) for f in folders], str(data.get("label", "")))}


# ---------------------------------------------------------------------------
# Upload (the phone app)
# ---------------------------------------------------------------------------

_DAY_SLACK = timedelta(hours=26)  # the phone's clock zone vs the camera's


def _same_photo(conn, name: str, taken: str):
    """
    A photo already in the library with this file name (or name-1, name-2 ...)
    taken within a day of `taken`. This is what recognises a phone's original
    when the library holds a copy with different bytes: a Google Takeout export
    rewrites the metadata, so the hash never matches.
    """
    stem, ext = os.path.splitext(name)
    if not stem or not ext:
        return None
    try:
        when = datetime.fromisoformat(taken).replace(tzinfo=None)  # wall time, like taken_at
    except (TypeError, ValueError):
        return None
    pattern = re.compile(rf"^{re.escape(stem)}(-\d+)?{re.escape(ext)}$", re.IGNORECASE)
    # Narrow by time first (indexed, a few dozen rows), then compare names in
    # Python. Matching the name in SQL scanned every path: ~90 ms a photo on
    # the Mac, about a second on the NAS. taken_at is always 19-character ISO,
    # so a string range is a time range. The + keeps SQLite off the
    # is_motion_clip index, which it otherwise prefers.
    lo = (when - _DAY_SLACK).isoformat(timespec="seconds")
    hi = (when + _DAY_SLACK).isoformat(timespec="seconds")
    for r in conn.execute(
        "SELECT p.photo_id, p.path FROM media m JOIN photos p USING (content_hash) "
        "WHERE m.taken_at BETWEEN ? AND ? AND +m.is_motion_clip = 0 AND p.path NOT LIKE 'trash/%'",
        (lo, hi),
    ):
        if pattern.match(r["path"].rsplit("/", 1)[-1]):
            return r["photo_id"]
    return None


def upload_check(request, library, data):
    """
    {"hashes": [sha256...]} -> {"have": {sha256: id}}
    {"device": d, "local": [local ids]} -> {"uploaded": {local id: id}}
    {"device": d, "named": [{"local", "name", "taken"}]} -> {"named": {local id: id}}
        the same photo by file name and capture time (local wall time), for
        copies whose bytes differ; a match is remembered for that device.
    """
    hashes = [h for h in data.get("hashes", []) if isinstance(h, str) and SHA.match(h)][:2000]
    local = [str(x) for x in data.get("local", [])][:5000]
    named = [n for n in data.get("named", []) if isinstance(n, dict)][:500]
    out = {"have": {}, "uploaded": {}, "named": {}}
    if named:
        with store.reading(library) as conn:
            for n in named:
                pid = _same_photo(conn, str(n.get("name", "")), str(n.get("taken", "")))
                if pid:
                    out["named"][str(n.get("local") or n.get("name"))] = pid
        device = str(data.get("device") or "")
        found = [(str(n["local"]), out["named"][str(n["local"])]) for n in named
                 if n.get("local") and str(n["local"]) in out["named"]]
        if device and found:
            with store.writing(library) as conn:
                conn.executemany("INSERT OR REPLACE INTO uploads VALUES (?, ?, ?)",
                                 [(device, loc, pid) for loc, pid in found])
    with store.reading(library) as conn:
        for i in range(0, len(hashes), 500):
            chunk = hashes[i:i + 500]
            q = ",".join("?" * len(chunk))
            for r in conn.execute(f"SELECT content_hash, photo_id FROM photos WHERE content_hash IN ({q})", chunk):
                out["have"][r[0]] = r[1]
        if data.get("device") and local:
            for i in range(0, len(local), 500):
                chunk = local[i:i + 500]
                q = ",".join("?" * len(chunk))
                for r in conn.execute(
                    f"SELECT u.local_id, u.photo_id FROM uploads u JOIN photos p ON p.photo_id = u.photo_id "
                    f"WHERE u.device_id = ? AND u.local_id IN ({q}) AND p.path NOT LIKE 'trash/%'",
                    [str(data["device"])] + chunk,
                ):
                    out["uploaded"][r[0]] = r[1]
    return out


async def upload_derivative(request: Request):
    library = await run_in_threadpool(_library, request)
    sha, kind = request.path_params["sha"], request.path_params["kind"]
    if not SHA.match(sha) or kind not in ingest.DERIVATIVES:
        raise HTTPException(400, "bad upload")
    data = await request.body()
    try:
        await run_in_threadpool(ingest.stage_derivative, library, sha, kind, data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return JSONResponse({"ok": True})


_SAFE_NAME = re.compile(r"^[^/\\\x00]{1,200}$")


async def upload(request: Request):
    """
    The original file as the request body, streamed to disk and hashed on
    the way. Query: name (file name), mtime (seconds, the phone's date for
    the file), device + local (the phone's own ids, for "is this backed up").
    """
    library = await run_in_threadpool(_library, request)
    sha = request.path_params["sha"]
    name = Path(request.query_params.get("name", "")).name
    if not SHA.match(sha) or not _SAFE_NAME.match(name) or name.startswith(".") \
            or not media_info.is_media(Path(name)):
        raise HTTPException(400, "bad upload")
    mtime = request.query_params.get("mtime")
    tmp = ingest.incoming(library) / f"{sha}.{os.urandom(4).hex()}.upload{Path(name).suffix.lower()}"
    h, size = hashlib.sha256(), 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, "too large")
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != sha:
            raise HTTPException(422, "contents do not match the hash")
        result = await run_in_threadpool(
            ingest.finish_upload, library, sha, tmp, name,
            float(mtime) if mtime else None,
            request.query_params.get("device"), request.query_params.get("local"),
        )
    finally:
        tmp.unlink(missing_ok=True)
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# Indexing, and the background loop
# ---------------------------------------------------------------------------

_scanning: dict[str, dict] = {}


def start_index(request, library, _):
    key = str(library.photos_root)
    if _scanning.get(key, {}).get("running"):
        return {"ok": True, "running": True}
    state = _scanning[key] = {"running": True, "started": time.time()}

    def run():
        try:
            state["result"] = ingest.scan(library)
        except Exception as e:
            log.exception("scan failed")
            state["error"] = str(e)
        finally:
            state["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "running": True}


def index_status(request, library, _):
    return _scanning.get(str(library.photos_root), {"running": False})


NIGHTLY_SCAN_HOUR = 4  # local time
_bad_libraries: dict[str, str] = {}


SHARD_CATCH_UP = 100  # thumbnails per 15 s tick: a few seconds of disk reads (~35 ms each cold), then the lock is free
_shards_complete: set[str] = set()
_shard_skips: dict[str, int] = {}  # rows with no thumbnail file; they stay first in the order


def _catch_up_shards(library):
    """Thumbnails that exist but are in no bulk-download zip (made by v1 code
    that skipped the zips) are added a few hundred at a time, so uploads are
    never held up for long. Every v2 path adds to the zips itself, so once a
    library is caught up this does nothing until the nightly scan re-checks."""
    key = str(library.photos_root)
    if key in _shards_complete:
        return
    with store.writing(library) as conn:
        done = thumb_shards.backfill(conn, library, limit=SHARD_CATCH_UP, offset=_shard_skips.get(key, 0))
    _shard_skips[key] = _shard_skips.get(key, 0) + done["skipped_no_thumb"]
    if done["backfilled"]:
        log.info("shards: added %s thumbnails for %s", done["backfilled"], key)
    if done["total_candidates"] < SHARD_CATCH_UP:
        _shards_complete.add(key)
        _shard_skips.pop(key, None)


def _background(stop: threading.Event):
    """Every 15 s: files the watcher dropped off, and the favourites/ids copies.
    Every 10 min: NAS-made thumbnails that appeared late, stale partial uploads.
    Once a night: a full scan, for files put straight into a library folder
    (Synology Photos backing up an iPhone into its own folder, a copy in Finder)."""
    tick = 0
    scanned_on = None
    while not stop.wait(15):
        try:
            conn = auth.connect()
            users = auth.list_users(conn)
            conn.close()
            today = time.strftime("%Y-%m-%d")
            nightly = time.localtime().tm_hour == NIGHTLY_SCAN_HOUR and scanned_on != today
            for user in users:
                library = auth.library_for(user)
                # One unreadable library (wrong permissions) must not stall the others.
                try:
                    if not library.photos_root.is_dir():
                        continue
                    ingest.process_inbox(library)
                    _catch_up_shards(library)
                    if tick % 40 == 0:
                        ingest.retry_host_thumbs(library)
                        ingest.clean_incoming(library)
                    if nightly and not _scanning.get(str(library.photos_root), {}).get("running"):
                        log.info("nightly scan of %s: %s", library.photos_root, ingest.scan(library))
                    _bad_libraries.pop(str(library.photos_root), None)
                except Exception as e:
                    key, msg = str(library.photos_root), f"{type(e).__name__}: {e}"
                    if _bad_libraries.get(key) != msg:  # log once, not every 15 s
                        log.error("library %s skipped: %s", key, msg)
                        _bad_libraries[key] = msg
            if nightly:
                scanned_on = today
                _shards_complete.clear()
                _shard_skips.clear()
            store.flush_mirrors()
        except Exception:
            log.exception("background loop")
        tick += 1


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    threading.Thread(target=_background, args=(stop,), daemon=True).start()
    yield
    stop.set()
    store.flush_mirrors()


routes = [
    Route("/login", login, methods=["POST"]),
    Route("/session", session),
    Route("/logout", logout, methods=["POST"]),
    Route("/health", health),
    Route("/changes/head", api(changes_head)),
    Route("/changes", api(changes)),
    Route("/moments", api(moments)),
    Route("/moments", api(create_moment, body=True), methods=["POST"]),
    Route("/moments/rename", api(rename_moment, body=True), methods=["POST"]),
    Route("/moments/merge", api(merge_moments, body=True), methods=["POST"]),
    Route("/photos/favorite", api(favorite, body=True), methods=["POST"]),
    Route("/photos/move", api(move, body=True), methods=["POST"]),
    Route("/photos/trash", api(trash, body=True), methods=["POST"]),
    Route("/photos/{id}/thumb", api(derivative("thumb"))),
    Route("/photos/{id}/preview", api(derivative("preview"))),
    Route("/photos/{id}/thumb", put_derivative("thumb"), methods=["PUT"]),
    Route("/photos/{id}/preview", put_derivative("preview"), methods=["PUT"]),
    Route("/photos/{id}/original", api(original)),
    Route("/photos/{id}/play", api(play)),
    Route("/photos/{id}/compat", api(compat)),
    Route("/photos/{id}/motion", api(motion_clip)),
    Route("/photos/{id}/info", api(info)),
    Route("/pending", api(pending)),
    Route("/thumbs/shards", api(shards)),
    Route("/thumbs/shards/{n:int}", api(shard_zip)),
    Route("/upload/check", api(upload_check, body=True), methods=["POST"]),
    Route("/upload/{sha}/{kind}", upload_derivative, methods=["PUT"]),
    Route("/upload/{sha}", upload, methods=["PUT"]),
    Route("/index", api(start_index), methods=["POST"]),
    Route("/index", api(index_status)),
]

_client = Path(os.environ.get("LESPHOTOS_CLIENT_DIST",
                              Path(__file__).resolve().parent.parent / "client" / "web" / "dist"))
mounts = [Mount("/api", routes=routes)]
if _client.is_dir():
    # Last: it answers every other path with the web app.
    mounts.append(Mount("/", StaticFiles(directory=_client, html=True)))

app = Starlette(routes=mounts, lifespan=lifespan)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
