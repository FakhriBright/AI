// Regression tests for the dashboard visual review (node --test, no extra deps).
// Run from frontend/:  node --test src/utils/strategyView.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'

import { ALWAYS_LABELLED_ZONE_TYPES, assignEmphasis, rankScenarios } from './chartVisuals.js'
import { applyOverlayPayload, buildDerived, chartStore, presetPrefs, resetForSymbol, visibleOverlays } from './chartOverlays.js'
import { evidenceLabel, isAnalysisStale, isEntryValid, orderedScenarios, scenarioCardView, uniqueIds } from './strategyView.js'

const WAIT_RR = { scenario_name: 'strategy_fvg_ob_retracement_bullish', action: 'WAIT', status: 'rr_below_minimum', lifecycle_state: 'WAITING_CONFIRMATION' }
const LEGACY = { name: 'scalp_bullish_counter_trend_bounce_within_htf_bearish', direction: 'bullish', status: 'active', trigger_confirmed: true, trigger_reference: 3660 }
const PLAN_SC = { name: 'strategy_fvg_ob_retracement_bullish', direction: 'bullish', status: 'conditional', trigger_confirmed: true, trigger_reference: 3668.505 }

test('legacy scenario never shows ACTIVE / CONFIRMED while the Trade Plan is WAIT', () => {
  const v = scenarioCardView(LEGACY, WAIT_RR)
  assert.equal(v.role, 'candidate')
  assert.equal(v.entryValid, false)
  const text = `${v.roleText} ${v.statusText} ${v.confirmText}`
  assert.doesNotMatch(text, /\bACTIVE\b/)
  assert.doesNotMatch(text.replace('CONDITION MET', ''), /CONFIRMED/)
  assert.match(v.confirmText, /NOT AN ENTRY/)
})

test('plan scenario reflects the Trade Plan verbatim (WAIT stays WAIT)', () => {
  const v = scenarioCardView(PLAN_SC, WAIT_RR)
  assert.equal(v.role, 'plan')
  assert.equal(v.entryValid, false)
  assert.match(v.statusText, /WAIT · rr below minimum/)
  assert.match(v.confirmText, /PLAN WAIT/)
  assert.doesNotMatch(v.confirmText, /ENTRY VALID/)
})

test('only the plan scenario with an executable BUY/SELL shows ENTRY VALID', () => {
  const buy = { ...WAIT_RR, action: 'BUY', status: 'ready_for_manual_review', lifecycle_state: 'ENTRY_VALID' }
  assert.equal(scenarioCardView(PLAN_SC, buy).entryValid, true)
  assert.equal(scenarioCardView(LEGACY, buy).entryValid, false) // another scenario, even with BUY plan
})

test('ENTRY VALID needs action BUY/SELL AND lifecycle ENTRY_VALID (every other combination is not)', () => {
  const plan = (action, lifecycle_state) => ({ ...WAIT_RR, action, lifecycle_state })
  for (const action of ['BUY', 'SELL']) {
    assert.equal(isEntryValid(plan(action, 'ENTRY_VALID')), true)
    const v = scenarioCardView(PLAN_SC, plan(action, 'ENTRY_VALID'))
    assert.equal(v.entryValid, true)
    assert.match(v.confirmText, /^ENTRY VALID/)
    for (const life of ['WATCH', 'APPROACHING', 'IN_ZONE', 'WAITING_CONFIRMATION', 'INVALIDATED', 'EXPIRED', null, undefined]) {
      const w = scenarioCardView(PLAN_SC, plan(action, life))
      assert.equal(isEntryValid(plan(action, life)), false, `${action} + ${life}`)
      assert.equal(w.entryValid, false)
      assert.doesNotMatch(w.confirmText, /^ENTRY VALID/)
      assert.match(w.confirmText, /NOT ENTRY VALID/)
    }
  }
  for (const action of ['WAIT', undefined, 'buy?']) {
    assert.equal(isEntryValid(plan(action, 'ENTRY_VALID')), false, `${action} + ENTRY_VALID`)
    assert.doesNotMatch(scenarioCardView(PLAN_SC, plan(action, 'ENTRY_VALID')).confirmText, /ENTRY VALID/)
  }
  assert.equal(isEntryValid(null), false)
})

test('plan scenario first, strategy scenarios included, no repeated cards', () => {
  const list = orderedScenarios({ scalp_scenarios: [LEGACY], strategy_scenarios: [PLAN_SC], intraday_scenarios: [LEGACY] }, WAIT_RR)
  assert.deepEqual(list.map((s) => s.name), [PLAN_SC.name, LEGACY.name])
})

test('evidence labels keep the event time; only identical ids are merged', () => {
  const a = 'M5:DISPLACEMENT:bearish:2026-11-30T00:40:00+00:00'
  const b = 'M5:DISPLACEMENT:bearish:2026-11-30T01:00:00+00:00'
  assert.equal(evidenceLabel(a), 'M5 DISPLACEMENT bearish 30/11 00:40')
  assert.notEqual(evidenceLabel(a), evidenceLabel(b))
  assert.equal(evidenceLabel('H1:SUPPLY_ZONE:2026-11-29T23:00:00+00:00'), 'H1 SUPPLY ZONE 29/11 23:00')
  assert.deepEqual(uniqueIds([a, b, a]), [a, b])
})

