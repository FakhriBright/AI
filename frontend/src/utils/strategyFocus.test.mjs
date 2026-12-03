// Strategy-focused visualization + market decision regression tests.
// Run from frontend/:  node --test src/utils/strategyFocus.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'

import {
  STRATEGY_PROFILES, activeStrategyContext, allOverlays, applyOverlayPayload, chartStore, evidenceKeyOf,
  presetPrefs, resetForSymbol, strategyRole, toggleHidden, visibleOverlays,
} from './chartOverlays.js'
import { decisionState, wrapWords } from './strategyView.js'

const SYM = 'XAUUSDm'
const T0 = '2026-12-01T10:00:00+00:00'

function zone(type, tf, low, high, extra = {}) {
  const prefix = { fvg: 'fvg', ob: 'ob' }[type]
  return {
    id: `${SYM}:${tf}:${prefix}:bullish:${extra.t || T0}`, symbol: SYM, timeframe: tf,
    layer: type === 'fvg' ? 'fvg' : 'order_blocks', kind: 'zone', name: `Bullish ${type}`, color: 'bullish',
    status: 'active', price_low: low, price_high: high, time_start: extra.t || T0, source: 'technical.smc',
    meta: { formed_time: extra.t || T0, ...(extra.meta || {}) },
  }
}
const pd = (sub, lo, hi) => ({
  id: `${SYM}:M15:pd:${sub}`, symbol: SYM, timeframe: 'M15', layer: 'premium_discount', kind: 'zone', name: sub,
  color: sub === 'premium' ? 'bearish' : 'bullish', status: 'active', price_low: lo, price_high: hi, source: 'smc', meta: {},
})
const bos = {
  id: `${SYM}:M15:break:bos:${T0}:high`, symbol: SYM, timeframe: 'M15', layer: 'structure', kind: 'hline', name: 'BOS ↑',
  color: 'bullish', status: 'confirmed', price: 101, time_start: T0, time_end: '2026-12-01T11:00:00+00:00', source: 'smc',
  meta: { break_time: '2026-12-01T11:00:00+00:00' },
}
function strat(sid, evidence = []) {
  return {
    id: `${SYM}:MTF:strategy:zone:${sid}:bullish:${T0}`, symbol: SYM, timeframe: 'MTF', layer: 'strategy', kind: 'zone',
    name: `${sid} M15 ↑ · WAITING_CONFIRMATION`, color: 'bullish', status: 'waiting', price_low: 98, price_high: 99,
    time_start: T0, source: 'strategy.engine', meta: { strategy_id: sid, evidence_for: evidence, lifecycle: 'WAITING_CONFIRMATION' },
  }
}
const FVG = zone('fvg', 'M15', 98, 99)
const FVG_OTHER = zone('fvg', 'M15', 95, 96, { t: '2026-12-01T08:00:00+00:00' })
const OB = zone('ob', 'M15', 97, 98)

function load(overlays, at = '2026-12-01T12:00:00+00:00') {
  applyOverlayPayload({ type: 'chart_overlay', symbol: SYM, generated_at_utc: at, overlays }, SYM)
}
function prefsAll(focus = true) {
  const p = presetPrefs('standard')
  for (const t of Object.keys(p.byTf.M15)) p.byTf.M15[t] = true
  p.strategyFocus = focus
  return p
}
const ids = (vis) => vis.map((v) => v.overlay.id)

test('every supported strategy has a profile; unsupported ones have none', () => {
  for (const sid of ['breakout_continuation', 'sr_reversal', 'supply_demand_reaction', 'liquidity_sweep_reversal',
    'fvg_ob_retracement', 'range_trading', 'volatility_expansion', 'market_structure_reversal']) {
    assert.ok(STRATEGY_PROFILES[sid]?.primary.length, sid)
  }
  assert.equal(STRATEGY_PROFILES.trendline_pullback, undefined)
  assert.equal(STRATEGY_PROFILES.flag_channel_continuation, undefined)
})

test('evidence ids map to the drawn objects with the same source fields', () => {
  assert.equal(evidenceKeyOf(FVG), `M15:FVG:bullish:${T0}`)
  assert.equal(evidenceKeyOf(OB), `M15:ORDER_BLOCK:bullish:${T0}`)
  assert.equal(evidenceKeyOf(bos), 'M15:BOS:bullish:2026-12-01T11:00:00+00:00')
})

test('no active strategy: no profile, nothing filtered (honest empty state)', () => {
  resetForSymbol(SYM)
  load([FVG, OB, bos, pd('premium', 100, 101)])
  assert.equal(activeStrategyContext(), null)
  assert.equal(strategyRole(FVG), null)
  assert.deepEqual(ids(visibleOverlays('M15', prefsAll(true))).sort(), ids(visibleOverlays('M15', prefsAll(false))).sort())
})

test('FVG/OB retracement: own evidence primary, profile types kept, unrelated zones hidden by focus only', () => {
  resetForSymbol(SYM)
  const before = JSON.stringify([FVG, FVG_OTHER, OB, bos])
  load([FVG, FVG_OTHER, OB, bos, pd('premium', 100, 101), strat('fvg_ob_retracement', [`M15:FVG:bullish:${T0}`])])
  assert.equal(strategyRole(chartStore.engine[FVG.id]), 'evidence')
  assert.equal(strategyRole(chartStore.engine[FVG_OTHER.id]), 'primary')
  assert.equal(strategyRole(chartStore.engine[bos.id]), 'primary')
  assert.equal(strategyRole(chartStore.engine[`${SYM}:M15:pd:premium`]), 'supporting')
  const vis = visibleOverlays('M15', prefsAll(true))
  assert.ok(ids(vis).includes(FVG.id) && ids(vis).includes(OB.id))
  assert.equal(vis.find((v) => v.overlay.id === FVG.id).role, 'evidence')
  assert.equal(JSON.stringify([FVG, FVG_OTHER, OB, bos]), before, 'analytical objects are never mutated')
})

