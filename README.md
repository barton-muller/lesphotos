<p align="center">
  <img src="docs/images/hero.jpg" alt="lesphotos: a lightweight, folder-based photo library with offline thumbnail scrolling, shown on a phone and a laptop" width="100%">
</p>

<h1 align="center">lesphotos</h1>

<p align="center">
  <b>A lightweight, folder-based photo library with offline thumbnail scrolling.</b>
</p>

<p align="center">
  <a href="https://barton-muller.github.io/lesphotos/"><b>Try the live demo</b></a> (runs entirely in your browser)
</p>

<p align="center">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-blue"></a>
  <img alt="About 50 MB of memory" src="https://img.shields.io/badge/memory-~50%20MB-orange">
  <img alt="Installable PWA" src="https://img.shields.io/badge/app-installable%20PWA-5a0fc8">
</p>

---

## What it is

**Low footprint.** One server process of about 35-40&nbsp;MB that never decodes a pixel:
thumbnails come from the phone that uploads a photo, from the NAS's own thumbnail files, or
from any client that is asked to make the missing ones. It runs on a 1&nbsp;GB Synology and
is meant to run on a 256&nbsp;MB one.

**Offline thumbnails.** Sync once, download the thumbnails (Profile, then *Download all*), and the
whole timeline lives in your browser's IndexedDB. Scrolling makes zero network requests and works
with no connection. Previews and originals are fetched only when you open a photo.

**File-system based.** A moment is a folder named `2026-03-15-Skiing`. The database and thumbnails
are a rebuildable cache stored inside the library (`.lesphotos/`), originals are never modified,
and renaming a moment in the app renames the folder on disk.

