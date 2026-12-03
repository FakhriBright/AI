// External structure / zone lifecycle / overlay identity regression tests.
// Run from frontend/:  node --test src/utils/chartExternal.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'

import {
  applyKeyLevelZones, applyOverlayPayload, chartStore, overlayType, presetPrefs, resetForSymbol, visibleOverlays,
} from './chartOverlays.js'
import { buildMarketRead } from './chartVisuals.js'

const SYM = 'XAUUSDm'
const ST = '2026-11-26T08:00:00+00:00'

// Shapes as emitted by backend/app/services/chart/overlays.py.
function brk(tf, prefix, kind, side, price, swingTime = ST, extra = {}) {
  const up = side === 'high'
  return {
    id: `${SYM}:${tf}:${prefix}:${kind}:${swingTime}:${side}`, symbol: SYM, timeframe: tf, layer: 'structure', kind: 'hline',
    name: `${prefix === 'xbreak' ? 'External ' : ''}${kind === 'choch' ? 'CHoCH' : 'BOS'} ${up ? '↑' : '↓'}`,
    color: up ? 'bullish' : 'bearish', status: 'confirmed', price, time_start: swingTime, time_end: '2026-11-27T00:00:00+00:00',
    source: 'technical.smc', meta: { key: true, ...(prefix === 'xbreak' ? { scope: 'external', external_trend: up ? 'bullish' : 'bearish' } : {}), ...extra },
  }
}

function xswing(tf, type, time, price, label, trend = 'bullish') {
  return {
    id: `${SYM}:${tf}:xswing:${type}:${time}`, symbol: SYM, timeframe: tf, layer: 'structure', kind: 'marker',
    name: `Major ${label}`, color: ['HH', 'HL'].includes(label) ? 'bullish' : 'bearish', status: 'confirmed',
    price, time_start: time, position: type === 'swing_high' ? 'above' : 'below', source: 'technical.smc external swings (fractal 7)',
    meta: { scope: 'external', swing_type: type, external_trend: trend },
  }
}

function load(overlays, at = '2026-11-27T10:16:00+00:00') {
  applyOverlayPayload({ type: 'chart_overlay', symbol: SYM, generated_at_utc: at, analysis_id: `${SYM}@${at}`, overlays }, SYM)
}

const FIXTURE = () => [
  brk('M5', 'break', 'bos', 'high', 101),
  brk('M5', 'xbreak', 'bos', 'high', 101), // same swing, external scope
  brk('H1', 'xbreak', 'choch', 'high', 102, '2026-11-26T09:00:00+00:00'),
  brk('H4', 'xbreak', 'bos', 'low', 98, '2026-11-25T08:00:00+00:00'),
  brk('H4', 'break', 'choch', 'high', 103),
  brk('D1', 'xbreak', 'bos', 'high', 105, '2026-11-20T00:00:00+00:00'),
  // newest first, as the backend emits them
  xswing('H4', 'swing_high', '2026-11-26T08:00:00+00:00', 101.5, 'LH'),
  xswing('H4', 'swing_low', '2026-11-25T00:00:00+00:00', 97, 'LL'),
  xswing('H4', 'swing_high', '2026-11-24T00:00:00+00:00', 104, 'LH'),
]

test('external objects map to their own types and never to internal ones', () => {
  const [ib, xb] = FIXTURE()
  assert.equal(overlayType(ib), 'bos')
  assert.equal(overlayType(xb), 'ext_bos')
  assert.equal(overlayType(brk('H1', 'xbreak', 'choch', 'low', 99)), 'ext_choch')
  assert.equal(overlayType(xswing('H4', 'swing_low', ST, 97, 'LL')), 'ext_swing')
})

test('internal and external breaks of the same swing coexist (no id collision, none overwritten)', () => {
  resetForSymbol(SYM)
  load(FIXTURE())
  const ids = Object.keys(chartStore.engine)
  assert.equal(ids.length, FIXTURE().length)
  assert.ok(chartStore.engine[`${SYM}:M5:break:bos:${ST}:high`])
  assert.ok(chartStore.engine[`${SYM}:M5:xbreak:bos:${ST}:high`])
})

test('distinct high/low breaks of one outside bar keep distinct ids', () => {
  resetForSymbol(SYM)
  load([brk('M1', 'break', 'choch', 'high', 1.08908), brk('M1', 'break', 'choch', 'low', 1.08896)])
  assert.equal(Object.keys(chartStore.engine).length, 2)
})

test('repeated refresh keeps identity and creates no duplicates', () => {
  resetForSymbol(SYM)
  load(FIXTURE())
  const first = chartStore.engine[`${SYM}:H4:xbreak:bos:2026-11-25T08:00:00+00:00:low`]
  load(FIXTURE(), '2026-11-27T10:21:00+00:00')
  assert.equal(Object.keys(chartStore.engine).length, FIXTURE().length)
  assert.equal(chartStore.engine[`${SYM}:H4:xbreak:bos:2026-11-25T08:00:00+00:00:low`], first, 'unchanged object keeps its identity')
})

