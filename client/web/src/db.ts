import Dexie, { type EntityTable } from 'dexie'

/**
 * This browser's copy of the library: one metadata row per photo (from the
 * server's change feed, see sync.ts), plus image data in separate tables so
 * reading the metadata never touches image bytes.
 *
 * Every 0|1 field is a number, not a boolean: IndexedDB cannot index
 * booleans, so .where('favorite').equals(1) would silently find nothing.
 */
export interface CachedPhoto {
  id: string // the server's permanent photo id
  path: string // relative to the library root, e.g. "2024/2024-06-12-leeds/IMG_1.jpg"
  moment: string // the folder's name, e.g. "2024-06-12-leeds" (headings parse this)
  momentPath: string // the folder, relative to the library root
  momentDate: string | null // the folder's sort date from the server
  date: string // capture time, local, ISO without zone
  favorite: 0 | 1
  width: number
  height: number
  isVideo: 0 | 1
  duration: number | null
  hasMotion: 0 | 1 // Live Photo / Motion Photo
  hasThumb: 0 | 1 // 0: the server has no thumbnail yet, show a placeholder
}
export type PhotoMeta = CachedPhoto

// Full-size images seen in the viewer, evicted oldest-first (fullres.ts).
export interface CachedFullRes {
  id: string
  blob: Blob
  lastAccessed: number
}

// A row exists once a thumbnail has been fetched; a missing one is fetched
// when its tile scrolls into view.
export interface CachedThumbnail {
  id: string
  blob: Blob
}

export const db = new Dexie('lesphotos') as Dexie & {
  photos: EntityTable<CachedPhoto, 'id'>
  fullres: EntityTable<CachedFullRes, 'id'>
  thumbnails: EntityTable<CachedThumbnail, 'id'>
}

// v10: the v2 server API. Photo ids are unchanged (thumbnails stay valid),
// but rows have a new shape, so the metadata is fetched again from scratch.
db.version(10)
  .stores({
    photos: 'id, moment, date, favorite',
    fullres: 'id, lastAccessed',
    thumbnails: 'id',
  })
  .upgrade(async (tx) => {
    await tx.table('photos').clear()
  })

// A cheap "something changed" signal for `photos`, bumped by every
// create/update/delete regardless of whether row COUNT changed. Timeline.tsx
// reads this table in chunks now (see its own comment) rather than through
// a single useLiveQuery(() => db.photos.toArray()), so it needs its own
// trigger to know when to re-read - a plain row count isn't enough, since a
// rename, favorite toggle, or hasMotion flip changes a row's contents
// without changing how many rows exist, and CLAUDE.md's own sync.ts
// diffing exists precisely to catch that class of change.
//
// Dexie's requestBuild change tracking (the same mechanism useLiveQuery
// subscribes to) requires the `dexie-observable` addon to be enabled, which
// this app doesn't use - so this is a plain manual counter driven by
// Dexie's synchronous per-write hooks, wrapped in Dexie's own event emitter
// so components can subscribe with useSyncExternalStore instead of
// useLiveQuery (which needs the addon to see table-level changes at all).
const photosVersionListeners = new Set<() => void>()
let photosVersionValue = 0

export function subscribePhotosVersion(listener: () => void): () => void {
  photosVersionListeners.add(listener)
  return () => photosVersionListeners.delete(listener)
}

export function getPhotosVersion(): number {
  return photosVersionValue
}

// Dexie's per-row hooks fire once per row even inside a bulkPut/bulkDelete,
// so a 26,000-row sync would otherwise mean 26,000 individual notifications.
// Coalesced with a "notify pending" flag instead: any number of hook firings
// within the same microtask queue collapse into one bump and one round of
// listener calls, since all any subscriber needs to know is "changed since
// I last read", not how many times or how.
let notifyScheduled = false
function scheduleBump() {
  if (notifyScheduled) return
  notifyScheduled = true
  queueMicrotask(() => {
    notifyScheduled = false
    photosVersionValue++
    for (const listener of photosVersionListeners) listener()
  })
}

db.photos.hook('creating', scheduleBump)
db.photos.hook('updating', scheduleBump)
db.photos.hook('deleting', scheduleBump)
