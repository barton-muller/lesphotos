# v2: one API for web and phone, no decoding on the NAS

**Status:** built on branch `v2` (2026-12-18). Replaces the FastAPI `api.py` / `indexer.py` /
`reorganize.py` server and the Immich-compatible spike.

## Why

- The phone app (a ReFra fork) and the web app spoke different dialects (Immich-shaped and
  `/lesphotos-api`), so every feature was built twice and behaved slightly differently.
- Decoding on the NAS (PIL, pillow-heif in a subprocess, ffmpeg) was the only thing that
  pushed a 1 GB Synology into swap, and the planned second server has 256 MB.
- Clients re-listed the library to find changes.

## The shape

One Starlette app (`server/app.py`): the API under `/api`, the built web client at `/`.
Every endpoint is listed in that module's docstring.

**Sync is a change feed.** Every change to a photo (new, moved, starred, thumbnail
arrived) gives it a new, unique number from `meta.seq`. Deleted, trashed and hidden
(the video half of a Live Photo) photos leave a row marked `gone: 1`.

```
GET /api/changes?since=N&limit=1000
-> {"epoch": "6d4d…", "rows": [...], "next": 1000, "more": true}

row: {"id", "seq", "path", "taken", "mdate", "w", "h", "size", "fav", "thumb",
      "label"?, "video"?, "duration"?, "motion"?}
gone: {"id", "seq", "gone": 1}
```

A client keeps `since` and `epoch`. It saves `next` after it has stored each page, so a
broken connection costs at most one page. A different `epoch` (database rebuilt or
migrated) means: list everything from 0 and drop what did not come back.

- `taken` is wall-clock time where the photo was taken, without a zone.
- `mdate` is the moment's sort date: its own day for `YYYY-MM-DD-Label`, the last day of
  the month for `YYYY-MM`, `YYYY-MM-Label` and `YYYY/MM`.
- `path` is relative to the library. The folder part is the moment.

**Moments are folders**, as before. `GET /api/moments` gives one line per folder (date,
label, count, cover). Changes go through `mover.py`:

| Request | Effect on disk |
|---|---|
| `POST /api/photos/move {ids, folder}` | files move; a clash gets `name-1.ext` |
| `POST /api/moments {ids, date, label}` | new folder `YYYY/YYYY-MM-DD-label`, files move into it |
| `POST /api/moments/rename {folder, label, date?}` | folder renamed (to another year if the date says so) |
| `POST /api/moments/merge {folders, label}` | earliest date wins |
| `POST /api/photos/trash {ids}` | files move to `trash/YYYY/YYYY-MM-DD/` |
| `POST /api/photos/favorite {ids, value}` | database and `stars.json` |

Nothing deletes from the web or the phone. `manage.py purge-trash <user> --older-than 30`
on the NAS does.

## Pixels

The server never decodes. A thumbnail (400 px) and preview (1400 px) reach
`.lesphotos/cache/<id>/` from one of:

1. **The uploading phone**: `PUT /api/upload/{sha}/thumb` and `/preview` before the original;
   the server attaches them when the original lands (staged in `incoming/`).
2. **Synology's `@eaDir`** (`SYNOPHOTO_THUMB_M` / `_XL`), copied as bytes when a file is
   indexed, and retried every 10 minutes for photos still without one (DSM makes them later).
3. **A client asked to**: `GET /api/pending` lists photos without; the client downloads the
   original, decodes, and `PUT /api/photos/{id}/thumb|preview`. Web: menu → *Make missing
   thumbnails*. ReFra: automatically, the first time such a photo is shown.
   Mac: `tools/make_thumbs.py`.

Files are always named `thumb.webp` / `preview.webp` even when they hold JPEG (from
`@eaDir`), so Synology Photos' "exclude webp" setting keeps hiding the cache. The type
is sniffed when served.

Metadata comes from headers: EXIF via PIL without decoding (pillow-heif only for HEIC
headers), and `mp4.py` for MP4/MOV (creation time, duration, size, rotation).
`ffmpeg -i` is only a fallback for other containers.

## Video

Phone videos usually store their index (`moov`) after the data, so a player has to read
the end of the file before it can start. `GET /api/photos/{id}/play` serves the same file
with the index moved to the front, assembled on the fly from byte ranges of the original
plus a rewritten index cached at `cache/<id>/play.moov`. The original is never changed.
`/compat` serves DSM's H.264 copy for browsers that cannot play HEVC.

## Upload (ReFra)

```
POST /api/upload/check {"device": d, "local": [ids]}   -> {"uploaded": {local: id}}
POST /api/upload/check {"hashes": [sha256]}            -> {"have": {sha: id}}
PUT  /api/upload/{sha}/preview, PUT /api/upload/{sha}/thumb
PUT  /api/upload/{sha}?name=&mtime=&device=&local=     (body: the file)
-> {"id", "path", "duplicate"}
```

The first check needs no hashing, so a phone that already backed up a file never reads
it again. The server hashes while streaming and refuses (422) a body that does not match
the hash in the URL. It files the photo under `YYYY/YYYY-MM/` by its date. There is no other upload
route.

**Both Synology Photos and ReFra backing up the same phone:** the same bytes are kept once.
Whichever arrives second is recognised by hash: ReFra's check answers "have" and nothing is
sent; a watcher arrival is moved to `trash/duplicates/`. This only holds if the bytes are
identical: ReFra reads files unredacted (`ACCESS_MEDIA_LOCATION`, `setRequireOriginal`) so
GPS is not stripped. If that permission is denied, ReFra's copy differs and both are kept.
Running only one of the two is simpler.

## What each side holds

**Server, in memory:** nothing per photo. SQLite's page cache (8 MB cap), Python and
Starlette. Measured 35 MB idle, ~39 MB after a client lists 29,290 photos, 68 MB peak.

**Server, on disk, per library** (`<library>/.lesphotos/`): `appdb.sqlite3` (photos, media,
tombstones, duplicates, uploads per device, thumbnail shards), `cache/<id>/`,
`stars.json`, `ids.json`, `inbox/`, `incoming/`, `thumb_shards/`. `auth.sqlite3` (accounts,
token generation for logout-everywhere) lives in the data dir.

**Web client:** IndexedDB rows (one per photo, keyed by id), thumbnails fetched as tiles
appear (or all at once via shards when asked), a bounded LRU of previews/originals,
`since` and `epoch` in localStorage.

**ReFra:** Room rows (`cloud_media`, one per photo, folder in `relativePath`), its own image
cache, `since` and `epoch` per account in SharedPreferences, and a device id. Moments
appear as albums; moving into an album moves the file on the server; a new album is a new
moment dated by its earliest photo.

## What went

FastAPI, `indexer.py` (decode), `reorganize.py`, `appdb/`, location-based name suggestions
(scipy k-d tree in server memory), offset-paged `/timeline`, the Immich-shaped API.
`tools/` keeps the Takeout import scripts and geocoding for later use (they still import
the v1 `appdb` module and need porting before they are run).
