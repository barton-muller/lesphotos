import { test, expect, login } from './fixtures'

const status = '[data-testid=status-bar]'

// The fake library is just over the auto-download limit, so the small case is
// made by cutting the first timeline page short (the client stops paging there).
test('a small batch of new photos is downloaded without asking', async ({ page }) => {
  await page.route(/\/timeline\?limit=/, async (route) => {
    const response = await route.fetch()
    await route.fulfill({ response, json: (await response.json()).slice(0, 100) })
  })
  await login(page)
  await expect(page.locator(status)).toContainText('100 photos, 100 thumbs', { timeout: 30_000 })
})

test('a whole library is not downloaded without asking', async ({ page }) => {
  await login(page)
  await page.waitForTimeout(3000)
  await expect(page.locator(status)).toContainText('0 thumbs')
  await expect(page.locator(status)).not.toContainText('Downloading')
})
