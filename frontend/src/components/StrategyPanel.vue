<script setup>
import { computed } from 'vue'
import { engineText, formatPrice } from '../utils/formatters'
import { decisionState, evidenceLabel, isEntryValid, uniqueIds } from '../utils/strategyView'

// Adaptive strategy engine output (GET /analysis -> strategy, intelligence).
// Display only: nothing is selected, scored or computed here.
const props = defineProps({
  strategy: { type: Object, default: null },
  intelligence: { type: Object, default: null },
  tradePlan: { type: Object, default: null },
  symbol: { type: String, default: 'XAUUSDm' },
})

const LIFECYCLE_CLS = {
  ENTRY_VALID: 'badge-bullish', WAITING_CONFIRMATION: 'badge-info', IN_ZONE: 'badge-info',
  APPROACHING: 'badge-warning', WATCH: 'badge-neutral', INVALIDATED: 'badge-bearish', EXPIRED: 'badge-neutral',
}
const DIR_CLS = { bullish: 'badge-bullish', bearish: 'badge-bearish' }

const s = computed(() => props.strategy || {})
const active = computed(() => s.value.active || null)
const life = computed(() => s.value.lifecycle || {})
const mtf = computed(() => props.intelligence?.mtf || null)
const regimes = computed(() => props.intelligence?.regimes || {})
const alerts = computed(() => s.value.alerts || [])
const others = computed(() => (s.value.candidates || []).filter((c) => c.key !== active.value?.key).slice(0, 5))
const unsupported = computed(() => s.value.unsupported || [])

const price = (v) => (v !== null && v !== undefined ? formatPrice(v, props.symbol) : '—')
const human = (t) => engineText(t, props.symbol)
const zoneText = (z) => {
  if (!z || z.low == null || z.high == null) return '—'
  return z.low === z.high ? price(z.low) : `${price(z.low)} – ${price(z.high)}`
}
// Evidence ids are unique per event (timeframe, type, direction, event time);
// the label keeps the event time so different events never look duplicated.
const evidenceFor = computed(() => uniqueIds(active.value?.evidence_for))
const evidenceAgainst = computed(() => uniqueIds(active.value?.evidence_against))
const time = (iso) => (iso ? String(iso).slice(5, 16).replace('T', ' ') : '')

// Entry only when the lifecycle is ENTRY_VALID AND the plan action is BUY/SELL (engine).
const entryReady = computed(() => life.value.state === 'ENTRY_VALID' && ['BUY', 'SELL'].includes(props.tradePlan?.action))

// Market decision (engine selection view; nothing re-ranked here).
const selection = computed(() => s.value.selection || null)
const decision = computed(() => decisionState(props.strategy, props.tradePlan))
const DECISION_CLS = { PRIMARY: 'badge-info', NO_ACTIVE_STRATEGY: 'badge-neutral', MIXED: 'badge-warning' }
const waitingFor = computed(() => {
  if (!active.value || isEntryValid(props.tradePlan)) return []
  const out = [...(life.value.reasons || [])]
  for (const m of life.value.confirmation_evidence?.missing || []) {
    if (!out.some((r) => r.includes(m))) out.push(`LTF: ${m}`)
  }
  return out.slice(0, 4)
})
const candleEv = computed(() => life.value.candle_evidence || null)
const plan = computed(() => props.tradePlan || {})
const planRr = computed(() => plan.value.rr_net ?? plan.value.rr_ratio)
</script>