**One API for the web app and the phone app.** Both mirror the library's metadata from a
change feed (`/api/changes?since=N`), so a phone and a browser see the same thing and catch
up with one small request. The Android app is a fork of
[ReFra](https://github.com/IacobIonut01/ReFra) with a lesphotos provider; it backs up the
phone, sending the thumbnail with each photo. Photos can also arrive any other way that
writes files (Synology Photos' backup, SMB, rsync): an optional watcher files them by date.
Each user has their own library and there is no shared timeline or admin account.

## How it's set up

<p align="center">
  <img src="docs/images/setup.svg" alt="A phone or laptop syncs thumbnails from a server that reads plain photo folders" width="100%">
</p>

<table>
  <tr>
    <td width="20%"><img src="docs/images/phone-timeline.jpg" alt="Phone timeline grouped into moments"></td>
    <td width="20%"><img src="docs/images/phone-viewer.jpg" alt="Phone photo viewer"></td>
    <td width="60%"><img src="docs/images/desktop-timeline.jpg" alt="Desktop timeline with the year scrubber"></td>
  </tr>
</table>

<sub>Screenshots show a demo library of Wikimedia Commons and Unsplash photos; see [credits](docs/images/CREDITS.md).</sub>

### By the numbers

On the Synology DS124 (1&nbsp;GB RAM, one spinning disk), 29,290 photos:

| | |
|---|---|
| Memory, idle | **35 MB**, one process, no container |
| Memory, while a client lists the whole library | **~40 MB** (68 MB peak) |
| Whole-library listing | 30 pages of 1,000, **~0.17 s** each |
| Scrolling 60 screens | **0 network requests** once thumbnails are on the device |
| One thumbnail | ~50-60 ms over Tailscale |
| Disk overhead | **~5%** of your originals for thumbnails and previews |

### Quick start

```bash
uv sync
export LESPHOTOS_DATA_DIR=./server/data
uv run python server/manage.py add-user alice /path/to/alice/Photos
uv run python server/manage.py index alice
LESPHOTOS_SECRET=$(python3 -c 'import secrets;print(secrets.token_hex(32))') \
  uv run uvicorn app:app --port 8001 --app-dir server
uv run python tools/make_thumbs.py http://localhost:8001 alice   # thumbnails, on a computer
```

Then build the client (`cd client/web && npm install && npm run build`) and open
`http://localhost:8001`. Full details, including Synology deployment, are below and in
[deploy/README.md](deploy/README.md).

---

# Under the hood

The rest of this page is for people who want to know how it works, run it, or hack on it.

## How it works

```mermaid
flowchart TB
    subgraph NAS["NAS — Synology DS124 (1GB RAM, ARM)"]
        FS["&lt;user&gt;/Photos/<br/><b>originals — source of truth</b><br/>2026/2026-03-15-Skiing/"]
        CACHE[".lesphotos/cache/&lt;photo_id&gt;/<br/>thumb.webp · preview.webp"]
        DB[(".lesphotos/appdb.sqlite3<br/>path ↔ photo_id ↔ hash · stars<br/>change numbers · tombstones")]
        MIR[".lesphotos/ids.json · stars.json<br/><i>so a rebuild keeps ids and stars</i>"]
        AUTH[("auth.sqlite3<br/>accounts → photos_root")]
        API["app.py — Starlette + uvicorn<br/><b>the only resident process, ~35-40MB</b><br/>reads headers, never pixels"]
        W["watcher.py (root)<br/>files phone-backup arrivals<br/>by date, never opens the DB"]
        EA["@eaDir (Synology's own thumbnails)"]

        AUTH -- "token → which library" --> API
        API --> DB
        API --> MIR
        API -- "sendfile()" --> CACHE
        API -- "sendfile() + Range" --> FS
        EA -- "copied once" --> CACHE
        W -- "move + note in .lesphotos/inbox/" --> FS
    end

    subgraph WEB["Browser — React PWA"]
        WS["sync.ts: /changes?since=N"]
        IDB[("IndexedDB<br/>metadata · thumbnails on demand")]
    end

    subgraph PHONE["Android — ReFra fork"]
        RP["LesphotosProvider: /changes?since=N"]
        ROOM[("Room · image cache")]
        UP["backup: SHA-256, thumb + preview<br/>made on the phone, then the original"]
    end

    API -- "GET /api/changes" --> WS --> IDB
    API -- "GET /api/changes" --> RP --> ROOM
    UP -- "PUT /api/upload/{sha}/thumb|preview<br/>PUT /api/upload/{sha}" --> API
    WS -- "GET /api/pending → PUT thumb/preview" --> API
```

**The key properties:** a client asks only for what changed since the number it last saw,
and the server spends no memory or CPU on pixels. See
[v2-one-api.md](docs/decisions/v2-one-api.md) for every endpoint and what each side holds.

## Design choices

**Folders are moments.** A moment is a directory named `YYYY-MM-DD-Label`. No albums table,
no join — the filesystem already holds the answer, and it still makes sense in twenty years
with no software at all.

**`photo_id` is stable forever.** A UUID minted once per photo and kept across every
rename/move. Derivatives are keyed by it, so *moving a photo doesn't invalidate its
thumbnail*. This is why a rename is ~60ms rather than a full-library rescan.

**Nothing expensive runs on the NAS.** One uvicorn process. Dates, sizes and video lengths
come from file headers (`media_info.py`, `mp4.py`); decoding happens on phones and laptops,
which are far faster than the NAS anyway.

**Incremental by default.** A scan skips unchanged files on `(mtime, size)` without
opening them, and recognises a file moved outside the app by its bytes, keeping its id.

**Static files, plain HTTP.** Derivatives are served with `sendfile()` — Python never touches
image bytes — and cached `immutable` for a year. No WebSockets: the traffic is files, and HTTP
gives caching, range requests, and service workers for free.

**Originals are never modified.** No EXIF writes for app state. Stars live in appdb and are
mirrored to a plain-text `stars.json`; ids to `ids.json`. Videos whose index sits at the end
of the file are streamed with the index moved to the front on the fly (`/play`), without
touching the file.

**Each user has their own library, and no one is an admin.** Four accounts, four photo
folders, no cross-access — enforced structurally rather than by permission check: a
request's database and paths come from its token, and nothing can name another
user's library. A library's database, thumbnails and stars live *inside its own photos
folder* (`.lesphotos/`), so they travel with the photos they describe. See
[per-user-libraries.md](docs/decisions/per-user-libraries.md).

**Deleting is trash.** From the web app or the phone, a photo moves to `trash/<date>/` in the
library. Only `manage.py purge-trash` on the NAS deletes for good.

### Deliberate limitations

- **Video: originals are HEVC, with an H.264 fallback where the host provides one.**
  ~95% of the library is HEVC — Safari/iOS decode it natively, Firefox doesn't. The
  original is served untouched by default; if playback fails the client retries
  `/api/photos/{id}/compat`, which serves DSM's own transcode (720×960 against the original's
  1920×1440, so quality is preserved for everyone who didn't need the fallback). 1,663 of
  1,678 videos have one; the rest simply don't play in Firefox.
- **No shared/family library.** Each user has their own; a genuinely shared timeline
  would be real work (see [per-user-libraries.md](docs/decisions/per-user-libraries.md)).
- **Thumbnails are fetched as they scroll into view**; *Download all* makes the whole
  library offline. See [client-cache-scaling.md](docs/decisions/client-cache-scaling.md).
- **No location-based moment names** any more: they needed a 20 MB geographic index in the
  server's memory. They could come back on the client.

## Layout

```
server/
  app.py          the whole HTTP API (every endpoint is listed in its docstring)
                  and, in production, the built client itself
  store.py        the library database: schema, v1 migration, change numbers, mirrors
  ingest.py       scanning, upload, thumbnails received from clients, the inbox
  mover.py        moves, moments, trash: the only code that moves files
  media_info.py   dates, sizes and video length from file headers
  mp4.py          MP4 box reading, and the moov-first layout for streaming
  platform_hosts.py  Synology specifics (@eaDir thumbnails, H.264 copies)
  auth.py         users, scrypt passwords, signed revocable tokens
  watcher.py      files phone-backup arrivals by date (runs as root, no DB)
  manage.py       accounts, index, logout-everywhere, purge-trash (over SSH)
tools/            make_thumbs.py, Google Takeout import, geocoding
client/web/       React + Vite PWA
  src/sync.ts     the change feed into IndexedDB
  src/makeThumbs.ts   makes the thumbnails the server is missing
  src/Timeline.tsx    virtualized moment-grouped grid
docs/decisions/   why things are the way they are
```

## Running it

Deploying to the NAS is [deploy/README.md](deploy/README.md). For local development:

```bash
uv sync

# one account per person, each pointed at its own photos folder
export LESPHOTOS_DATA_DIR=./server/data
uv run python server/manage.py add-user alice ./server/data/photos/alice
uv run python server/manage.py index alice

# serve. LESPHOTOS_SECRET is required - the server refuses to start without
# it, because a random per-process value logs everyone out on restart.
LESPHOTOS_SECRET=$(python3 -c 'import secrets;print(secrets.token_hex(32))') \
  uv run uvicorn app:app --port 8001 --app-dir server

# client
cd client/web && npm install && npm run dev     # http://localhost:5173
```

`app:app` serves the API under `/api` and the built client at `/`. `vite.config.ts`
proxies `/api/*` to `:8001` so the browser sees one origin.

Service workers only activate in a production build — to test offline behaviour:

```bash
cd client/web && npm run build && npm run preview -- --port 4173
```

Tests: `uv run python -m pytest server/tests` and, in `client/web`, `npx playwright test`.

## Measured

On the DS124 with 29,290 photos (v2, 2026-12-18):

| | |
|---|---|
| server idle | **35 MB** RSS |
| after a client lists everything | ~39 MB RSS, 68 MB peak |
| one-off migration of the v1 database | ~90 MB peak |
| `/api/changes`, 1,000 rows | ~174 ms, ~240 KB before gzip |
| `/api/moments` (603 moments) | 0.33-0.42 s |
| one thumbnail | 50-64 ms over Tailscale |
| upload of a photo with its thumbnails | 0.93 s |
