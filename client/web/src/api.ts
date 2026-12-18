// The server's HTTP API (server/app.py). The phone app uses the same one.
// Everything is addressed by photo id or by folder (relative to the library
// root); the server checks every folder stays inside the user's library.

const API = `${window.location.origin}/api`

// A 409 means "the server refused as asked": usually another device already
// moved or renamed the thing this screen still shows.
export function isStaleEditError(err: unknown): boolean {
  return err instanceof Error && /\(409\)/.test(err.message)
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`${API}${path}`, {
    method,
    credentials: 'include',
    cache: 'no-store',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!resp.ok) throw new Error(`${path} failed (${resp.status}): ${await resp.text()}`)
  return resp.json()
}

// ---------------------------------------------------------------------------
// The change feed
// ---------------------------------------------------------------------------

export interface Head {
  seq: number
  epoch: string
  count: number
}

// One row of GET /api/changes. `gone` rows (deleted, trashed, or the hidden
// video half of a Live Photo) carry only id and seq.
export interface ChangeRow {
  id: string
  seq: number
  gone?: 1
  path?: string
  taken?: string
  mdate?: string | null
  label?: string
  w?: number | null
  h?: number | null
  size?: number
  fav?: 0 | 1
  thumb?: 0 | 1
  video?: 1
  duration?: number | null
  motion?: 1
}

export interface ChangesPage {
  epoch: string
  rows: ChangeRow[]
  next: number
  more: boolean
}

export const fetchHead = () => call<Head>('GET', '/changes/head')
export const fetchChanges = (since: number, limit = 1000) =>
  call<ChangesPage>('GET', `/changes?since=${since}&limit=${limit}`)

// ---------------------------------------------------------------------------
// Changes the user makes
// ---------------------------------------------------------------------------

export const setFavorite = (ids: string[], value: boolean) =>
  call<{ ok: true }>('POST', '/photos/favorite', { ids, value })

export const trashPhotos = (ids: string[]) => call<{ ok: true; folder: string }>('POST', '/photos/trash', { ids })

export const movePhotos = (ids: string[], folder: string) =>
  call<{ ok: true; moved: number }>('POST', '/photos/move', { ids, folder })

export const createMoment = (ids: string[], label: string, date: string) =>
  call<{ ok: true; folder: string }>('POST', '/moments', { ids, label, date })

export const renameMoment = (folder: string, label: string, date?: string) =>
  call<{ ok: true; folder: string }>('POST', '/moments/rename', { folder, label, date: date ?? null })

export const mergeMoments = (folders: string[], label: string) =>
  call<{ ok: true; folder: string }>('POST', '/moments/merge', { folders, label })

export const runIndex = () => call<{ ok: true; running: boolean }>('POST', '/index')

// ---------------------------------------------------------------------------
// Images and videos. Plain URLs: the auth cookie goes along with <img>/<video>.
// ---------------------------------------------------------------------------

export const thumbUrl = (id: string) => `${API}/photos/${id}/thumb`
export const previewUrl = (id: string) => `${API}/photos/${id}/preview`
export const originalUrl = (id: string) => `${API}/photos/${id}/original`
export const playUrl = (id: string) => `${API}/photos/${id}/play`
export const compatUrl = (id: string) => `${API}/photos/${id}/compat`
export const motionUrl = (id: string) => `${API}/photos/${id}/motion`
export const thumbShardsUrl = () => `${API}/thumbs/shards`
export const thumbShardUrl = (shard: number) => `${API}/thumbs/shards/${shard}`

export interface PendingPhoto {
  id: string
  name: string
  video: 0 | 1
}

export const fetchPending = (limit = 100) =>
  call<{ pending: PendingPhoto[] }>('GET', `/pending?limit=${limit}`)

// Send a thumbnail or preview this browser made for a photo the server had none for.
export async function putDerivative(id: string, kind: 'thumb' | 'preview', blob: Blob): Promise<void> {
  const resp = await fetch(`${API}/photos/${id}/${kind}`, { method: 'PUT', credentials: 'include', body: blob })
  if (!resp.ok) throw new Error(`${kind} upload failed (${resp.status})`)
}

export interface MediaMetadata {
  filename: string
  path: string
  fileSize: number
  width: number | null
  height: number | null
  isVideo: boolean
  duration: number | null
  dateShot: string | null
  camera: string | null
  maker: string | null
  lens: string | null
  exposure: number | null
  aperture: number | null
  iso: number | null
  focalLength: number | null
  coordinates: { latitude: number; longitude: number } | null
}

export const fetchMediaMetadata = (id: string) => call<MediaMetadata>('GET', `/photos/${id}/info`)

// ---------------------------------------------------------------------------
// Login
// ---------------------------------------------------------------------------

export async function login(username: string, password: string): Promise<void> {
  const resp = await fetch(`${API}/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({ username, password }),
  })
  if (!resp.ok) {
    throw new Error(resp.status === 401 ? 'wrong username or password' : `login failed (${resp.status})`)
  }
}

export type SessionState =
  | { status: 'authenticated'; username?: string }
  | { status: 'anonymous' }
  | { status: 'unknown'; reason: string }

// "unknown" (server unreachable) is not "logged out": offline, the app keeps
// working from its own copy instead of showing the login form.
export async function checkSession(): Promise<SessionState> {
  let resp: Response
  try {
    resp = await fetch(`${API}/session`, { credentials: 'include', cache: 'no-store', signal: AbortSignal.timeout(2500) })
  } catch (err) {
    return { status: 'unknown', reason: err instanceof Error ? err.message : String(err) }
  }
  if (!resp.ok) return { status: 'unknown', reason: `server unreachable (${resp.status})` }
  try {
    const body = await resp.json()
    return body.authenticated === true ? { status: 'authenticated', username: body.username } : { status: 'anonymous' }
  } catch {
    return { status: 'unknown', reason: 'unexpected session response' }
  }
}

export async function fetchServerVersion(): Promise<string | null> {
  try {
    const resp = await fetch(`${API}/health`, { cache: 'no-store', signal: AbortSignal.timeout(2500) })
    if (!resp.ok) return null
    const body = await resp.json()
    return typeof body.version === 'string' ? body.version : null
  } catch {
    return null
  }
}

export async function logout(): Promise<void> {
  await fetch(`${API}/logout`, { method: 'POST', credentials: 'include' })
}
