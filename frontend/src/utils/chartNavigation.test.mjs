// Chart navigation (MT5-like price scale, vertical pan, wheel zoom).
// Run from frontend/:  node --test src/utils/chartNavigation.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'

import {
  PRICE_SCALE, ZOOM_LIMITS, computeAutoscale, inPriceAxis, panPriceRange, scalePriceRange, stabilizeScale, zoomCandleCount,
} from './chartVisuals.js'

const R = { min: 3600, max: 3700 }
const span = (r) => r.max - r.min
const mid = (r) => (r.max + r.min) / 2
const close = (a, b, eps = 1e-9) => Math.abs(a - b) <= eps * Math.max(1, Math.abs(b))

test('price-axis drag: up stretches (taller candles), down compresses, around the middle', () => {
  const up = scalePriceRange(R, -100)
  const down = scalePriceRange(R, 100)
  assert.ok(span(up) < span(R) && span(down) > span(R))
  assert.ok(close(mid(up), mid(R)) && close(mid(down), mid(R)), 'centre kept')
  assert.ok(close(span(down), span(R) * Math.exp(100 * PRICE_SCALE.perPx)))
  // drag is relative to the range at mouse-down: back to the start = original range
  const back = scalePriceRange(R, 0)
  assert.deepEqual(back, { min: R.min, max: R.max })
})

test('price-axis drag is proportional and symmetric (up then down by the same px restores the span)', () => {
  const s = scalePriceRange(scalePriceRange(R, -80), 80)
  assert.ok(close(span(s), span(R), 1e-12))
})

test('price-axis drag is clamped to [auto/50, auto*50] and ignores invalid input', () => {
  const auto = 100
  assert.ok(close(span(scalePriceRange(R, -100000, { autoSpan: auto })), auto * PRICE_SCALE.minFactor))
  assert.ok(close(span(scalePriceRange(R, 100000, { autoSpan: auto })), auto * PRICE_SCALE.maxFactor))
  assert.deepEqual(scalePriceRange(R, Number.NaN), R)
  assert.deepEqual(scalePriceRange({ min: 5, max: 5 }, 50), { min: 5, max: 5 })
})

test('vertical pan: price under the pointer follows it; span unchanged', () => {
  const h = 370
  const p = panPriceRange(R, 37, h) // drag down 10 % of the plot height
  assert.ok(close(p.min, R.min + 10) && close(p.max, R.max + 10))
  assert.ok(close(span(p), span(R)))
  const q = panPriceRange(p, -37, h)
  assert.ok(close(q.min, R.min) && close(q.max, R.max), 'round trip')
  assert.deepEqual(panPriceRange(R, 20, 0), R)
  assert.deepEqual(panPriceRange(R, Number.NaN, h), R)
})

test('wheel zoom: one mouse notch keeps the previous x1.15 / x0.87 step', () => {
  assert.equal(zoomCandleCount(80, 100, 0, 300), 92) // out: more candles
  assert.equal(zoomCandleCount(80, -100, 0, 300), 70) // in: fewer, bigger candles
  assert.equal(zoomCandleCount(80, 3, 1, 300), 92) // line mode (Firefox): 3 lines ~ 1 notch
})

test('wheel zoom: small trackpad deltas still move, limits respected, zero delta is a no-op', () => {
  assert.equal(zoomCandleCount(80, 2, 0, 300), 81)
  assert.equal(zoomCandleCount(80, -2, 0, 300), 79)
  assert.equal(zoomCandleCount(80, 0, 0, 300), 80)
  assert.equal(zoomCandleCount(16, -100, 0, 300), ZOOM_LIMITS.minCandles)
  assert.equal(zoomCandleCount(290, 100, 0, 300), 300)
  assert.equal(zoomCandleCount(80, 100000, 0, 300), Math.round(80 * ZOOM_LIMITS.maxStep), 'one event never jumps more than x1.25')
  // repeated zoom in / out stays within limits
  let size = 80
  for (let i = 0; i < 50; i += 1) size = zoomCandleCount(size, -100, 0, 300)
  assert.equal(size, 15)
  for (let i = 0; i < 50; i += 1) size = zoomCandleCount(size, 100, 0, 300)
  assert.equal(size, 300)
  assert.equal(zoomCandleCount(80, 100, 0, 10), 15, 'fewer loaded candles than the minimum: minimum view')
})

test('price-axis hit area is the right axis beside the plot only', () => {
  const geom = { width: 900, height: 440, padding: { top: 25, bottom: 45, left: 10, right: 65 } }
  assert.equal(inPriceAxis(geom, 860, 200), true)
  assert.equal(inPriceAxis(geom, 835, 200), true) // axis starts at width - padding.right
  assert.equal(inPriceAxis(geom, 834, 200), false) // plot area
  assert.equal(inPriceAxis(geom, 860, 420), false) // time axis strip
  assert.equal(inPriceAxis(geom, 860, 10), false) // above the plot
  assert.equal(inPriceAxis(null, 860, 200), false)
})

test('Auto Scale is untouched: the automatic range still fits every visible candle', () => {
  const candles = [{ low: 3610, high: 3650 }, { low: 3640, high: 3690 }]
  const auto = stabilizeScale(null, computeAutoscale(candles, {}), 'k')
  assert.ok(auto.min <= 3610 && auto.max >= 3690)
  // a manual range is a separate value: scaling/panning never mutates the auto range
  const frozen = { ...auto }
  scalePriceRange(auto, 120)
  panPriceRange(auto, 50, 300)
  assert.deepEqual(auto, frozen)
})
