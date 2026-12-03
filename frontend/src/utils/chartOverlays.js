/**
 * Chart overlay store shared by the chart, the Layer/Object managers and the AI chat.
 *
 * Three separate object sources (never mixed):
 * - "engine": deterministic objects from GET /analysis (chart_overlays). Replaced
 *   as a whole on every analysis refresh.
 * - "keyZones": supply/demand zones the engine already returns in
 *   key_levels.supply_zones / demand_zones (analysis/levels.py). Converted for
 *   display only; nothing is detected here.
 * - "annotations": AI chat commands, upserted by id, kept until cleared.
 *
 * Visibility (presets, per-timeframe toggles, relevance, HTF, individual hide)
 * only decides what is drawn. It never alters or deletes a detection result.
 */
import { reactive } from 'vue'
import { rankScenarios, tfProfile } from './chartVisuals.js'

export const TIMEFRAMES = ['M1', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1']

// Kept for compatibility with v1 preferences and the backend `layer` field.
export const LAYERS = [
  { id: 'structure', label: 'Market Structure' },
  { id: 'fvg', label: 'FVG' },
  { id: 'order_blocks', label: 'Order Blocks' },
  { id: 'liquidity', label: 'Liquidity' },
  { id: 'trendline', label: 'Trendline' },
  { id: 'sr', label: 'Support & Resistance' },
  { id: 'premium_discount', label: 'Premium & Discount' },
  { id: 'trade_plan', label: 'Trade Plan' },
  { id: 'strategy', label: 'Active Strategy' },
  { id: 'annotations', label: 'Analysis Annotations' },
]

// Layer Manager catalog. `unsupported` lists items the engine does not detect.
export const CATEGORIES = [
  { id: 'structure', label: 'Market Structure', types: [
    { id: 'HH', label: 'HH' }, { id: 'HL', label: 'HL' }, { id: 'LH', label: 'LH' }, { id: 'LL', label: 'LL' },
    { id: 'swing', label: 'First swing (unlabelled)' },
  ] },
  { id: 'events', label: 'Structure Events', types: [
    { id: 'bos', label: 'BOS' }, { id: 'choch', label: 'CHoCH' },
  ] },
  { id: 'external', label: 'External Structure (major swings)', types: [
    { id: 'ext_swing', label: 'Major swing high / low' },
    { id: 'ext_bos', label: 'External BOS' }, { id: 'ext_choch', label: 'External CHoCH' },
  ] },
  { id: 'imbalance', label: 'Imbalance', types: [{ id: 'fvg', label: 'FVG' }],
    unsupported: ['IFVG', 'BPR', 'Volume Imbalance'] },
  { id: 'liquidity', label: 'Liquidity', types: [
    { id: 'bsl', label: 'BSL' }, { id: 'ssl', label: 'SSL' }, { id: 'eqh', label: 'EQH' },
    { id: 'eql', label: 'EQL' }, { id: 'sweep', label: 'Liquidity Sweep' },
  ] },
  { id: 'institutional', label: 'Institutional Zones', types: [{ id: 'ob', label: 'Order Block' }],
    unsupported: ['Breaker Block', 'Mitigation Block'] },
  { id: 'trend', label: 'Trend Analysis', types: [{ id: 'trendline', label: 'Trendline' }],
    unsupported: ['Trend Channel'] },
  { id: 'zones', label: 'Price Zones', types: [
    { id: 'premium', label: 'Premium' }, { id: 'eq', label: 'Equilibrium' }, { id: 'discount', label: 'Discount' },
  ] },
  { id: 'sr', label: 'Support & Resistance', types: [
    { id: 'support', label: 'Support' }, { id: 'resistance', label: 'Resistance' },
    { id: 'supply', label: 'Supply' }, { id: 'demand', label: 'Demand' },
  ] },
  { id: 'strategy', label: 'Active Strategy', types: [
    { id: 'strategy', label: 'Strategy zone / invalidation / lifecycle' },
  ], unsupported: ['Trendline Pullback', 'Flag & Channel Continuation'] },
  { id: 'plan', label: 'Trade Plan', types: [{ id: 'plan', label: 'Trade Plan / WAITING' }] },
  { id: 'annotations', label: 'Analysis Annotations', types: [
    { id: 'callout', label: 'Analytical callouts' },
    { id: 'relation', label: 'Relationship arrows' },
    { id: 'scenario', label: 'Conditional scenarios' },
    { id: 'confluence', label: 'Confluence zones (overlapping objects)' },
  ], unsupported: ['Manual drawings (no drawing tools yet)', 'BPR / IFVG / Trend channel (not detected by engine)'] },
]

export const ALL_TYPES = CATEGORIES.flatMap((c) => c.types.map((t) => t.id))

export const HTF_GROUPS = [
  { id: 'structure', label: 'HTF Structure (BOS/CHoCH)', types: ['bos', 'choch'] },
  { id: 'external', label: 'HTF External Structure (major)', types: ['ext_swing', 'ext_bos', 'ext_choch'] },
  { id: 'fvg', label: 'HTF FVG', types: ['fvg'] },
  { id: 'ob', label: 'HTF Order Block', types: ['ob'] },
  { id: 'trendline', label: 'HTF Trendline', types: ['trendline'] },
  { id: 'sr', label: 'HTF S/R & Premium/Discount', types: ['support', 'resistance', 'supply', 'demand', 'premium', 'eq', 'discount'] },
]

const KINDS = new Set(['hline', 'zone', 'trendline', 'arrow', 'marker', 'label', 'position', 'callout', 'scenario'])
const COLORS = new Set(['bullish', 'bearish', 'neutral', 'info', 'warning', 'entry', 'stop', 'target'])
const STATUSES = new Set([
  'active', 'confirmed', 'candidate', 'potential', 'waiting',
  'invalidated', 'mitigated', 'taken', 'broken', 'expired',
])
export const LIVE_STATUSES = new Set(['active', 'confirmed', 'candidate', 'waiting', 'potential'])
export const HISTORICAL_STATUSES = new Set(['mitigated', 'taken', 'broken', 'expired', 'invalidated'])
const LAYER_IDS = new Set(LAYERS.map((l) => l.id))
const OVERLAY_TFS = new Set([...TIMEFRAMES, 'MTF'])

// Analysis older than this is drawn faded and flagged STALE.
export const STALE_AFTER_MS = 5 * 60 * 1000

const PREFS_V1_KEY = 'quantterminal_chart_layers' // read only (migration)
const PREFS_KEY = 'quantterminal_chart_layers_v2'

function isPrice(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0
}

export function validateOverlay(o) {
  if (!o || typeof o !== 'object') return false
  if (typeof o.id !== 'string' || !o.id || typeof o.symbol !== 'string' || !o.symbol) return false
  if (!OVERLAY_TFS.has(o.timeframe) || !LAYER_IDS.has(o.layer) || !KINDS.has(o.kind)) return false
  if (!COLORS.has(o.color) || (o.status && !STATUSES.has(o.status))) return false

  const prices = ['price', 'price_low', 'price_high', 'entry', 'stop', 'target']
    .map((k) => o[k])
    .concat((o.points || []).map((p) => p?.price))
    .filter((v) => v !== undefined && v !== null)
  if (!prices.every(isPrice)) return false

  switch (o.kind) {
    case 'hline':
    case 'marker':
    case 'label':
      return isPrice(o.price)
    case 'zone':
      return isPrice(o.price_low) && isPrice(o.price_high) && o.price_low < o.price_high
    case 'trendline':
    case 'arrow':
    case 'scenario':
      return Array.isArray(o.points) && o.points.length === 2
    case 'callout':
      return isPrice(o.price) && Array.isArray(o.meta?.sources) && o.meta.sources.length > 0
    case 'position':
      return isPrice(o.entry) && isPrice(o.stop)
    default:
      return false
  }
}

/** Object type from the deterministic id: "<symbol>:<tf>:<kind>:<...>". */
export function overlayType(o) {
  const parts = o.id.split(':')
  const kind = parts[2]
  const sub = parts[3]
  switch (kind) {
    case 'swing': return ['HH', 'HL', 'LH', 'LL'].includes(o.name) ? o.name : 'swing'
    case 'break': return sub === 'choch' ? 'choch' : 'bos'
    // External (major) structure: own id prefixes, never confused with internal.
    case 'xswing': return 'ext_swing'
    case 'xbreak': return sub === 'choch' ? 'ext_choch' : 'ext_bos'
    case 'fvg': return 'fvg'
    case 'ob': return 'ob'
    case 'liq': return ['bsl', 'ssl', 'eqh', 'eql'].includes(sub) ? sub : 'bsl'
    case 'sweep': return 'sweep'
    case 'trend': return 'trendline'
    case 'pd': return { premium: 'premium', discount: 'discount', eq: 'eq' }[sub] || 'eq'
    case 'sr': return sub === 'supports' ? 'support' : 'resistance'
    case 'sd': return sub === 'supply' ? 'supply' : 'demand'
    case 'plan':
    case 'chat':
      return 'plan'
    case 'strategy': return 'strategy'
    case 'callout': return 'callout'
    case 'rel': return 'relation'
    case 'scn': return 'scenario'
    default:
      return o.layer === 'trade_plan' ? 'plan' : 'swing'
  }
}

export function categoryOf(type) {
  return CATEGORIES.find((c) => c.types.some((t) => t.id === type))?.id || 'plan'
}

export const chartStore = reactive({
  symbol: '',
  activeTf: 'M5',
  analysisId: '',
  generatedAt: null,
  engine: {},
  keyZones: {},
  derived: {},
  annotations: {},
  highlightIds: [],
  hiddenIds: [],
  lastCommand: null,
  rejected: 0,
})

function toMap(list, symbol) {
  const map = {}
  for (const o of list || []) {
    if (o?.symbol === symbol && validateOverlay(o)) {
      map[o.id] = o
    } else {
      chartStore.rejected += 1
    }
  }
  return map
}

export function resetForSymbol(symbol) {
  chartStore.symbol = symbol
  chartStore.analysisId = ''
  chartStore.generatedAt = null
  chartStore.engine = {}
  chartStore.keyZones = {}
  chartStore.derived = {}
  chartStore.annotations = {}
  chartStore.highlightIds = []
  chartStore.hiddenIds = []
  chartStore.lastCommand = null
}

function knownId(id) {
  return Boolean(findOverlay(id))
}

export function findOverlay(id) {
  return chartStore.engine[id] || chartStore.keyZones[id] || chartStore.derived[id] || chartStore.annotations[id] || null
}

/** Where an object comes from (Object Manager grouping; never mixed). */
export function sourceOf(o) {
  if (chartStore.annotations[o.id]) return 'ai'
  if (chartStore.derived[o.id]) return overlayType(o) === 'scenario' ? 'scenario' : 'callout'
  return 'detected'
}

// Incremental update: unchanged objects keep their identity, changed ones are
// replaced, objects missing from the new snapshot are removed.
function mergeById(previous, next) {
  const out = {}
  for (const [id, o] of Object.entries(next)) {
    const old = previous[id]
    out[id] = old && JSON.stringify(old) === JSON.stringify(o) ? old : o
  }
  return out
}

/** Engine overlays from GET /analysis (action "replace"). */
export function applyOverlayPayload(payload, symbol) {
  if (!payload || payload.type !== 'chart_overlay' || payload.symbol !== symbol) return
  if (chartStore.symbol !== symbol) resetForSymbol(symbol)

  // Never let an older snapshot overwrite a newer one.
  const incoming = Date.parse(payload.generated_at_utc || '')
  const current = Date.parse(chartStore.generatedAt || '')
  if (Number.isFinite(current) && Number.isFinite(incoming) && incoming < current) return

  chartStore.engine = mergeById(chartStore.engine, toMap(payload.overlays, symbol))
  chartStore.analysisId = payload.analysis_id || ''
  chartStore.generatedAt = payload.generated_at_utc || null
  chartStore.highlightIds = chartStore.highlightIds.filter(knownId)
}

/**
 * Supply/demand zones already computed by analysis/levels.py and returned in
 * key_levels. Display conversion only: price range, timeframe, freshness.
 */
export function applyKeyLevelZones(keyLevels, symbol) {
  if (!keyLevels || keyLevels.symbol && keyLevels.symbol !== symbol) return
  if (chartStore.symbol !== symbol) return
  const zones = []
  for (const [list, type] of [[keyLevels.supply_zones, 'supply'], [keyLevels.demand_zones, 'demand']]) {
    for (const z of list || []) {
      const tf = (z.timeframes || []).find((t) => TIMEFRAMES.includes(t))
      if (!tf) continue
      zones.push({
        id: `${symbol}:${tf}:sd:${type}:${z.low}-${z.high}`,
        symbol, timeframe: tf, layer: 'sr', kind: 'zone',
        name: type === 'supply' ? 'Supply' : 'Demand',
        color: type === 'supply' ? 'bearish' : 'bullish',
        // Engine lifecycle (analysis/levels.py zone_state): closed through ->
        // invalidated, traded into -> mitigated, untouched -> active.
        status: z.invalidated ? 'invalidated' : z.is_fresh === false ? 'mitigated' : 'active',
        price_low: z.low, price_high: z.high,
        source: 'analysis.levels (key_levels)',
        meta: { touches: z.touches, fresh: z.is_fresh, invalidated: Boolean(z.invalidated),
          invalidated_time: z.invalidated_time || null },
      })
    }
  }
  chartStore.keyZones = mergeById(chartStore.keyZones, toMap(zones, symbol))
}

/** Commands from the chat response: create/update (upsert), highlight, clear. */
export function applyChartCommand(command, symbol) {
  if (!command || command.type !== 'chart_command' || command.symbol !== symbol) return null
  if (command.overlay_payload) applyOverlayPayload(command.overlay_payload, symbol)

  const summary = { highlighted: 0, created: [], cleared: false, offTimeframe: [] }
  for (const op of command.operations || []) {
    if (op.op === 'clear') {
      clearAiDrawings()
      summary.cleared = true
    } else if (op.op === 'create' || op.op === 'update') {
      const next = { ...chartStore.annotations, ...toMap(op.overlays, symbol) }
      chartStore.annotations = next
      summary.created.push(...(op.overlays || []).filter((o) => next[o.id]).map((o) => o.name))
    } else if (op.op === 'highlight') {
      const ids = (op.ids || []).filter(knownId)
      chartStore.highlightIds = ids
      summary.highlighted = ids.length
    }
  }
  chartStore.lastCommand = {
    ...summary,
    intents: command.intents || [],
    blockers: command.blockers || [],
    notes: command.notes || [],
    analysisId: command.analysis_id || '',
  }
  return chartStore.lastCommand
}

export function clearAiDrawings() {
  chartStore.annotations = {}
  chartStore.highlightIds = []
}

export function highlightLatest(activeTf) {
  chartStore.highlightIds = Object.values(chartStore.engine)
    .filter((o) => o.meta?.key && (o.timeframe === activeTf || o.timeframe === 'MTF'))
    .map((o) => o.id)
}

export function toggleHidden(id) {
  chartStore.hiddenIds = chartStore.hiddenIds.includes(id)
    ? chartStore.hiddenIds.filter((x) => x !== id)
    : [...chartStore.hiddenIds, id]
}

export function tfRank(tf) {
  return TIMEFRAMES.indexOf(tf)
}

export function allOverlays() {
  return [
    ...Object.values(chartStore.engine),
    ...Object.values(chartStore.keyZones),
    ...Object.values(chartStore.derived),
    ...Object.values(chartStore.annotations),
  ]
}

function overlayPrices(o) {
  return [o.price, o.price_low, o.price_high, o.entry, o.stop, o.target]
    .concat((o.points || []).map((p) => p.price))
    .filter((p) => typeof p === 'number')
}

function inRange(o, range) {
  if (!range) return true
  const prices = overlayPrices(o)
  if (!prices.length) return true
  const lo = Math.min(...prices)
  const hi = Math.max(...prices)
  return hi >= range.min && lo <= range.max
}

/**
 * Which overlays are drawn on a chart of `activeTf`.
 *
 * Timeframe rule: own timeframe and MTF objects; higher-timeframe objects only
 * through the HTF toggles; lower-timeframe objects never.
 *
 * "Relevant Only" (documented method): status is live (active, confirmed,
 * candidate, waiting) AND the object's price span intersects the visible price
 * range AND, for swing labels, it is one of the two most recent swings of its
 * kind on that timeframe. HTF references always use this filter, and at most
 * two per type per timeframe are shown.
 *
 * "Show history" off hides mitigated / taken / broken objects and swing labels
 * older than the last four per kind.
 */
const STRUCTURE_TYPES = new Set(['HH', 'HL', 'LH', 'LL', 'swing', 'bos', 'choch', 'ext_swing', 'ext_bos', 'ext_choch'])

// ---------------------------------------------------------------------------
// Strategy visualization profiles (presentation only; never a detection).
//
// The active strategy (engine: the strategy-layer zone overlay, meta.strategy_id
// and meta.evidence_for) picks a profile:
//   primary ..... object types the strategy's rules are built on (catalog
//                 required evidence + its confirmation structure)
//   supporting .. useful context for that strategy
//   hidden ...... context zones not used by the strategy (FOCUS_HIDE types not
//                 in primary/supporting) - hidden only while "Strategy focus" is on
//   secondary ... everything else: drawn, subdued
// The strategy's own evidence objects (evidence_for ids) are role 'evidence'
// (always drawn when their type is on, primary emphasis).
// Precedence: Object Manager hide > per-timeframe layer toggles / HTF toggles
// (the profile never re-enables a type the user switched off) > strategy
// profile > preset defaults. No active strategy -> no profile (unchanged view).
// ---------------------------------------------------------------------------
const SWINGS = ['HH', 'HL', 'LH', 'LL']
export const STRATEGY_PROFILES = {
  breakout_continuation: { primary: ['bos', 'ext_bos', 'support', 'resistance'],
    supporting: ['choch', 'ext_choch', 'bsl', 'ssl', 'sweep', ...SWINGS] },
  sr_reversal: { primary: ['support', 'resistance', 'choch', 'sweep'],
    supporting: ['bsl', 'ssl', 'eqh', 'eql', 'bos', 'ext_bos', 'ext_choch', ...SWINGS] },
  supply_demand_reaction: { primary: ['supply', 'demand', 'bos', 'choch'],
    supporting: ['ext_bos', 'ext_choch', 'bsl', 'ssl', ...SWINGS] },
  liquidity_sweep_reversal: { primary: ['sweep', 'bsl', 'ssl', 'choch'],
    supporting: ['eqh', 'eql', 'fvg', 'ob', 'bos', 'ext_choch', ...SWINGS] },
  fvg_ob_retracement: { primary: ['fvg', 'ob', 'bos', 'choch'],
    supporting: ['premium', 'discount', 'eq', 'ext_bos', 'ext_choch', 'bsl', 'ssl', ...SWINGS] },
  range_trading: { primary: ['premium', 'discount', 'eq', 'bsl', 'ssl', 'eqh', 'eql'],
    supporting: ['support', 'resistance', 'sweep', ...SWINGS] },
  volatility_expansion: { primary: ['fvg', 'bos', 'ext_bos'],
    supporting: ['choch', 'bsl', 'ssl', 'sweep', ...SWINGS] },
  market_structure_reversal: { primary: ['choch', 'ext_choch', 'sweep', ...SWINGS],
    supporting: ['bos', 'ext_bos', 'bsl', 'ssl', 'fvg', 'ob'] },
}
const FOCUS_HIDE = new Set(['fvg', 'ob', 'supply', 'demand', 'premium', 'discount', 'eq', 'eqh', 'eql', 'trendline'])
const SYSTEM_TYPES = new Set(['strategy', 'plan', 'scenario'])

/** The active strategy as the engine drew it (null when none). */
export function activeStrategyContext() {
  const zone = Object.values(chartStore.engine).find((o) => o.id.includes(':MTF:strategy:zone:'))
  if (!zone?.meta?.strategy_id) return null
  return {
    strategyId: zone.meta.strategy_id,
    profile: STRATEGY_PROFILES[zone.meta.strategy_id] || null,
    evidence: new Set(zone.meta.evidence_for || []),
    lifecycle: zone.meta.lifecycle || null,
  }
}

/** Evidence id (strategy/evidence.py format) of a drawn engine object, when
 * the object carries the same source fields; null otherwise. */
export function evidenceKeyOf(o) {
  const type = overlayType(o)
  const dir = o.color
  switch (type) {
    case 'fvg': return o.meta?.formed_time ? `${o.timeframe}:FVG:${dir}:${o.meta.formed_time}` : null
    case 'ob': return o.time_start ? `${o.timeframe}:ORDER_BLOCK:${dir}:${o.time_start}` : null
    case 'bos':
    case 'choch': return o.meta?.break_time ? `${o.timeframe}:${type === 'bos' ? 'BOS' : 'CHoCH'}:${dir}:${o.meta.break_time}` : null
    case 'sweep': return o.time_start ? `${o.timeframe}:LIQUIDITY_SWEEP:${o.id.includes(':sweep:bsl:') ? 'BSL' : 'SSL'}:${o.time_start}` : null
    case 'bsl':
    case 'ssl': return o.time_start ? `${o.timeframe}:LIQUIDITY_POOL:${type.toUpperCase()}:${o.time_start}` : null
    default: return null
  }
}

/** Presentation role of an object under the active strategy profile:
 * 'evidence' (the strategy's own evidence object) | 'primary' | 'supporting' |
 * 'secondary' | 'hidden', or null (no active strategy / no profile). */
export function strategyRole(o, ctx = activeStrategyContext()) {
  if (!ctx?.profile) return null
  const type = overlayType(o)
  if (SYSTEM_TYPES.has(type) || chartStore.annotations[o.id]) return 'primary'
  if (chartStore.derived[o.id]) return 'supporting'
  const key = evidenceKeyOf(o)
  if (key && ctx.evidence.has(key)) return 'evidence'
  if (ctx.profile.primary.includes(type)) return 'primary'
  if (ctx.profile.supporting.includes(type)) return 'supporting'
  return FOCUS_HIDE.has(type) ? 'hidden' : 'secondary'
}

export function visibleOverlays(activeTf, prefs, range = null) {
  const tfPrefs = prefs.byTf[activeTf] || {}
  const profile = tfProfile(activeTf)
  const hidden = new Set(chartStore.hiddenIds)
  const highlighted = new Set(chartStore.highlightIds)
  const strategyCtx = activeStrategyContext()
  const focus = prefs.strategyFocus !== false
  const swingRank = new Map()
  const bySwingKind = {}
  for (const o of Object.values(chartStore.engine)) {
    // Internal and external (major) swings are ranked separately.
    const prefix = o.id.split(':')[2]
    if (prefix !== 'swing' && prefix !== 'xswing') continue
    const key = `${prefix}:${o.timeframe}:${o.meta?.swing_type}`
    ;(bySwingKind[key] ||= []).push(o)
  }
  for (const list of Object.values(bySwingKind)) {
    list.sort((a, b) => Date.parse(b.time_start) - Date.parse(a.time_start))
    list.forEach((o, i) => swingRank.set(o.id, i))
  }

  const out = []
  const htfCount = {}
  for (const o of allOverlays()) {
    if (hidden.has(o.id)) continue
    const type = overlayType(o)
    const own = o.timeframe === activeTf || o.timeframe === 'MTF'
    // Current-timeframe objects follow the per-timeframe type toggles; HTF
    // references follow only their own HTF toggles (separate controls).
    if (own && !tfPrefs[type]) continue

    const historical = HISTORICAL_STATUSES.has(o.status)
    const rank = swingRank.get(o.id)
    // Strategy profile (presentation): highlighted objects are never hidden.
    const role = strategyRole(o, strategyCtx)
    if (focus && role === 'hidden' && !highlighted.has(o.id)) continue

    if (own) {
      // Scenarios: primary/unranked always (when the layer is on); secondary
      // stays accessible (faint) except in minimal-label mode.
      if (type === 'scenario' && o.meta?.tier === 'secondary' && prefs.labels === 'minimal') continue
      // Macro charts (H4/D1 profile) keep historical structure, faded.
      const keepStructure = profile.structureHistory && STRUCTURE_TYPES.has(type)
      if (!prefs.showHistory && !keepStructure && (historical || (rank !== undefined && rank >= 4))) continue
      if (prefs.relevantOnly && o.timeframe !== 'MTF') {
        if (!LIVE_STATUSES.has(o.status) || !inRange(o, range)) continue
        if (rank !== undefined && rank >= 2) continue
      }
      out.push({ overlay: o, htf: false, type, swingRank: rank, role })
      continue
    }

    if (tfRank(o.timeframe) <= tfRank(activeTf)) continue
    // Timeframe profile: only the reference timeframes relevant to this chart
    // (e.g. M5 -> H1/H4 only), never every higher timeframe.
    if (!profile.htfTimeframes.includes(o.timeframe)) continue
    const group = HTF_GROUPS.find((g) => g.types.includes(type))
    if (!group || !prefs.htf[group.id]) continue
    if (!LIVE_STATUSES.has(o.status) || !inRange(o, range)) continue
    const key = `${o.timeframe}:${type}`
    htfCount[key] = (htfCount[key] || 0) + 1
    if (htfCount[key] > 2) continue
    out.push({ overlay: o, htf: true, type, swingRank: rank, role })
  }
  return out
}

export function highlightedTimeframes(activeTf) {
  const tfs = new Set()
  for (const id of chartStore.highlightIds) {
    const o = findOverlay(id)
    if (o && o.timeframe !== 'MTF' && o.timeframe !== activeTf) tfs.add(o.timeframe)
  }
  return [...tfs].sort((a, b) => tfRank(a) - tfRank(b))
}

// ---------------------------------------------------------------------------
// Presets and per-timeframe defaults (visualization preferences only)
// ---------------------------------------------------------------------------

const ON = (tfs) => Object.fromEntries(TIMEFRAMES.map((tf) => [tf, tfs.includes(tf)]))
const ALL_TF = TIMEFRAMES
const FROM = (tf) => TIMEFRAMES.slice(TIMEFRAMES.indexOf(tf))

// Default visibility table (STANDARD): configurable, not a detection limit.
const STANDARD_TABLE = {
  HH: ALL_TF, HL: ALL_TF, LH: ALL_TF, LL: ALL_TF, swing: [],
  bos: ALL_TF, choch: ALL_TF,
  // Own-timeframe external structure on macro charts only; lower charts get it
  // as subdued HTF context (HTF group "external").
  ext_swing: FROM('H4'), ext_bos: FROM('H4'), ext_choch: FROM('H4'),
  fvg: ALL_TF,
  ob: FROM('M5'),
  bsl: ALL_TF, ssl: ALL_TF, sweep: ALL_TF,
  eqh: FROM('M5'), eql: FROM('M5'),
  trendline: FROM('M30'),
  premium: FROM('M5'), eq: FROM('M5'), discount: FROM('M5'),
  support: FROM('M15'), resistance: FROM('M15'),
  supply: [], demand: [],
  plan: ALL_TF,
  strategy: ALL_TF,
  callout: ALL_TF, relation: [], scenario: ALL_TF, confluence: ALL_TF,
}

const CLEAN_TABLE = {
  ...Object.fromEntries(ALL_TYPES.map((t) => [t, []])),
  HH: ALL_TF, HL: ALL_TF, LH: ALL_TF, LL: ALL_TF,
  bos: ALL_TF, choch: ALL_TF,
  ext_bos: FROM('H4'), ext_choch: FROM('H4'),
  fvg: ALL_TF, ob: FROM('M5'),
  bsl: ALL_TF, ssl: ALL_TF, sweep: ALL_TF,
  support: FROM('M15'), resistance: FROM('M15'),
  plan: ALL_TF,
  strategy: ALL_TF,
  scenario: ALL_TF,
}

const FULL_TABLE = Object.fromEntries(ALL_TYPES.map((t) => [t, ALL_TF]))

// `full` keeps its key for saved preferences; it is the DEEP ANALYSIS mode.
export const PRESETS = {
  clean: { label: 'Clean', table: CLEAN_TABLE, relevantOnly: true, showHistory: false, labels: 'minimal',
    htf: { structure: false, external: true, fvg: false, ob: false, trendline: false, sr: true } },
  standard: { label: 'Standard', table: STANDARD_TABLE, relevantOnly: false, showHistory: false, labels: 'normal',
    htf: { structure: false, external: true, fvg: true, ob: true, trendline: false, sr: true } },
  full: { label: 'Deep Analysis', table: FULL_TABLE, relevantOnly: false, showHistory: true, labels: 'normal',
    htf: { structure: true, external: true, fvg: true, ob: true, trendline: true, sr: true } },
}

export function presetPrefs(name) {
  const p = PRESETS[name] || PRESETS.standard
  const byTf = {}
  for (const tf of TIMEFRAMES) {
    byTf[tf] = Object.fromEntries(ALL_TYPES.map((t) => [t, (p.table[t] || []).includes(tf)]))
  }
  return {
    version: 2, preset: name, byTf,
    relevantOnly: p.relevantOnly, showHistory: p.showHistory, labels: p.labels, htf: { ...p.htf },
    // Strategy focus: the active strategy's profile hides unrelated context
    // zones (user setting; Deep Analysis shows everything).
    strategyFocus: name !== 'full',
  }
}

const V1_LAYER_TYPES = {
  structure: ['HH', 'HL', 'LH', 'LL', 'swing', 'bos', 'choch', 'ext_swing', 'ext_bos', 'ext_choch'],
  fvg: ['fvg'], order_blocks: ['ob'],
  liquidity: ['bsl', 'ssl', 'eqh', 'eql', 'sweep'],
  trendline: ['trendline'], sr: ['support', 'resistance'],
  premium_discount: ['premium', 'eq', 'discount'], trade_plan: ['plan'], strategy: ['strategy'],
}

export function loadLayerPrefs() {
  try {
    const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || 'null')
    if (saved?.version === 2 && saved.byTf) {
      const base = presetPrefs(saved.preset || 'standard')
      for (const tf of TIMEFRAMES) base.byTf[tf] = { ...base.byTf[tf], ...(saved.byTf[tf] || {}) }
      return { ...base, ...saved, byTf: base.byTf, htf: { ...base.htf, ...(saved.htf || {}) } }
    }
  } catch {
    // Corrupt value: fall back to defaults without touching other keys.
  }

  const prefs = presetPrefs('standard')
  try {
    // One-time migration from v1: layers the user switched off stay off.
    const v1 = JSON.parse(localStorage.getItem(PREFS_V1_KEY) || 'null')
    for (const [layer, on] of Object.entries(v1?.layers || {})) {
      if (on !== false) continue
      for (const tf of TIMEFRAMES) for (const t of V1_LAYER_TYPES[layer] || []) prefs.byTf[tf][t] = false
    }
    if (v1?.showHtf) prefs.htf = { ...prefs.htf, fvg: true, ob: true }
  } catch {
    // ignore unreadable v1 preferences
  }
  return prefs
}

