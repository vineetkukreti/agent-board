const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/
const DAY_MS = 24 * 60 * 60 * 1000

function parseIsoDateUtc(value) {
  if (typeof value !== 'string') return null
  const day = value.slice(0, 10)
  if (!ISO_DATE_RE.test(day)) return null
  const [y, m, d] = day.split('-').map(Number)
  const ms = Date.UTC(y, m - 1, d)
  if (Number.isNaN(ms)) return null
  const check = new Date(ms)
  if (
    check.getUTCFullYear() !== y ||
    check.getUTCMonth() !== m - 1 ||
    check.getUTCDate() !== d
  ) {
    return null
  }
  return ms
}

function formatIsoDateUtc(ms) {
  const dt = new Date(ms)
  const y = dt.getUTCFullYear()
  const m = String(dt.getUTCMonth() + 1).padStart(2, '0')
  const d = String(dt.getUTCDate()).padStart(2, '0')
  return `${y}-${m}-${d}`
}

/**
 * Merge backend `ideal` and `actual` burndown series onto a single contiguous
 * daily date axis so Recharts aligns both lines accurately and renders missing
 * snapshot days as gaps (`actual: null` with `connectNulls={false}`).
 */
export function buildBurndownSeries(burndown) {
  if (!burndown) return { series: [], hasGaps: false }

  const idealList = Array.isArray(burndown.ideal) ? burndown.ideal : []
  const actualList = Array.isArray(burndown.actual) ? burndown.actual : []

  const idealByDate = new Map()
  const actualByDate = new Map()
  const allTimestamps = []
  const realActualTimestamps = []

  for (const point of idealList) {
    const ms = parseIsoDateUtc(point?.date)
    if (ms === null) continue
    const key = formatIsoDateUtc(ms)
    idealByDate.set(key, point.remaining ?? null)
    allTimestamps.push(ms)
  }

  for (const point of actualList) {
    const ms = parseIsoDateUtc(point?.date)
    if (ms === null) continue
    const key = formatIsoDateUtc(ms)
    actualByDate.set(key, point)
    allTimestamps.push(ms)
    if (point.remaining !== null && point.remaining !== undefined && !point.missing) {
      realActualTimestamps.push(ms)
    }
  }

  if (allTimestamps.length === 0) {
    return { series: [], hasGaps: false }
  }

  const minMs = Math.min(...allTimestamps)
  const maxMs = Math.max(...allTimestamps)
  const firstActualMs = realActualTimestamps.length > 0 ? Math.min(...realActualTimestamps) : null
  const lastActualMs = realActualTimestamps.length > 0 ? Math.max(...realActualTimestamps) : null

  const series = []
  let hasGaps = Boolean(burndown.has_gaps)

  for (let cur = minMs; cur <= maxMs; cur += DAY_MS) {
    const dateKey = formatIsoDateUtc(cur)
    const idealVal = idealByDate.has(dateKey) ? idealByDate.get(dateKey) : null
    const actualPoint = actualByDate.get(dateKey)
    const hasRealActual =
      actualPoint !== undefined &&
      actualPoint.remaining !== null &&
      actualPoint.remaining !== undefined &&
      !actualPoint.missing

    const isGap =
      !hasRealActual &&
      (actualPoint?.missing === true ||
        (firstActualMs !== null &&
          lastActualMs !== null &&
          cur > firstActualMs &&
          cur < lastActualMs))

    if (isGap) hasGaps = true

    series.push({
      date: dateKey,
      ideal: idealVal,
      actual: hasRealActual ? actualPoint.remaining : null,
      done: hasRealActual ? (actualPoint.done ?? 0) : null,
      cancelled: hasRealActual ? (actualPoint.cancelled ?? 0) : null,
      missing: isGap,
    })
  }

  return { series, hasGaps }
}
