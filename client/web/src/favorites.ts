import { setFavorite } from './api'
import { db, type PhotoMeta } from './db'

// Used by both the grid tile's star and the viewer's. The local copy changes
// at once; the server is told after (a failure is corrected by the next sync).
export async function toggleFavorite(photo: PhotoMeta) {
  const next = !photo.favorite
  await db.photos.update(photo.id, { favorite: next ? 1 : 0 })
  await setFavorite([photo.id], next)
}
