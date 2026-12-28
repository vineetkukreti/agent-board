import assert from 'node:assert/strict'
import test from 'node:test'
import { buildBurndownSeries } from './burndown.js'

test('buildBurndownSeries merges ideal and actual onto a unified daily timeline', () => {
  const { series, hasGaps } = buildBurndownSeries({
    ideal: [
      { date: '2026-12-01', remaining: 4 },
      { date: '2026-12-02', remaining: 2 },
      { date: '2026-12-03', remaining: 0 },
    ],
    actual: [
      { date: '2026-12-01', remaining: 4, done: 0, cancelled: 0, missing: false },
      { date: '2026-12-02', remaining: 3, done: 1, cancelled: 0, missing: false },
    ],
    has_gaps: false,
  })

  assert.equal(hasGaps, false)
  assert.equal(series.length, 3)
  assert.deepEqual(series[0], {
    date: '2026-12-01',
    ideal: 4,
    actual: 4,
    done: 0,
    cancelled: 0,
    missing: false,
  })
  assert.deepEqual(series[1], {
    date: '2026-12-02',
    ideal: 2,
    actual: 3,
    done: 1,
    cancelled: 0,
    missing: false,
  })
  // Future day has ideal value and null actual (not marked as a missing-history gap)
  assert.deepEqual(series[2], {
    date: '2026-12-03',
    ideal: 0,
    actual: null,
    done: null,
    cancelled: null,
    missing: false,
  })
})

test('buildBurndownSeries preserves missing days as null gaps rather than interpolating', () => {
  const { series, hasGaps } = buildBurndownSeries({
    ideal: [],
    actual: [
      { date: '2026-12-01', remaining: 6, done: 0, cancelled: 2, missing: false },
      { date: '2026-12-02', remaining: null, missing: true },
      { date: '2026-12-03', remaining: null, missing: true },
      { date: '2026-12-04', remaining: 2, done: 4, cancelled: 2, missing: false },
    ],
    has_gaps: true,
  })

  assert.equal(hasGaps, true)
  assert.deepEqual(
    series.map((p) => [p.date, p.actual, p.missing]),
    [
      ['2026-12-01', 6, false],
      ['2026-12-02', null, true],
      ['2026-12-03', null, true],
      ['2026-12-04', 2, false],
    ]
  )
  assert.equal(series[0].cancelled, 2)
  assert.equal(series[3].cancelled, 2)
})

test('buildBurndownSeries detects implicit calendar gaps even when backend omitted gap rows', () => {
  const { series, hasGaps } = buildBurndownSeries({
    ideal: [],
    actual: [
      { date: '2026-12-01', remaining: 5, done: 0, cancelled: 0 },
      { date: '2026-12-04', remaining: 1, done: 4, cancelled: 0 },
    ],
  })

  assert.equal(hasGaps, true)
  assert.deepEqual(
    series.map((p) => [p.date, p.actual, p.missing]),
    [
      ['2026-12-01', 5, false],
      ['2026-12-02', null, true],
      ['2026-12-03', null, true],
      ['2026-12-04', 1, false],
    ]
  )
})

test('buildBurndownSeries aligns actual points starting after sprint start_date', () => {
  const { series, hasGaps } = buildBurndownSeries({
    ideal: [
      { date: '2026-12-01', remaining: 4 },
      { date: '2026-12-02', remaining: 2 },
      { date: '2026-12-03', remaining: 0 },
    ],
    actual: [{ date: '2026-12-03', remaining: 1, done: 3, cancelled: 0, missing: false }],
  })

  assert.equal(hasGaps, false)
  assert.deepEqual(
    series.map((p) => [p.date, p.ideal, p.actual]),
    [
      ['2026-12-01', 4, null],
      ['2026-12-02', 2, null],
      ['2026-12-03', 0, 1],
    ]
  )
})

test('buildBurndownSeries handles empty or null input safely', () => {
  assert.deepEqual(buildBurndownSeries(null), { series: [], hasGaps: false })
  assert.deepEqual(buildBurndownSeries({ ideal: [], actual: [] }), {
    series: [],
    hasGaps: false,
  })
})