test('breakout continuation: FVG/OB hidden by focus, still in the store; focus off subdues instead', () => {
  resetForSymbol(SYM)
  load([FVG, OB, bos, strat('breakout_continuation')])
  const focused = ids(visibleOverlays('M15', prefsAll(true)))
  assert.ok(!focused.includes(FVG.id) && !focused.includes(OB.id), 'unrelated zones hidden by profile')
  assert.ok(focused.includes(bos.id), 'breakout structure drawn')
  assert.ok(allOverlays().some((o) => o.id === FVG.id), 'hidden objects are not deleted')
  const unfocused = visibleOverlays('M15', prefsAll(false))
  assert.equal(unfocused.find((v) => v.overlay.id === FVG.id)?.role, 'hidden', 'drawn (subdued by emphasis) when focus is off')
})

test('precedence: user layer toggle and Object Manager hide always win over the profile', () => {
  resetForSymbol(SYM)
  load([FVG, OB, bos, strat('fvg_ob_retracement', [`M15:FVG:bullish:${T0}`])])
  const p = prefsAll(true)
  p.byTf.M15.fvg = false
  assert.ok(!ids(visibleOverlays('M15', p)).includes(FVG.id), 'profile never re-enables a type the user switched off')
  toggleHidden(OB.id)
  assert.ok(!ids(visibleOverlays('M15', prefsAll(true))).includes(OB.id), 'Object Manager hide wins')
  toggleHidden(OB.id)
})

test('Object Manager "Show" (highlight) draws a profile-hidden object', () => {
  resetForSymbol(SYM)
  load([FVG, bos, strat('breakout_continuation')])
  chartStore.highlightIds = [FVG.id]
  assert.ok(ids(visibleOverlays('M15', prefsAll(true))).includes(FVG.id))
})

test('strategy switch updates roles; object ids and the store are unchanged (no duplicates)', () => {
  resetForSymbol(SYM)
  load([FVG, OB, bos, strat('fvg_ob_retracement')])
  const before = Object.keys(chartStore.engine).filter((k) => !k.includes(':strategy:')).sort()
  assert.equal(strategyRole(chartStore.engine[FVG.id]), 'primary')
  load([FVG, OB, bos, strat('breakout_continuation')], '2026-12-01T12:05:00+00:00')
  assert.equal(strategyRole(chartStore.engine[FVG.id]), 'hidden')
  const after = Object.keys(chartStore.engine).filter((k) => !k.includes(':strategy:')).sort()
  assert.deepEqual(after, before)
  assert.equal(Object.keys(chartStore.engine).filter((k) => k.includes(':strategy:zone:')).length, 1)
})

test('presets: strategy focus on for Clean/Standard, off for Deep Analysis', () => {
  assert.equal(presetPrefs('clean').strategyFocus, true)
  assert.equal(presetPrefs('standard').strategyFocus, true)
  assert.equal(presetPrefs('full').strategyFocus, false)
})

test('decision state: selection and entry validity are separate', () => {
  assert.equal(decisionState(null, null).status, 'UNAVAILABLE')
  const none = decisionState({ selection: { status: 'NO_ACTIVE_STRATEGY', reason: 'nothing eligible' }, lifecycle: {} }, {})
  assert.equal(none.title, 'NO ACTIVE STRATEGY')
  assert.equal(decisionState({ selection: { status: 'MIXED', reason: 'HTF conflicted' }, lifecycle: {} }, {}).title,
    'MIXED · NO ACTIVE STRATEGY')
  const s = (state, reasons = []) => ({ selection: { status: 'PRIMARY' }, active: { name: 'FVG / Order Block Retracement', direction: 'bullish' },
    lifecycle: { state, reasons } })
  const reacted = decisionState(s('WAITING_CONFIRMATION', ['LTF structure missing: no bullish BOS/CHoCH']), { action: 'WAIT' })
  assert.equal(reacted.title, 'REACTION DETECTED · WAITING FOR STRUCTURE')
  assert.equal(decisionState(s('APPROACHING'), {}).title, 'APPROACHING ZONE')
  assert.equal(decisionState(s('ENTRY_VALID'), { action: 'WAIT', lifecycle_state: 'ENTRY_VALID' }).title,
    'WAITING FOR CONFIRMATION', 'never ENTRY VALID without the Trade Plan BUY/SELL')
  const valid = decisionState(s('ENTRY_VALID'), { action: 'BUY', lifecycle_state: 'ENTRY_VALID' })
  assert.equal(valid.title, 'ENTRY VALID')
  assert.equal(valid.tone, 'entry')
})

test('projection text wraps by words instead of cutting the state name', () => {
  assert.deepEqual(wrapWords('WAITING FOR CONFIRMATION', 14, 3), ['WAITING FOR', 'CONFIRMATION'])
  assert.deepEqual(wrapWords('REACTION DETECTED · WAITING FOR STRUCTURE', 18, 2), ['REACTION DETECTED', '· WAITING FOR…'])
  assert.deepEqual(wrapWords('', 10, 2), [])
})

test('header and panel use the same decision: WATCH is never shown as waiting for confirmation', () => {
  const st = { selection: { status: 'PRIMARY' }, active: { name: 'Liquidity Sweep Reversal', direction: 'bullish' },
    lifecycle: { state: 'WATCH', reasons: ['closed 4.4 ATR from the zone'] } }
  const d = decisionState(st, { action: 'WAIT', status: 'waiting' })
  assert.equal(d.title, 'WATCHING')
  assert.equal(d.status, 'PRIMARY')
})