test('stale: a fresh analysis with an M15 confirmation candle is NOT stale on an M5 chart', () => {
  const m5 = (h, m) => Date.parse(`2026-11-30T${h}:${m}:00Z`)
  const chartTimes = [m5('02', '05'), m5('02', '10')]
  const limitMs = 5 * 60 * 1000
  // live data: M15 confirmation candle 01:45, analysis M1 data 02:12
  assert.equal(isAnalysisStale({ analysisDataTime: '2026-11-30T02:12:00+00:00', analysisCandleTime: '2026-11-30T01:45:00+00:00', chartTimes, limitMs }), false)
  // old fallback (confirmation candle only) is what produced the false warning
  assert.equal(isAnalysisStale({ analysisCandleTime: '2026-11-30T01:45:00+00:00', chartTimes, limitMs }), true)
  // genuinely old analysis data stays stale
  assert.equal(isAnalysisStale({ analysisDataTime: '2026-11-30T01:50:00+00:00', chartTimes, limitMs }), true)
})

test('active strategy overlays are drawn as primary', () => {
  const items = [
    { overlay: { id: 'X:MTF:strategy:zone:a', layer: 'strategy', status: 'waiting' }, type: 'strategy' },
    { overlay: { id: 'X:MTF:strategy:zone:b', layer: 'strategy', status: 'expired' }, type: 'strategy' },
  ]
  const e = assignEmphasis(items)
  assert.equal(e.get('X:MTF:strategy:zone:a'), 'primary')
  assert.equal(e.get('X:MTF:strategy:zone:b'), 'historical') // terminal lifecycle fades
})

const STRONG = new Set(['primary', 'unranked']) // tiers drawn with TRIGGER / INVALIDATION / TARGET tags
const derivedScenarios = (args) => {
  resetForSymbol('XAUUSDm')
  buildDerived({ symbol: 'XAUUSDm', marketBias: {}, currentPrice: 3670, ...args })
  return Object.values(chartStore.derived).filter((o) => o.kind === 'scenario')
}
const LEGACY_B = { name: 'bullish_reversal', direction: 'bullish', status: 'conditional', trigger_confirmed: true, trigger_reference: 3650, invalidation_reference: 3640, conviction: 'high' }

test('projection list is the baseline (strategy scenarios are not projected)', () => {
  const scn = derivedScenarios({ selectedName: PLAN_SC.name, tradePlan: WAIT_RR,
    scenarios: { strategy_scenarios: [PLAN_SC], scalp_scenarios: [LEGACY], intraday_scenarios: [LEGACY_B] } })
  assert.deepEqual(scn.map((o) => o.id.split(':').pop()).sort(), [LEGACY_B.name, LEGACY.name].sort())
})

test('Trade Plan outside the projection list never promotes a legacy candidate to primary', () => {
  const ranks = rankScenarios([LEGACY, LEGACY_B], { selectedName: PLAN_SC.name })
  assert.ok(ranks.every((r) => r.tier === 'secondary'), JSON.stringify(ranks))
  const buy = { ...WAIT_RR, action: 'BUY', status: 'ready_for_manual_review', lifecycle_state: 'ENTRY_VALID' }
  for (const tradePlan of [WAIT_RR, buy]) {
    const scn = derivedScenarios({ selectedName: PLAN_SC.name, tradePlan, scenarios: { scalp_scenarios: [LEGACY], intraday_scenarios: [LEGACY_B] } })
    assert.ok(scn.every((o) => o.meta.tier === 'secondary'), `${tradePlan.action}: ${scn.map((o) => o.meta.tier)}`)
    const items = scn.map((o) => ({ overlay: o, type: 'scenario' }))
    const emph = assignEmphasis(items)
    assert.ok(items.every((it) => emph.get(it.overlay.id) !== 'primary'))
  }
})

test('Trade Plan WAIT draws no executable target / trigger / extra invalidation tag', () => {
  // Legacy fallback: the WAIT plan is built from a projected legacy scenario.
  const waitLegacy = { scenario_name: LEGACY_B.name, action: 'WAIT', status: 'rr_below_minimum', target_price: 3700, lifecycle_state: null }
  const scn = derivedScenarios({ selectedName: LEGACY_B.name, tradePlan: waitLegacy,
    scenarios: { scalp_scenarios: [LEGACY], intraday_scenarios: [LEGACY_B] } })
  assert.ok(!scn.some((o) => o.id.endsWith(LEGACY_B.name)), 'plan scenario not projected under its WAITING label')
  assert.ok(scn.every((o) => o.meta.target_price === null), 'no target on a WAIT plan')
  assert.ok(scn.every((o) => !STRONG.has(o.meta.tier)), 'no strong projection => no TRIGGER / INVALIDATION / TARGET tags')
  // Strategy plan (not in the list): no projection carries its invalidation,
  // so the strategy invalidation line is the only invalidation tag.
  const scn2 = derivedScenarios({ selectedName: PLAN_SC.name, tradePlan: WAIT_RR,
    scenarios: { strategy_scenarios: [{ ...PLAN_SC, invalidation_reference: 3654.554 }], scalp_scenarios: [LEGACY] } })
  assert.ok(scn2.every((o) => !STRONG.has(o.meta.tier) && o.meta.invalidation_price !== 3654.554))
})

