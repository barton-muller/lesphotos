// A stand-in for server/app.py that runs entirely in the page, used only by
// the static GitHub Pages demo (built with VITE_DEMO=1, see
// client/web/scripts/build-demo.sh). It patches window.fetch so every call
// the real client makes to /api/* is answered from a snapshot taken off a real
// server by tools/export_demo.py, so the UI under test is the production
// client, unmodified.
//
// It speaks the v2 API: a change feed (/changes), photos addressed by id,
// moments by folder. Edits (favourite, move, trash, create, rename, merge) are
// applied to an in-memory copy and saved to localStorage, so they survive a
// reload but never leave the visitor's browser.

const API = '/api'
const EPOCH = 'demo-2'
const STORE_KEY = 'lesphotos-demo-state-v2'
const REPO = 'https://github.com/barton-muller/lesphotos'

// One photo, in the shape /changes sends it.
interface Row {
  id: string
  seq: number
  path: string
  taken: string | null
  mdate: string | null
  label?: string
  w: number | null
  h: number | null
  size: number
  fav: 0 | 1
  thumb: 1
  video?: 1
  duration?: number | null
  motion?: 1
  gone?: 1
}

// The snapshot's own format (exported from a v1 server; kept as it is).
interface SnapshotRow {
  id: string
  path: string
  date: string | null
  favorite: boolean
  width: number | null
  height: number | null
  isVideo: boolean
  duration: number | null
  hasMotion: boolean
}

type Saved = { seq: number; rows: Record<string, Pick<Row, 'path' | 'fav' | 'seq'> & { gone?: 1 }> }

const dataUrl = (p: string) => `${location.origin}${import.meta.env.BASE_URL}demo-data/${p}`

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
  })
}
const fail = (status: number, detail: string) => new Response(detail, { status })

// --- folder names, as server/moment_dates.py reads them ----------------------

const DAY = /^(\d{4})-(\d{2})-(\d{2})(?:-|$)/
const MONTH = /^(\d{4})-(\d{2})(?:-|$)/
const folderOf = (path: string) => path.slice(0, Math.max(0, path.lastIndexOf('/')))
const nameOf = (path: string) => path.slice(path.lastIndexOf('/') + 1)

function datePrefix(name: string): string | null {
  return DAY.exec(name)?.[0].replace(/-$/, '') ?? MONTH.exec(name)?.[0].replace(/-$/, '') ?? null
}

// The sort date of a folder: its day, or the last day of its month.
function momentDate(folder: string): string | null {
  const name = nameOf(folder)
  const d = DAY.exec(name)
  if (d) return `${d[1]}-${d[2]}-${d[3]}`
  const m = MONTH.exec(name)
  if (!m) return null
  const last = new Date(Date.UTC(Number(m[1]), Number(m[2]), 0)).getUTCDate()
  return `${m[1]}-${m[2]}-${String(last).padStart(2, '0')}`
}

function momentLabel(folder: string): string {
  const name = nameOf(folder)
  const prefix = datePrefix(name)
  if (!prefix) return /^\d{2}$/.test(name) ? '' : name
  return name.slice(prefix.length).replace(/^-/, '')
}

