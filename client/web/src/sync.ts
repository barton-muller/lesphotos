// Keeping this browser's copy of the library in step with the server.
//
// The server numbers every change (seq). We remember the last number we have
// seen and ask for everything after it: on a quiet day that is one tiny
// request. The first sync on a device asks from 0 and gets the whole library
// in pages of 1,000 (about 250 bytes a photo, gzipped). Each page is written
// as it arrives, and the watermark saved with it, so an interrupted sync
// continues where it stopped.
//
// Thumbnails are separate: a tile fetches its own when it scrolls into view,
// and downloadAllThumbnails() fetches everything for offline use.

import { fetchChanges, fetchHead, thumbShardsUrl, thumbShardUrl, thumbUrl, type ChangeRow } from './api'
import { db, type CachedPhoto } from './db'
import { readStoredZip } from './miniZip'
import { formatBytes, hasRoomFor, requestPersistentStorage } from './storage'
import { invalidateThumbnail } from './thumbnails'

const APPROX_THUMB_BYTES = 20 * 1024
const SEQ_KEY = 'lesphotos-seq'
const EPOCH_KEY = 'lesphotos-epoch'

export class QuotaError extends Error {}

// A local IndexedDB failure, as opposed to a network or server problem.
export function isLocalStorageError(err: unknown): boolean {
  return (
    err instanceof Error &&
    (err.name === 'BulkError' ||
      err.name.includes('Dexie') ||
      /object store|IDBDatabase|QuotaExceededError|Blob\/File data/i.test(err.message))
  )
}

export interface SyncResult {
  added: number
  updated: number
  removed: number
  total: number
}

// "2024/09/x.jpg" is a phone-backup month folder: call it "2024-09", or every
// September would carry the same heading.
function folderName(folder: string): string {
  const parts = folder.split('/')
  const name = parts[parts.length - 1] ?? ''
  const parent = parts[parts.length - 2] ?? ''
  return /^\d{2}$/.test(name) && /^\d{4}$/.test(parent) ? `${parent}-${name}` : name
}

function toCached(r: ChangeRow): CachedPhoto {
  const path = r.path ?? ''
  const folder = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''
  return {
    id: r.id,
    path,
    moment: folderName(folder),
    momentPath: folder,
    momentDate: r.mdate ?? null,
    date: r.taken ?? '',
    favorite: r.fav ? 1 : 0,
    width: r.w ?? 0,
    height: r.h ?? 0,
    isVideo: r.video ? 1 : 0,
    duration: r.duration ?? null,
    hasMotion: r.motion ? 1 : 0,
    hasThumb: r.thumb ? 1 : 0,
  }
}

export async function syncTimeline(onProgress?: (done: number, total: number) => void): Promise<SyncResult> {
  void requestPersistentStorage()
  const head = await fetchHead()
  let since = Number(localStorage.getItem(SEQ_KEY) ?? 0)
  if (localStorage.getItem(EPOCH_KEY) !== head.epoch) {
    // The server's numbering started over (a new or rebuilt database), so
    // our watermark means nothing there: start from scratch. Thumbnails are
    // kept; photo ids survive a rebuild.
    await db.photos.clear()
    since = 0
    localStorage.setItem(EPOCH_KEY, head.epoch)
  }
  if (since === head.seq) return { added: 0, updated: 0, removed: 0, total: await db.photos.count() }

  const result = { added: 0, updated: 0, removed: 0, total: 0 }
  let done = 0
  for (;;) {
    const page = await fetchChanges(since)
    if (page.epoch !== head.epoch) throw new Error('the server database changed during sync; try again')
    const gone = page.rows.filter((r) => r.gone).map((r) => r.id)
    const live = page.rows.filter((r) => !r.gone).map(toCached)
    const existing = new Set((await db.photos.bulkGet(live.map((p) => p.id))).filter(Boolean).map((p) => p!.id))
    for (const p of live) {
      if (existing.has(p.id)) result.updated++
      else result.added++
    }
    await db.photos.bulkPut(live)
    if (gone.length) {
      result.removed += gone.length
      await db.photos.bulkDelete(gone)
    }
    // A photo whose thumbnail changed (a client just made one): refetch it.
    for (const p of live) if (p.hasThumb && existing.has(p.id)) invalidateThumbnail(p.id)
    since = page.next
    localStorage.setItem(SEQ_KEY, String(since))
    done += page.rows.length
    onProgress?.(done, Math.max(head.count, done))
    if (!page.more) break
  }
  result.total = await db.photos.count()
  return result
}

