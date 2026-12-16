import { test, expect } from './fixtures'
import { DEFAULT_CONFIG, configFor, layoutRail, toAbsMonth } from '../src/rail/layout'

// Year labels used to vanish and come back as each January scrolled past. Pure
// layout, so this walks the whole rail without a browser.
test('no year label blinks or overlaps while scrubbing', () => {
  for (const [minYear, maxYear] of [[2001, 2026], [2012, 2026], [1970, 2026]]) {
    for (const height of [900, 800, 650, 450]) {
      const cfg = configFor(height, { ...DEFAULT_CONFIG, minYear, maxYear })
      const goneAt = new Map<number, number>()
      let previous = new Set<number>()
      const problems: string[] = []
      for (let i = 0, pos = toAbsMonth(maxYear, 11); pos >= toAbsMonth(minYear, 0); i++, pos -= 1 / 16) {
        const ticks = layoutRail(pos, height, cfg).ticks.filter((t) => t.kind === 'year')
        const years = new Set(ticks.map((t) => (t.kind === 'year' ? t.year : 0)))
        for (const y of previous) if (!years.has(y)) goneAt.set(y, i)
        for (const y of years) {
          // Back within three months of scrolling counts as a blink.
          if (!previous.has(y) && i - (goneAt.get(y) ?? -Infinity) < 48) problems.push(`blink ${y}`)
        }
        const ys = ticks.map((t) => t.y).sort((a, b) => a - b)
        if (ys.some((y, k) => k > 0 && y - ys[k - 1] < 11)) problems.push(`overlap at ${pos}`)
        previous = years
      }
      expect(problems, `${minYear}-${maxYear} at ${height}px`).toEqual([])
    }
  }
})
