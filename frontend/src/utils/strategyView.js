/**
 * Display helpers for the strategy-era dashboard. Pure functions: they only
 * relabel / order values the backend already returned; nothing here computes
 * an entry, stop, target, RR or a trade decision (the Trade Plan does).
 */

const EXECUTABLE = new Set(['BUY', 'SELL'])

/**
 * ENTRY VALID is shown only when the backend Trade Plan says BUY/SELL AND its
 * strategy lifecycle is exactly ENTRY_VALID. Both values are copied from the
 * plan; nothing is recomputed here.
 */
export function isEntryValid(tradePlan) {
  return EXECUTABLE.has(String(tradePlan?.action || '').toUpperCase()) && tradePlan?.lifecycle_state === 'ENTRY_VALID'
}

/**
 * How one scenario card must be presented next to the authoritative Trade Plan.
 * - The plan's own scenario (trade_plan.scenario_name) is the only one that can
 *   show an entry, and only when isEntryValid(trade_plan).
 * - Every other scenario is a candidate: its `status` / `trigger_confirmed` come
 *   from the scenario classifier (breakout / rejection read), NOT from the plan,
 *   so they are never shown as ACTIVE / CONFIRMED.
 */
export function scenarioCardView(scenario, tradePlan) {
  const plan = tradePlan || {}
  const isPlan = Boolean(scenario?.name) && scenario.name === plan.scenario_name
  const action = String(plan.action || 'WAIT').toUpperCase()
  const status = String(plan.status || 'waiting')
  const met = scenario?.trigger_confirmed === true
  if (isPlan) {
    const entry = isEntryValid(plan)
    const lifecycle = String(plan.lifecycle_state || 'n/a').replace(/_/g, ' ')
    return {
      role: 'plan',
      roleText: 'TRADE PLAN SCENARIO',
      statusText: `Trade Plan: ${action} · ${status.replace(/_/g, ' ')}`
        + (plan.lifecycle_state ? ` · lifecycle ${lifecycle}` : ''),
      confirmText: entry ? `ENTRY VALID · ${action} (Trade Plan)`
        : EXECUTABLE.has(action) ? `PLAN ${action} · LIFECYCLE ${lifecycle} · NOT ENTRY VALID`
          : met ? `TRIGGER CANDLE CLOSED · PLAN ${action} (${status.replace(/_/g, ' ')})`
            : 'AWAITING TRIGGER CANDLE',
      confirmClass: entry ? 'badge-bullish' : met || EXECUTABLE.has(action) ? 'badge-warning' : 'badge-neutral',
      entryValid: entry,
    }
  }
  const classifier = { active: 'strong conditions', conditional: 'conditional', invalidated: 'invalidated' }[scenario?.status]
    || String(scenario?.status || 'n/a')
  return {
    role: 'candidate',
    roleText: 'CANDIDATE · NOT THE TRADE PLAN',
    statusText: `classifier: ${classifier}`,
    confirmText: met ? 'CLASSIFIER CONDITION MET · NOT AN ENTRY' : 'AWAITING TRIGGER CANDLE',
    confirmClass: 'badge-neutral',
    entryValid: false,
  }
}

/** Plan scenario first, then the engine's candidate lists (order kept). */
export function orderedScenarios(scenarios, tradePlan) {
  const s = scenarios || {}
  const tag = (list, group) => (list || []).map((x) => ({ ...x, group }))
  const all = [...tag(s.strategy_scenarios, 'strategy'), ...tag(s.scalp_scenarios, 'scalp'), ...tag(s.intraday_scenarios, 'intraday')]
  const seen = new Set()
  const unique = all.filter((x) => (seen.has(x.name) ? false : seen.add(x.name)))
  const planName = tradePlan?.scenario_name
  return [...unique.filter((x) => x.name === planName), ...unique.filter((x) => x.name !== planName)]
}

/**
 * Evidence id "<TF>:<TYPE>:<side|direction>:<event time>" -> readable label that
 * keeps the event time, so different events of the same type stay distinguishable.
 */