function cleanLabel(label: unknown): string {
  const out = String(label ?? '').trim().split(/\s+/).filter(Boolean).join('-')
  if (out.length > 100 || out.startsWith('.') || /[/\\:*?"<>|]/.test(out)) throw new Refused('invalid name')
  return out
}

class Refused extends Error {}

// --- the library -------------------------------------------------------------

export async function installDemoServer(): Promise<void> {
  const realFetch = window.fetch.bind(window)
  let snapshot: SnapshotRow[]
  let metadata: Record<string, Record<string, unknown>>
  try {
    ;[snapshot, metadata] = await Promise.all([
      realFetch(dataUrl('timeline.json')).then((r) => r.json() as Promise<SnapshotRow[]>),
      realFetch(dataUrl('metadata.json')).then((r) => r.json() as Promise<Record<string, Record<string, unknown>>>),
    ])
  } catch {
    // Offline on a revisit: leave fetch alone so API calls fail like a
    // genuinely unreachable server and the app shows its cached library.
    mountBanner()
    return
  }

  let seq = 0
  const rows = new Map<string, Row>()
  for (const s of snapshot) {
    const row: Row = {
      id: s.id, seq: ++seq, path: s.path.replace(/^\/photos\//, ''),
      taken: s.date, mdate: null, w: s.width, h: s.height,
      size: Number(metadata[s.id]?.fileSize ?? 0), fav: s.favorite ? 1 : 0, thumb: 1,
    }
    if (s.isVideo) {
      row.video = 1
      row.duration = s.duration
    }
    if (s.hasMotion) row.motion = 1
    rows.set(row.id, row)
  }

  try {
    const saved = JSON.parse(localStorage.getItem(STORE_KEY) ?? 'null') as Saved | null
    if (saved) {
      seq = Math.max(seq, saved.seq)
      for (const [id, edit] of Object.entries(saved.rows)) {
        const row = rows.get(id)
        if (row) Object.assign(row, edit)
      }
    }
  } catch {
    // Private mode or a corrupt value: start from the pristine snapshot.
  }
  for (const row of rows.values()) placed(row)

  const touched = new Set<string>()
  function persist() {
    const saved: Saved = { seq, rows: {} }
    for (const id of touched) {
      const r = rows.get(id)!
      saved.rows[id] = { path: r.path, fav: r.fav, seq: r.seq, ...(r.gone ? { gone: 1 as const } : {}) }
    }
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify(saved))
    } catch {
      // Edits just won't survive a reload.
    }
  }

  // Recompute what a row's folder says about it.
  function placed(r: Row) {
    const folder = folderOf(r.path)
    r.mdate = momentDate(folder)
    const label = momentLabel(folder)
    if (label) r.label = label
    else delete r.label
    if (r.path.startsWith('trash/')) r.gone = 1
  }

  function changed(r: Row) {
    r.seq = ++seq
    touched.add(r.id)
  }

  const live = () => [...rows.values()].filter((r) => !r.gone)
  const folderExists = (folder: string) => live().some((r) => folderOf(r.path) === folder)

  function pick(b: Record<string, unknown>): Row[] {
    const ids = Array.isArray(b.ids) ? (b.ids as unknown[]).map(String) : []
    const found = ids.map((id) => rows.get(id)).filter((r): r is Row => !!r && !r.gone)
    if (!found.length) throw new Refused('those photos no longer exist')
    return found
  }

  function move(members: Row[], folder: string) {
    const taken = new Set(live().filter((r) => folderOf(r.path) === folder).map((r) => nameOf(r.path)))
    for (const r of members) {
      if (folderOf(r.path) === folder) continue
      let name = nameOf(r.path)
      const dot = name.lastIndexOf('.')
      const [stem, ext] = dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, '']
      for (let i = 1; taken.has(name); i++) name = `${stem}-${i}${ext}`
      taken.add(name)
      r.path = `${folder}/${name}`
      placed(r)
      changed(r)
    }
    persist()
  }

  async function asset(kind: 'thumbs' | 'previews', id: string): Promise<Response> {
    const upstream = await realFetch(dataUrl(`${kind}/${id}.webp`))
    if (!upstream.ok) return fail(404, 'not found')
    return new Response(await upstream.arrayBuffer(), {
      headers: { 'Content-Type': 'image/webp', 'Cache-Control': 'private, max-age=31536000, immutable' },
    })
  }

  async function handle(method: string, path: string, q: URLSearchParams, body: unknown): Promise<Response> {
    const b = (body ?? {}) as Record<string, unknown>
    if (method === 'GET' && path === '/health') return json({ ok: true, version: 'demo', api: 2 })
    if (method === 'GET' && path === '/session') return json({ authenticated: true, username: 'demo' })
    if (method === 'POST' && path === '/login') return json({ ok: true, username: 'demo' })
    if (method === 'POST' && path === '/logout') return json({ ok: true })

    if (method === 'GET' && path === '/changes/head') return json({ seq, epoch: EPOCH, count: live().length })
    if (method === 'GET' && path === '/changes') {
      const since = Number(q.get('since') ?? 0)
      const limit = Math.max(1, Math.min(Number(q.get('limit') ?? 1000), 5000))
      const out = [...rows.values()]
        .filter((r) => r.seq > since)
        .sort((a, c) => a.seq - c.seq)
        .slice(0, limit)
        .map((r) => (r.gone ? { id: r.id, seq: r.seq, gone: 1 } : r))
      return json({ epoch: EPOCH, rows: out, next: out.length ? out[out.length - 1].seq : since, more: out.length === limit })
    }

    const photo = /^\/photos\/([0-9a-f-]{36})\/(thumb|preview|original|play|compat|motion|info)$/.exec(path)
    if (method === 'GET' && photo) {
      const [, id, kind] = photo
      const row = rows.get(id)
      if (!row) return fail(404, 'not found')
      if (kind === 'thumb') return asset('thumbs', id)
      if (kind === 'preview' || kind === 'original' || kind === 'play') return asset('previews', id)
      if (kind === 'info') return metadata[id] ? json({ ...metadata[id], path: row.path }) : fail(404, 'not found')
      return fail(404, 'not found')
    }
    if (method === 'GET' && path === '/thumbs/shards') return json({ shards: [] })
    if (method === 'GET' && path === '/pending') return json({ pending: [] })
    if (method === 'GET' && path === '/index') return json({ running: false })
    if (method === 'POST' && path === '/index') return json({ ok: true, running: false })

    if (method === 'GET' && path === '/moments') {
      const byFolder = new Map<string, Row[]>()
      for (const r of live()) {
        const f = folderOf(r.path)
        byFolder.set(f, [...(byFolder.get(f) ?? []), r])
      }
      return json({
        moments: [...byFolder].map(([folder, members]) => ({
          folder, date: momentDate(folder), label: momentLabel(folder), count: members.length, cover: members[0].id,
        })),
      })
    }

    if (method === 'POST' && path === '/photos/favorite') {
      for (const r of pick(b)) {
        r.fav = b.value ? 1 : 0
        changed(r)
      }
      persist()
      return json({ ok: true })
    }

    if (method === 'POST' && path === '/photos/move') {
      const folder = String(b.folder ?? '').replace(/^\/+|\/+$/g, '')
      if (!folder || folder.split('/').some((p) => !p || p.startsWith('.')) || folder.startsWith('trash')) {
        throw new Refused('folder outside your library')
      }
      const members = pick(b)
      move(members, folder)
      return json({ ok: true, moved: members.length })
    }

    if (method === 'POST' && path === '/photos/trash') {
      const today = new Date().toISOString().slice(0, 10)
      const folder = `trash/${today.slice(0, 4)}/${today}`
      move(pick(b), folder)
      return json({ ok: true, folder })
    }

    if (method === 'POST' && path === '/moments') {
      const date = String(b.date ?? '')
      if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return fail(400, 'date must be YYYY-MM-DD')
      const label = cleanLabel(b.label)
      const folder = `${date.slice(0, 4)}/${label ? `${date}-${label}` : date}`
      move(pick(b), folder)
      return json({ ok: true, folder })
    }

    if (method === 'POST' && path === '/moments/rename') {
      const old = String(b.folder ?? '').replace(/\/+$/, '')
      const members = live().filter((r) => folderOf(r.path) === old)
      if (!members.length) throw new Refused('moment no longer exists')
      const day = (b.date as string | null) || null
      let dest: string
      if (day) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return fail(400, 'date must be YYYY-MM-DD')
        const label = cleanLabel(b.label)
        const parent = folderOf(old)
        const yearFolder = /^\d{4}$/.test(nameOf(parent))
        const base = yearFolder ? `${folderOf(parent) ? `${folderOf(parent)}/` : ''}${day.slice(0, 4)}` : parent
        dest = `${base ? `${base}/` : ''}${label ? `${day}-${label}` : day}`
      } else {
        const label = cleanLabel(b.label)
        const prefix = datePrefix(nameOf(old))
        const name = prefix && label ? `${prefix}-${label}` : label || prefix || nameOf(old)
        dest = `${folderOf(old) ? `${folderOf(old)}/` : ''}${name}`
      }
      if (dest !== old && folderExists(dest)) throw new Refused('a moment with that name already exists')
      move(members, dest)
      return json({ ok: true, folder: dest })
    }

    if (method === 'POST' && path === '/moments/merge') {
      const folders = Array.isArray(b.folders) ? (b.folders as unknown[]).map((f) => String(f).replace(/\/+$/, '')) : []
      const members = live().filter((r) => folders.includes(folderOf(r.path)))
      if (!members.length) throw new Refused('moments no longer exist')
      const earliest = [...folders].sort((x, y) => (momentDate(x) ?? '9999').localeCompare(momentDate(y) ?? '9999'))[0]
      const prefix = datePrefix(nameOf(earliest))
      if (!prefix) throw new Refused('the earliest moment has no date')
      const label = cleanLabel(b.label)
      const dest = `${folderOf(earliest) ? `${folderOf(earliest)}/` : ''}${label ? `${prefix}-${label}` : prefix}`
      move(members, dest)
      return json({ ok: true, folder: dest })
    }

    return fail(501, 'not available in the browser demo')
  }

  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    const u = new URL(url, location.href)
    if (u.origin !== location.origin || !u.pathname.startsWith(`${API}/`)) return realFetch(input, init)
    const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase()
    let body: unknown
    if (typeof init?.body === 'string') {
      try {
        body = JSON.parse(init.body)
      } catch {
        body = undefined
      }
    }
    try {
      return await handle(method, u.pathname.slice(API.length), u.searchParams, body)
    } catch (err) {
      // Same status the real server's api() wrapper gives a refusal.
      if (err instanceof Refused) return fail(409, err.message)
      throw err
    }
  }

  mountBanner()
}