test('M5: local structure stays, own external off, H1/H4 external as subdued HTF context, no D1', () => {
  resetForSymbol(SYM)
  load(FIXTURE())
  const vis = visibleOverlays('M5', presetPrefs('standard'))
  const own = vis.filter((v) => !v.htf).map((v) => v.type)
  assert.ok(own.includes('bos'), 'local M5 BOS visible')
  assert.ok(!own.includes('ext_bos'), 'own M5 external hidden by default')
  const htf = vis.filter((v) => v.htf)
  assert.deepEqual([...new Set(htf.map((v) => v.overlay.timeframe))].sort(), ['H1', 'H4'])
  assert.ok(htf.every((v) => v.overlay.timeframe !== 'D1'))
  assert.ok(htf.some((v) => v.type === 'ext_choch' && v.overlay.timeframe === 'H1'))
  const h4Swings = htf.filter((v) => v.type === 'ext_swing' && v.overlay.timeframe === 'H4')
  assert.equal(h4Swings.length, 2, 'max two HTF major swings per timeframe')
  assert.deepEqual(h4Swings.map((v) => v.overlay.price), [101.5, 97], 'the two most recent')
})

test('H1: H4 external shown as HTF, local H1 structure preserved', () => {
  resetForSymbol(SYM)
  load([...FIXTURE(), brk('H1', 'break', 'bos', 'low', 99.5, '2026-11-26T10:00:00+00:00')])
  const vis = visibleOverlays('H1', presetPrefs('standard'))
  assert.ok(vis.some((v) => !v.htf && v.type === 'bos' && v.overlay.timeframe === 'H1'))
  assert.ok(vis.some((v) => v.htf && v.type === 'ext_bos' && v.overlay.timeframe === 'H4'))
})

test('H4: own H4 external structure and D1 external context', () => {
  resetForSymbol(SYM)
  load(FIXTURE())
  const vis = visibleOverlays('H4', presetPrefs('standard'))
  assert.ok(vis.some((v) => !v.htf && v.type === 'ext_bos' && v.overlay.timeframe === 'H4'))
  assert.ok(vis.some((v) => !v.htf && v.type === 'ext_swing'))
  assert.ok(vis.some((v) => v.htf && v.type === 'ext_bos' && v.overlay.timeframe === 'D1'))
})

test('Layers: the HTF external toggle hides HTF external objects only', () => {
  resetForSymbol(SYM)
  load(FIXTURE())
  const prefs = presetPrefs('standard')
  prefs.htf.external = false
  const vis = visibleOverlays('M5', prefs)
  assert.ok(!vis.some((v) => v.htf && v.type.startsWith('ext_')))
  assert.ok(vis.some((v) => !v.htf && v.type === 'bos'))
})

test('market read reports the engine external trend per timeframe in scope', () => {
  resetForSymbol(SYM)
  load(FIXTURE())
  const read = buildMarketRead({
    tf: 'M5', marketBias: { overall: 'mixed', htf: { direction: 'mixed' } }, mtf: { timeframes: {} },
    overlays: Object.values(chartStore.engine), typeOf: overlayType, fmt: String,
  })
  const line = read.lines.find((l) => l.key === 'external')
  assert.ok(line, 'external line present')
  assert.match(line.text, /H1 bullish/)
  assert.match(line.text, /H4 (bullish|bearish)/)
  assert.doesNotMatch(line.text, /D1/)
})

test('key-level supply/demand zones carry the engine lifecycle (invalidated / mitigated / active)', () => {
  resetForSymbol(SYM)
  applyKeyLevelZones({
    symbol: SYM,
    supply_zones: [
      { low: 101, high: 102, timeframes: ['M15'], is_fresh: true, touches: 0, invalidated: false },
      { low: 103, high: 104, timeframes: ['M15'], is_fresh: false, touches: 1, invalidated: false },
    ],
    demand_zones: [{ low: 96, high: 97, timeframes: ['M15'], is_fresh: false, touches: 1, invalidated: true, invalidated_time: '2026-11-27T09:00:00+00:00' }],
  }, SYM)
  const byLow = Object.fromEntries(Object.values(chartStore.keyZones).map((o) => [o.price_low, o]))
  assert.equal(byLow[101].status, 'active')
  assert.equal(byLow[103].status, 'mitigated')
  assert.equal(byLow[96].status, 'invalidated')
  assert.equal(byLow[96].meta.invalidated_time, '2026-11-27T09:00:00+00:00')
  const prefs = presetPrefs('standard')
  prefs.byTf.M15.demand = true
  prefs.byTf.M15.supply = true
  const vis = visibleOverlays('M15', prefs).map((v) => v.overlay.price_low)
  assert.ok(!vis.includes(96), 'invalidated zone hidden while history is off')
  assert.ok(vis.includes(101))
})