test('executable plan keeps the baseline projection behaviour (target from the plan)', () => {
  const buyLegacy = { scenario_name: LEGACY_B.name, action: 'BUY', status: 'ready_for_manual_review', target_price: 3700, lifecycle_state: 'ENTRY_VALID' }
  const scn = derivedScenarios({ selectedName: LEGACY_B.name, tradePlan: buyLegacy,
    scenarios: { scalp_scenarios: [LEGACY], intraday_scenarios: [LEGACY_B] } })
  const own = scn.find((o) => o.id.endsWith(LEGACY_B.name))
  assert.equal(own.meta.tier, 'primary')
  assert.equal(own.meta.target_price, 3700)
})

const strategyPayload = (state) => ({
  type: 'chart_overlay', symbol: 'XAUUSDm', analysis_id: `a-${state}`, generated_at_utc: '2026-11-30T02:13:41+00:00',
  overlays: [
    { id: 'XAUUSDm:MTF:strategy:zone:fvg_ob_retracement:bullish:2026-11-30T00:00:00+00:00', symbol: 'XAUUSDm', timeframe: 'MTF',
      layer: 'strategy', kind: 'zone', name: `FVG / Order Block Retracement H1 ↑ · ${state}`, color: 'bullish', status: 'waiting',
      price_low: 3654.554, price_high: 3668.505, meta: { lifecycle: state } },
    { id: 'XAUUSDm:MTF:strategy:inv:fvg_ob_retracement:bullish:2026-11-30T00:00:00+00:00', symbol: 'XAUUSDm', timeframe: 'MTF',
      layer: 'strategy', kind: 'hline', name: 'Invalidation', color: 'stop', status: 'waiting', price: 3654.554, meta: {} },
    { id: 'XAUUSDm:MTF:plan:waiting', symbol: 'XAUUSDm', timeframe: 'MTF', layer: 'trade_plan', kind: 'label',
      name: 'WAITING · strategy_fvg_ob_retracement_bullish', color: 'warning', status: 'waiting', price: 3668.505, meta: { lifecycle: state } },
  ],
})

test('Clean preset keeps the active strategy context visible and labelled', () => {
  resetForSymbol('XAUUSDm')
  applyOverlayPayload(strategyPayload('WAITING_CONFIRMATION'), 'XAUUSDm')
  const clean = presetPrefs('clean')
  assert.equal(clean.labels, 'minimal')
  for (const tf of ['M1', 'M5', 'M15', 'H1', 'D1']) {
    const shown = visibleOverlays(tf, clean, { min: 3600, max: 3700 }).map((v) => v.overlay.id)
    assert.ok(shown.some((id) => id.includes(':strategy:zone:')), `${tf}: strategy zone visible`)
    assert.ok(shown.some((id) => id.includes(':strategy:inv:')), `${tf}: strategy invalidation visible`)
    assert.ok(shown.some((id) => id.endsWith(':plan:waiting')), `${tf}: WAITING label visible`)
  }
  assert.ok(ALWAYS_LABELLED_ZONE_TYPES.has('strategy'), 'strategy zone label kept in minimal-label mode')
  // Layers/Objects toggle still hides it when the user switches it off.
  const off = presetPrefs('clean')
  for (const tf of Object.keys(off.byTf)) off.byTf[tf].strategy = false
  assert.ok(!visibleOverlays('M5', off, { min: 3600, max: 3700 }).some((v) => v.overlay.layer === 'strategy'))
})

test('stable ids across refreshes and lifecycle changes (no duplicates)', () => {
  resetForSymbol('XAUUSDm')
  applyOverlayPayload(strategyPayload('APPROACHING'), 'XAUUSDm')
  const first = Object.keys(chartStore.engine).sort()
  applyOverlayPayload({ ...strategyPayload('WAITING_CONFIRMATION'), generated_at_utc: '2026-11-30T02:14:11+00:00' }, 'XAUUSDm')
  const second = Object.keys(chartStore.engine).sort()
  assert.deepEqual(second, first)
  assert.equal(new Set(second).size, second.length)
  assert.match(chartStore.engine[first.find((id) => id.includes(':strategy:zone:'))].name, /WAITING_CONFIRMATION$/)
  const args = { selectedName: PLAN_SC.name, tradePlan: WAIT_RR, scenarios: { scalp_scenarios: [LEGACY], intraday_scenarios: [LEGACY_B] } }
  const a = derivedScenarios(args).map((o) => o.id).sort()
  const b = derivedScenarios(args).map((o) => o.id).sort()
  assert.deepEqual(a, b)
})