<template>
  <div class="card-box strategy-module">
    <div class="card-header">
      <span class="card-title">ADAPTIVE STRATEGY</span>
      <span class="sp-head-right">
        <span class="badge badge-neutral" title="Analysis only. No order is ever sent.">SHADOW MODE</span>
        <span v-if="life.state" class="badge" :class="LIFECYCLE_CLS[life.state] || 'badge-neutral'">{{ human(life.state) }}</span>
      </span>
    </div>

    <div class="card-body">
      <div v-if="!strategy" class="text-xs text-muted">Strategy engine output not available.</div>

      <template v-else>
        <!-- Market decision: selection status, why, what next, invalidation, plan -->
        <div class="sp-decision">
          <div class="sp-title-row">
            <span class="badge" :class="DECISION_CLS[decision.status] || 'badge-neutral'">{{ decision.status === 'PRIMARY' ? 'PRIMARY STRATEGY' : decision.title }}</span>
            <strong v-if="decision.status === 'PRIMARY'">{{ decision.title }}</strong>
            <span v-if="selection?.counts" class="text-xs text-muted">
              {{ selection.counts.eligible }} eligible of {{ selection.counts.evaluated }} evaluated setups
            </span>
          </div>
          <div v-if="decision.status !== 'PRIMARY'" class="text-xs text-amber sp-gap">{{ decision.detail }}</div>
          <div v-if="selection?.contested" class="text-xs text-amber sp-gap">
            An eligible setup in the opposite direction exists (see alternatives): the market is not one-sided.
          </div>
          <div v-if="active && selection?.learning" class="text-xs sp-gap">
            <span class="rule-label">What this strategy means</span>
            <div class="text-muted">{{ selection.learning.what }}</div>
          </div>
          <div v-if="selection?.why_selected?.length" class="sp-reasons text-xs">
            <span class="rule-label">Why selected</span>
            <ul><li v-for="w in selection.why_selected" :key="w">{{ w }}</li></ul>
          </div>
          <div v-if="waitingFor.length" class="sp-reasons text-xs">
            <span class="rule-label">Waiting for</span>
            <ul><li v-for="w in waitingFor" :key="w">{{ w }}</li></ul>
          </div>
          <div v-if="candleEv && (candleEv.aligned.length || candleEv.opposed.length)" class="text-xs sp-gap">
            <span class="rule-label">Candle evidence ({{ candleEv.timeframe }} {{ time(candleEv.candle_time) }})</span>
            <span v-if="candleEv.aligned.length" class="text-green"> {{ candleEv.aligned.map(human).join(', ') }}</span>
            <span v-if="candleEv.opposed.length" class="text-red"> · against: {{ candleEv.opposed.map(human).join(', ') }}</span>
            <span class="text-muted"> · {{ candleEv.note }}</span>
          </div>
          <div v-if="active" class="text-xs sp-gap">
            <span class="rule-label">Invalidates the thesis</span>
            {{ active.rules?.invalidation }}
            <span class="font-mono text-red"> ({{ price(active.invalidation_price) }})</span>
          </div>
          <div class="text-xs sp-gap">
            <span class="rule-label">Trade Plan</span>
            <span class="font-mono">
              {{ plan.action || 'WAIT' }} · {{ human(plan.status || 'waiting') }}
              <template v-if="plan.entry_price != null"> · E {{ price(plan.entry_price) }}</template>
              <template v-if="plan.stop_price != null"> · SL {{ price(plan.stop_price) }}</template>
              <template v-if="plan.target_price != null"> · TP {{ price(plan.target_price) }}</template>
              <template v-if="planRr != null"> · RR {{ planRr }}{{ plan.rr_net != null ? ' net' : '' }}</template>
            </span>
            <span class="text-muted"> (Trade Plan is the only source of levels and RR)</span>
          </div>
          <div v-if="selection?.alternatives?.length" class="sp-reasons text-xs">
            <span class="rule-label">Alternatives (not selected)</span>
            <ul>
              <li v-for="a in selection.alternatives" :key="a.key">
                <strong>{{ a.name }}</strong>
                <span :class="a.direction === 'bullish' ? 'text-green' : 'text-red'"> {{ a.direction }}</span>
                {{ a.timeframe }} · score {{ a.score }} — {{ a.why_secondary }}.
                <span class="text-muted">Could become primary if {{ a.could_become_primary }}.</span>
              </li>
            </ul>
          </div>
        </div>
        <div v-if="active" class="sp-active">
          <div class="sp-title-row">
            <strong>{{ active.name }}</strong>
            <span class="badge badge-sm" :class="DIR_CLS[active.direction] || 'badge-neutral'">{{ String(active.direction).toUpperCase() }}</span>
            <span class="text-xs text-muted">{{ active.timeframe }} zone · confirm on {{ active.confirmation_tf }} close · score {{ active.score }}/100 · regime {{ active.regime }}</span>
          </div>
          <div class="sp-grid">
            <div class="metric-card">
              <span class="metric-label">Zone</span>
              <span class="metric-val font-mono">{{ zoneText(active.zone) }}</span>
            </div>
            <div class="metric-card">
              <span class="metric-label">Invalidation</span>
              <span class="metric-val font-mono text-red">{{ price(active.invalidation_price) }}</span>
            </div>
            <div class="metric-card">
              <span class="metric-label">Entry</span>
              <span class="metric-val" :class="entryReady ? 'text-green' : 'text-amber'">
                {{ entryReady ? `${tradePlan.action} (Trade Plan)` : 'Not valid yet' }}
              </span>
            </div>
          </div>

          <div v-if="life.htf || life.confirmation_evidence" class="sp-reasons text-xs">
            <span class="rule-label">HTF / LTF</span>
            <ul>
              <li v-if="life.htf">HTF gate: <strong>{{ human(life.htf.state) }}</strong> — {{ (life.htf.reasons || [])[0] }}</li>
              <li v-if="life.confirmation_evidence">
                LTF confirmation ({{ life.confirmation_evidence.required }}):
                <strong>{{ life.confirmation_evidence.satisfied ? 'satisfied' : 'missing' }}</strong>
                <template v-if="life.confirmation_evidence.event_id"> · {{ life.confirmation_evidence.event_id }}</template>
                <template v-for="m in life.confirmation_evidence.missing || []" :key="m"> · {{ m }}</template>
              </li>
            </ul>
          </div>

          <div v-if="life.reasons?.length" class="sp-reasons text-xs">
            <span class="rule-label">Lifecycle</span>
            <ul><li v-for="r in life.reasons" :key="r">{{ r }}</li></ul>
          </div>

          <div class="sp-evidence">
            <div>
              <span class="rule-label">Evidence for</span>
              <div class="sp-chips">
                <span v-for="e in evidenceFor" :key="e" class="chip chip-for" :title="e">{{ evidenceLabel(e) }}</span>
              </div>
            </div>
            <div>
              <span class="rule-label">Evidence against</span>
              <div class="sp-chips">
                <span v-for="e in evidenceAgainst" :key="e" class="chip chip-against" :title="e">{{ evidenceLabel(e) }}</span>
                <span v-if="!evidenceAgainst.length" class="text-xs text-muted">none detected</span>
              </div>
            </div>
          </div>

          <details class="sp-rules">
            <summary class="text-xs">Strategy rules</summary>
            <ul class="text-xs">
              <li v-for="(text, key) in active.rules" :key="key"><strong>{{ key }}:</strong> {{ text }}</li>
            </ul>
          </details>
        </div>
        <div v-else class="text-xs text-amber">
          No eligible strategy. {{ (life.reasons || []).join('; ') }}
        </div>

        <div v-if="mtf" class="sp-mtf text-xs">
          <span class="rule-label">MTF</span>
          <span>{{ human(mtf.alignment) }} · HTF {{ mtf.htf_bias }}</span>
          <span v-for="c in mtf.conflicts" :key="c" class="text-amber"> · {{ c }}</span>
          <span class="text-muted">
            · regimes:
            <template v-for="tf in ['H4', 'H1', 'M30', 'M15', 'M5']" :key="tf">
              <span v-if="regimes[tf]"> {{ tf }} {{ regimes[tf].regime }}</span>
            </template>
          </span>
        </div>

        <div v-if="others.length" class="sp-candidates">
          <span class="rule-label">All ranked candidates (incl. blocked)</span>
          <table class="text-xs">
            <tr v-for="c in others" :key="c.key">
              <td>{{ c.name }}</td>
              <td><span :class="c.direction === 'bullish' ? 'text-green' : 'text-red'">{{ c.direction }}</span></td>
              <td>{{ c.timeframe }}</td>
              <td class="font-mono">{{ c.score }}</td>
              <td :class="c.eligible ? 'text-green' : 'text-muted'">{{ c.eligible ? 'eligible' : (c.blockers?.[0] || 'blocked') }}</td>
            </tr>
          </table>
        </div>

        <div class="sp-alerts">
          <span class="rule-label">Alerts</span>
          <div v-if="!alerts.length" class="text-xs text-muted">No lifecycle alerts yet.</div>
          <ul v-else>
            <li v-for="a in alerts" :key="a.id" class="text-xs">
              <span class="badge badge-sm" :class="LIFECYCLE_CLS[a.state] || 'badge-neutral'">{{ human(a.state) }}</span>
              <span class="text-muted"> {{ time(a.time_utc) }} UTC</span>
              {{ a.strategy }} {{ a.direction }} {{ a.timeframe }}
              <span v-if="a.reasons?.length" class="text-muted"> — {{ a.reasons[0] }}</span>
            </li>
          </ul>
        </div>

        <details v-if="unsupported.length" class="sp-rules">
          <summary class="text-xs">Unsupported strategies ({{ unsupported.length }})</summary>
          <ul class="text-xs">
            <li v-for="u in unsupported" :key="u.id"><strong>{{ human(u.id) }}:</strong> {{ u.reason }}</li>
          </ul>
        </details>
      </template>
    </div>
  </div>
</template>

<style scoped>
.sp-head-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.sp-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.sp-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-top: 10px;
}

.sp-reasons,
.sp-evidence,
.sp-mtf,
.sp-candidates,
.sp-alerts,
.sp-rules,
.sp-gap {
  margin-top: 10px;
}

.sp-decision {
  padding-bottom: 10px;
  margin-bottom: 10px;
  border-bottom: 1px solid var(--border-main);
}

.sp-reasons ul,
.sp-alerts ul,
.sp-rules ul {
  margin: 4px 0 0;
  padding-left: 16px;
  color: var(--text-secondary);
}

.sp-evidence {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.sp-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}

.chip {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid var(--border-main);
}

.chip-for {
  color: var(--color-bullish);
}

.chip-against {
  color: var(--color-bearish);
}

.sp-candidates table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 4px;
}

.sp-candidates td {
  padding: 2px 6px 2px 0;
  border-bottom: 1px solid var(--border-main);
}

.sp-rules summary {
  cursor: pointer;
  color: var(--text-muted);
}

.badge-info {
  background-color: var(--accent-light);
  color: var(--accent-primary);
  border: 1px solid var(--accent-primary);
}
</style>