function mountBanner() {
  const wrap = document.createElement('div')
  wrap.style.cssText =
    'position:fixed;right:12px;bottom:44px;z-index:2147483000;font:13px/1.4 system-ui,sans-serif;' +
    'color:#1d1d1b;text-align:right'
  const pill = document.createElement('button')
  pill.textContent = 'Demo'
  pill.setAttribute('aria-expanded', 'false')
  pill.style.cssText =
    'border:1px solid #cfccc1;background:#fffcf0;color:#1d1d1b;border-radius:999px;padding:6px 12px;' +
    'font:inherit;font-weight:600;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.15)'
  const panel = document.createElement('div')
  panel.hidden = true
  panel.style.cssText =
    'margin-bottom:8px;width:min(300px,calc(100vw - 24px));background:#fffcf0;border:1px solid #cfccc1;' +
    'border-radius:10px;padding:12px 14px;text-align:left;box-shadow:0 8px 24px rgba(0,0,0,.2)'
  panel.innerHTML =
    '<b>lesphotos demo</b><br>The real app, running entirely in your browser: this page plays the part of ' +
    'the server. Edits stay on this device.<br><br>' +
    `<a href="${REPO}">Source</a> · <a href="${REPO}/blob/master/docs/images/CREDITS.md">Photo credits</a> · ` +
    '<a href="#" id="demo-reset">Reset demo</a>'
  panel.querySelectorAll('a').forEach((a) => {
    a.style.color = '#24837b'
  })
  panel.querySelector<HTMLAnchorElement>('#demo-reset')!.addEventListener('click', (e) => {
    e.preventDefault()
    try {
      localStorage.removeItem(STORE_KEY)
    } catch {
      // nothing to clear
    }
    const del = indexedDB.deleteDatabase('lesphotos')
    del.onsuccess = del.onerror = del.onblocked = () => location.reload()
  })
  pill.addEventListener('click', () => {
    panel.hidden = !panel.hidden
    pill.setAttribute('aria-expanded', String(!panel.hidden))
  })
  wrap.append(panel, pill)
  document.body.append(wrap)
}
