// Make thumbnails for photos the server has none for, in this browser, and
// send them to the server. The server never decodes images itself (it runs
// on a small NAS); this is one of the ways the gaps get filled. The other is
// tools/make_thumbs.py on a computer.
//
// What a browser can decode differs: Safari reads HEIC and HEVC, Chrome and
// Firefox do not. Whatever fails here is counted and left for another device.

import { fetchPending, originalUrl, putDerivative } from './api'

const THUMB = 400
const PREVIEW = 1400

async function frame(id: string, isVideo: boolean): Promise<ImageBitmap | HTMLVideoElement> {
  if (!isVideo) {
    const resp = await fetch(originalUrl(id), { credentials: 'include' })
    if (!resp.ok) throw new Error(String(resp.status))
    return createImageBitmap(await resp.blob(), { imageOrientation: 'from-image' })
  }
  const video = document.createElement('video')
  video.muted = true
  video.preload = 'auto'
  video.crossOrigin = 'use-credentials'
  video.src = originalUrl(id)
  await new Promise<void>((resolve, reject) => {
    video.onloadeddata = () => {
      video.currentTime = Math.min(1, video.duration / 2 || 0)
    }
    video.onseeked = () => resolve()
    video.onerror = () => reject(new Error('cannot play this video here'))
    setTimeout(() => reject(new Error('timed out')), 30000)
  })
  return video
}

async function encode(src: ImageBitmap | HTMLVideoElement, box: number): Promise<Blob> {
  const w = src instanceof HTMLVideoElement ? src.videoWidth : src.width
  const h = src instanceof HTMLVideoElement ? src.videoHeight : src.height
  const scale = Math.min(1, box / Math.max(w, h))
  const canvas = document.createElement('canvas')
  canvas.width = Math.round(w * scale)
  canvas.height = Math.round(h * scale)
  canvas.getContext('2d')!.drawImage(src, 0, 0, canvas.width, canvas.height)
  // WebP where the browser can write it (Safari writes PNG instead: use JPEG).
  const webp = await new Promise<Blob | null>((r) => canvas.toBlob(r, 'image/webp', 0.8))
  if (webp && webp.type === 'image/webp') return webp
  return new Promise((resolve, reject) =>
    canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('encode failed'))), 'image/jpeg', 0.8),
  )
}

export async function makeMissingThumbnails(
  onProgress?: (made: number, failed: number) => void,
  signal?: AbortSignal,
): Promise<{ made: number; failed: number }> {
  let made = 0
  let failed = 0
  const tried = new Set<string>()
  while (!signal?.aborted) {
    const todo = (await fetchPending(100)).pending.filter((p) => !tried.has(p.id))
    if (!todo.length) break
    for (const p of todo) {
      if (signal?.aborted) break
      tried.add(p.id)
      try {
        const src = await frame(p.id, p.video === 1)
        await putDerivative(p.id, 'preview', await encode(src, PREVIEW))
        await putDerivative(p.id, 'thumb', await encode(src, THUMB))
        if (src instanceof ImageBitmap) src.close()
        made++
      } catch {
        failed++
      }
      onProgress?.(made, failed)
    }
  }
  return { made, failed }
}