// Fetch the whole library again (keeps thumbnails). The escape hatch for
// "something looks wrong".
export async function forceFullSync(onProgress?: (done: number, total: number) => void): Promise<SyncResult> {
  localStorage.removeItem(EPOCH_KEY)
  localStorage.setItem(SEQ_KEY, '0')
  return syncTimeline(onProgress)
}

// A few hundred new thumbnails (about 10 MB) are fetched without asking.
const AUTO_DOWNLOAD_MAX = 500

export async function shouldAutoDownload(): Promise<boolean> {
  const have = new Set(await db.thumbnails.toCollection().primaryKeys())
  const ids = await db.photos.toCollection().primaryKeys()
  const missing = ids.filter((id) => !have.has(id)).length
  return missing > 0 && missing <= AUTO_DOWNLOAD_MAX
}

function imageBlob(data: Uint8Array<ArrayBuffer>): Blob {
  // Thumbnails are WebP or JPEG; a Blob without a type renders as nothing.
  const type = data[0] === 0xff && data[1] === 0xd8 ? 'image/jpeg' : 'image/webp'
  return new Blob([data], { type })
}

// Every thumbnail, for browsing offline. Bulk zips first (one request per 500
// photos), then single requests for whatever the zips did not have.
export async function downloadAllThumbnails(
  onProgress?: (done: number, total: number) => void,
  signal?: AbortSignal,
): Promise<{ downloaded: number; failed: number; total: number }> {
  const rows = await db.photos.orderBy('date').reverse().toArray()
  const have = new Set(await db.thumbnails.toCollection().primaryKeys())
  const need = rows.filter((r) => r.hasThumb && !have.has(r.id))
  const needIds = new Set(need.map((r) => r.id))

  const bytes = need.length * APPROX_THUMB_BYTES
  const { ok, info } = await hasRoomFor(bytes)
  if (!ok && info) {
    throw new QuotaError(
      `not enough browser storage: need ~${formatBytes(bytes)} more, ` +
        `${formatBytes(info.usageBytes)} of ${formatBytes(info.quotaBytes)} already used`,
    )
  }

  let done = 0
  let failed = 0
  const report = () => onProgress?.(done, need.length)

  // Shards, newest first. Each zip holds ~500 thumbnails named by photo id;
  // ones we do not need (already have, or photos since deleted) are skipped.
  try {
    const { shards } = await (await fetch(thumbShardsUrl(), { credentials: 'include', signal })).json()
    for (const s of [...shards].reverse() as { shard: number }[]) {
      if (!needIds.size || signal?.aborted) break
      const resp = await fetch(thumbShardUrl(s.shard), { credentials: 'include', signal })
      if (!resp.ok) continue
      const wanted = readStoredZip(await resp.arrayBuffer()).filter((e) => needIds.has(e.name))
      await db.thumbnails.bulkPut(wanted.map((e) => ({ id: e.name, blob: imageBlob(e.data) })))
      for (const e of wanted) {
        invalidateThumbnail(e.name)
        needIds.delete(e.name)
        done++
      }
      report()
    }
  } catch (err) {
    if (signal?.aborted) return { downloaded: done, failed, total: need.length }
    // No shards (offline, or an empty library): single requests cover it.
  }

  // The rest one by one, six at a time (the browser's per-server limit).
  const rest = need.filter((r) => needIds.has(r.id))
  let next = 0
  async function worker() {
    while (next < rest.length && !signal?.aborted) {
      const r = rest[next++]
      try {
        const resp = await fetch(thumbUrl(r.id), { credentials: 'include', signal })
        if (!resp.ok) throw new Error(String(resp.status))
        await db.thumbnails.put({ id: r.id, blob: await resp.blob() })
        invalidateThumbnail(r.id)
      } catch {
        if (signal?.aborted) return
        failed++
      }
      done++
      if (done % 50 === 0) report()
    }
  }
  await Promise.all(Array.from({ length: 6 }, worker))
  report()
  return { downloaded: done - failed, failed, total: need.length }
}