export function saveLayerPrefs(prefs) {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify(prefs))
  } catch {
    // Storage full/blocked: preferences simply are not persisted.
  }
}

// ---------------------------------------------------------------------------
// Derived annotations: callouts, relationship arrows, conditional scenarios.
// Built only from objects/conditions the engine already produced; every item
// lists its source ids in meta.sources. Nothing is detected here.
// ---------------------------------------------------------------------------

function callout(symbol, tf, key, title, price, time, sources, extra = {}) {
  return {
    id: `${symbol}:${tf}:callout:${key}`,
    symbol, timeframe: tf, layer: 'annotations', kind: 'callout',
    name: title, color: extra.color || 'info', status: 'active',
    price, time_start: time || undefined,
    source: `callout: ${extra.rule || key}`,
    meta: { sources, text: extra.text || '', priority: extra.priority || 1 },
  }
}

/**
 * Callout rules (documented, deterministic):
 * 1. Structure event: each BOS / CHoCH object -> "<dir> BOS confirmed" /
 *    "<dir> CHoCH confirmed" at its break candle (engine: closed-candle break).
 * 2. Sweep: each BSL/SSL sweep marker -> "Buy/Sell-side liquidity swept".
 * 3. Proximity: fresh FVG / Order Block whose engine distance_atr <= 1.0 ->
 *    "Price inside/near <zone>" (distance from ai/desk.py, not recomputed).
 * 4. Premium/discount: engine P/D state per timeframe -> "Price in premium /
 *    discount / equilibrium (<tf> range)".
 * 5. HTF conflict: market_bias.conflicts -> "Timeframe conflict".
 */