export function evidenceLabel(id) {
  const parts = String(id).split(':')
  if (parts.length < 3) return String(id)
  const [tf, type] = parts
  const rest = parts.slice(2).join(':')
  const m = rest.match(/^(?:([A-Za-z]+):)?(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/)
  const side = m ? m[1] : parts[2]
  const when = m ? ` ${m[4]}/${m[3]} ${m[5]}:${m[6]}` : ''
  return `${tf} ${String(type).replace(/_/g, ' ')}${side ? ` ${side}` : ''}${when}`
}

/** Greedy word wrap to at most `maxLines` lines of `maxChars` (last line
 * ellipsised when text remains). Display only. */
export function wrapWords(text, maxChars, maxLines) {
  const words = String(text || '').split(/\s+/).filter(Boolean)
  const lines = []
  let cur = ''
  for (const w of words) {
    const next = cur ? `${cur} ${w}` : w
    if (next.length <= maxChars) { cur = next; continue }
    if (cur) lines.push(cur)
    cur = w.length > maxChars ? `${w.slice(0, maxChars - 1)}…` : w
  }
  if (cur) lines.push(cur)
  if (lines.length > maxLines) {
    const kept = lines.slice(0, maxLines)
    const last = kept[maxLines - 1]
    kept[maxLines - 1] = last.length >= maxChars ? `${last.slice(0, maxChars - 1)}…` : `${last}…`
    return kept
  }
  return lines
}

/** Drop repeated ids only (exact same evidence identity); order kept. */
export function uniqueIds(ids) {
  const seen = new Set()
  return (ids || []).filter((id) => (seen.has(id) ? false : seen.add(id)))
}

/**
 * Market decision state for the chart / panel, from the engine only:
 * strategy.selection (PRIMARY / NO_ACTIVE_STRATEGY / MIXED), the lifecycle
 * state and reasons, and the Trade Plan action. Selection and entry validity
 * stay separate: a PRIMARY strategy is "ENTRY VALID" only through isEntryValid.
 */
const STATE_TEXT = {
  WATCH: 'WATCHING', APPROACHING: 'APPROACHING ZONE', IN_ZONE: 'IN ZONE',
  WAITING_CONFIRMATION: 'WAITING FOR CONFIRMATION', ENTRY_VALID: 'ENTRY VALID',
  INVALIDATED: 'INVALIDATED', EXPIRED: 'EXPIRED',
}
export function decisionState(strategy, tradePlan) {
  const sel = strategy?.selection
  const life = strategy?.lifecycle || {}
  if (!strategy) return { status: 'UNAVAILABLE', title: 'STRATEGY ENGINE UNAVAILABLE', detail: '', tone: 'neutral' }
  const status = sel?.status || (strategy.active ? 'PRIMARY' : 'NO_ACTIVE_STRATEGY')
  if (status !== 'PRIMARY') {
    return {
      status,
      title: status === 'MIXED' ? 'MIXED · NO ACTIVE STRATEGY' : 'NO ACTIVE STRATEGY',
      detail: sel?.reason || (life.reasons || [])[0] || '',
      tone: 'neutral',
    }
  }
  const reasons = life.reasons || []
  const reacted = reasons.some((r) => String(r).startsWith('LTF structure missing'))
  let title = STATE_TEXT[life.state] || String(life.state || 'WATCHING').replace(/_/g, ' ')
  if (life.state === 'WAITING_CONFIRMATION' && reacted) title = 'REACTION DETECTED · WAITING FOR STRUCTURE'
  // ENTRY VALID only with the Trade Plan's own BUY/SELL (single source).
  if (life.state === 'ENTRY_VALID' && !isEntryValid(tradePlan)) title = 'WAITING FOR CONFIRMATION'
  return {
    status,
    title,
    strategy: strategy.active?.name || '',
    direction: strategy.active?.direction || '',
    detail: reasons[0] || '',
    tone: isEntryValid(tradePlan) ? 'entry' : ['INVALIDATED', 'EXPIRED'].includes(life.state) ? 'neutral' : 'waiting',
  }
}

/**
 * The analysis is stale when the newest market data it was built from (its
 * last closed M1 bar, from the engine's timeframe freshness) lags the chart's
 * newest candle by more than `limitMs` plus one chart bar. Falls back to the
 * plan's confirmation candle. Both sides are MT5 feed times, never a clock.
 */
export function isAnalysisStale({ analysisDataTime, analysisCandleTime, chartTimes, limitMs }) {
  const ref = Date.parse(analysisDataTime || '') || Date.parse(analysisCandleTime || '')
  const times = (chartTimes || []).filter(Number.isFinite)
  if (!Number.isFinite(ref) || !times.length) return false
  const latest = Math.max(...times)
  const bar = times.length > 1 ? times[times.length - 1] - times[times.length - 2] : 0
  return latest - ref > limitMs + bar
}
