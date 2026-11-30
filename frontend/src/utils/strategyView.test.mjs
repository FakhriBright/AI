// Regression tests for the dashboard visual review (node --test, no extra deps).
// Run from frontend/:  node --test src/utils/strategyView.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'

import { assignEmphasis, rankScenarios } from './chartVisuals.js'
import { buildDerived, chartStore, resetForSymbol } from './chartOverlays.js'
import { evidenceLabel, isAnalysisStale, orderedScenarios, scenarioCardView, uniqueIds } from './strategyView.js'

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

test('chart scenario projections: the plan scenario is primary, legacy candidates secondary', () => {
  const ranks = rankScenarios([PLAN_SC, LEGACY], { selectedName: PLAN_SC.name })
  assert.equal(ranks.find((r) => r.name === PLAN_SC.name).tier, 'primary')
  assert.equal(ranks.find((r) => r.name === LEGACY.name).tier, 'secondary')

  resetForSymbol('XAUUSDm')
  buildDerived({ symbol: 'XAUUSDm', marketBias: {}, currentPrice: 3670, selectedName: PLAN_SC.name, tradePlan: WAIT_RR,
    scenarios: { strategy_scenarios: [PLAN_SC], scalp_scenarios: [LEGACY] } })
  const scn = Object.values(chartStore.derived).filter((o) => o.kind === 'scenario')
  assert.equal(scn.find((o) => o.id.endsWith(PLAN_SC.name)).meta.tier, 'primary')
  assert.equal(scn.find((o) => o.id.endsWith(LEGACY.name)).meta.tier, 'secondary')
  assert.equal(new Set(scn.map((o) => o.id)).size, scn.length)
})