export function buildDerived({ symbol, marketBias, scenarios, currentPrice, selectedName = null, stale = false, tradePlan = null }) {
  if (!symbol || chartStore.symbol !== symbol) return
  const out = []
  const engine = Object.values(chartStore.engine)

  for (const o of engine) {
    const type = overlayType(o)
    const dir = o.name.includes('↑') ? 'Bullish' : o.name.includes('↓') ? 'Bearish' : ''
    if (type === 'bos' || type === 'choch') {
      out.push(callout(symbol, o.timeframe, `event:${o.id}`,
        type === 'bos' ? `${dir} BOS confirmed` : `${dir} CHoCH confirmed`,
        o.price, o.time_end, [o.id],
        { color: o.color, priority: 2, rule: 'structure event', text: o.meta?.verdict || '' }))
    } else if (type === 'sweep') {
      const bsl = o.id.includes(':sweep:bsl:')
      out.push(callout(symbol, o.timeframe, `sweep:${o.id}`,
        bsl ? 'Buy-side liquidity swept' : 'Sell-side liquidity swept',
        o.price, o.time_start, [o.id],
        { color: o.color, priority: 2, rule: 'liquidity sweep', text: o.meta?.verdict || '' }))
    } else if ((type === 'fvg' || type === 'ob') && o.status === 'active') {
      const d = o.meta?.distance_atr
      if (typeof d === 'number' && d <= 1.0) {
        out.push(callout(symbol, o.timeframe, `near:${o.id}`,
          `${d === 0 ? 'Price inside' : 'Price near'} ${o.name.toLowerCase()}`,
          (o.price_low + o.price_high) / 2, null, [o.id],
          { color: o.color, rule: 'proximity (engine distance_atr <= 1.0)',
            text: d === 0 ? 'Current price is inside the zone.' : `${d} ATR away (engine distance).` }))
      }
    } else if (type === 'eq' && o.meta?.state) {
      const state = o.meta.state
      out.push(callout(symbol, o.timeframe, `pd:${o.id}`,
        `Price in ${state} (${o.timeframe} range)`, o.price, null, [o.id],
        { color: state === 'premium' ? 'bearish' : state === 'discount' ? 'bullish' : 'neutral',
          rule: 'premium/discount state', text: `Position ${o.meta.pos} of the dealing range.` }))
    }
  }

  const conflicts = marketBias?.conflicts || []
  if (conflicts.length && typeof currentPrice === 'number') {
    out.push(callout(symbol, 'MTF', 'conflict', 'Timeframe conflict', currentPrice, null,
      ['market_bias.conflicts'], { color: 'warning', rule: 'market_bias.conflicts', text: conflicts.slice(0, 2).join(' · ') }))
  }

  // Relationship arrows: the liquidity level that was swept -> the sweep candle.
  for (const sweep of engine.filter((o) => overlayType(o) === 'sweep')) {
    const side = sweep.id.includes(':sweep:bsl:') ? 'bsl' : 'ssl'
    const level = engine.find((o) => o.timeframe === sweep.timeframe && overlayType(o) === side)
    if (!level?.time_start || !sweep.time_start) continue
    out.push({
      id: `${symbol}:${sweep.timeframe}:rel:sweep:${sweep.id}`,
      symbol, timeframe: sweep.timeframe, layer: 'annotations', kind: 'arrow',
      name: `${side.toUpperCase()} → sweep`, color: sweep.color, status: 'confirmed',
      points: [{ time: level.time_start, price: level.price }, { time: sweep.time_start, price: sweep.price }],
      source: 'relationship: swept level -> sweep candle', meta: { sources: [level.id, sweep.id] },
    })
  }

  // Conditional scenarios: engine scenarios with a trigger level only. Drawn as
  // dashed projections to the right of the last candle, labelled CONDITIONAL,
  // never as a prediction or a target.
  // While the Trade Plan is not executable (WAIT), nothing is drawn as if it
  // were: the plan's own scenario is not projected (the plan's WAITING label
  // marks its trigger; the strategy invalidation line its invalidation), the
  // other candidates are capped at SECONDARY (no TRIGGER / INVALIDATION /
  // TARGET tags) and no target is attached.
  const executable = ['BUY', 'SELL'].includes(String(tradePlan?.action || '').toUpperCase())
  const planName = tradePlan?.scenario_name
  const items = [...(scenarios?.intraday_scenarios || []), ...(scenarios?.scalp_scenarios || [])]
    .filter((sc) => typeof sc.trigger_reference === 'number' && !String(sc.status || '').includes('invalid'))
    .filter((sc) => executable || sc.name !== planName)
  // Visual priority only (see chartVisuals.rankScenarios); never changes validity.
  const ranks = Object.fromEntries(
    rankScenarios(items, { selectedName, htfDirection: marketBias?.htf?.direction, stale })
      .map((r) => [r.name, executable ? r : { ...r, tier: 'secondary' }])
  )
  for (const sc of items) {
    if (typeof currentPrice !== 'number') continue
    // Direction as the engine wrote it; a mixed/undirected scenario stays neutral.
    const dirText = String(sc.direction || sc.name || '')
    const color = dirText.includes('bear') ? 'bearish' : dirText.includes('bull') ? 'bullish' : 'neutral'
    const rank = ranks[sc.name]
    out.push({
      id: `${symbol}:MTF:scn:${sc.name}`,
      symbol, timeframe: 'MTF', layer: 'annotations', kind: 'scenario',
      name: `CONDITIONAL · ${String(sc.name).replace(/_/g, ' ')}`,
      color, status: 'potential',
      points: [{ time: null, price: currentPrice }, { time: null, price: sc.trigger_reference }],
      source: 'scenario.trigger_reference / invalidation_reference',
      meta: {
        sources: [`scenario:${sc.name}`],
        trigger: sc.trigger, invalidation: sc.invalidation,
        invalidation_price: typeof sc.invalidation_reference === 'number' ? sc.invalidation_reference : null,
        // Target only when the existing trade plan belongs to this scenario
        // and is executable (BUY/SELL); a WAIT plan never shows a target.
        target_price: executable && planName === sc.name && typeof tradePlan?.target_price === 'number'
          ? tradePlan.target_price : null,
        conviction: sc.conviction, confirmed: Boolean(sc.trigger_confirmed),
        text: [
          sc.trigger ? `requires: ${String(sc.trigger).replace(/_/g, ' ')}` : `trigger ${sc.trigger_reference}`,
          sc.invalidation ? `invalid: ${String(sc.invalidation).replace(/_/g, ' ')}` : null,
          'references only (trigger / invalidation / target when the plan provides one); no price path implied; conditional, not a forecast',
        ].filter(Boolean).join(' · '),
        tier: rank?.tier || 'secondary', muted: Boolean(rank?.muted), rank: rank?.rank,
        rank_reasons: rank?.reasons || [],
      },
    })
  }

  chartStore.derived = mergeById(chartStore.derived, toMap(out, symbol))
}
