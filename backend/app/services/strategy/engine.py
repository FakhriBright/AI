"""Adaptive Strategy Engine (Stage 3/4): selection, switching, lifecycle.

Flow per analysis (analysis/pipeline.py):
  1. select(...)     candidates (candidates.py) -> the active strategy, with
                     hysteresis against the in-memory lifecycle store
  2. scenario_for()  the active candidate as an analysis Scenario (zone edge =
                     trigger, structural invalidation = invalidation reference,
                     confirmation_mode "rejection"). The pipeline sends it
                     through the SAME confirmation -> stop -> build_trade_plan
                     path as every other scenario: the Trade Plan stays the
                     only place where entry / stop / target / RR / action are
                     computed (minimum-RR gate included).
  3. finalize(...)   lifecycle state from closed candles + that Trade Plan,
                     transitions / alerts recorded, and the downgrade-only
                     gate applied (a BUY/SELL plan whose strategy is not
                     ENTRY_VALID becomes WAIT).

Switching (hysteresis): the active setup is kept while it stays eligible and
inside its expiry. A challenger replaces it only when ALL of these hold:
  - its score exceeds the active score by >= SWITCH_MARGIN points, and
  - its primary evidence formed after the active setup was selected
    (material new evidence), and
  - the active setup is not ENTRY_VALID.
A replaced setup is retired as EXPIRED ("superseded") and never re-selected,
so small score changes cannot flip the strategy back and forth.

Shadow mode: nothing in this package can send an order.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.analysis.candles import TIMEFRAME_MINUTES
from app.services.analysis.levels import price_tolerance, zones_overlap
from app.services.analysis.scenario import Scenario
from app.services.strategy import lifecycle as lc
from app.services.strategy.candidates import CONFIRMATION_TF, build_candidates, rank_key
from app.services.strategy.catalog import BY_ID, UNSUPPORTED_IDS, catalog_summary
from app.services.strategy.ltf_confirmation import evaluate as ltf_evaluate
from app.services.strategy.ltf_confirmation import zone_formed_time as ltf_zone_formed_time

SWITCH_MARGIN = 15


def _ltf_enabled() -> bool:
    try:
        from app.core.config import settings

        return bool(settings.ltf_structure_confirmation_enabled)
    except Exception:  # noqa: BLE001
        return True
MAX_CANDIDATES_OUT = 8
MODE = "shadow"


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _iso(value: Any) -> str | None:
    dt = _utc(value)
    return dt.isoformat() if dt else None


def _bar_time(candles_by_tf: dict[str, list[Any]], tf: str) -> str | None:
    candles = candles_by_tf.get(tf) or []
    if not candles:
        return None
    last = candles[-1]
    return _iso(last.get("time_utc") if isinstance(last, dict) else getattr(last, "time_utc", None))


def _formed_after(candidate: dict[str, Any], moment: Any) -> bool:
    """True when the candidate's primary evidence bar CLOSED after `moment`
    (i.e. the evidence is new relative to it)."""
    start, ref = _utc(candidate.get("anchor_time")), _utc(moment)
    tf = (candidate.get("primary") or {}).get("timeframe") or candidate.get("timeframe")
    minutes = TIMEFRAME_MINUTES.get(tf or "")
    if start is None or ref is None or minutes is None:
        return False
    return start + timedelta(minutes=minutes) > ref


class Selection:
    """Result of select(); consumed by scenario_for() and finalize()."""

    def __init__(self, symbol: str, candidates: list[dict[str, Any]], chosen: dict[str, Any] | None,
                 terminal: list[tuple[dict[str, Any], str, list[str]]], switch: dict[str, Any] | None,
                 now: str | None):
        self.symbol = symbol
        self.candidates = candidates
        self.chosen = chosen
        self.terminal = terminal
        self.switch = switch
        self.now = now
        self.scenario: Scenario | None = None
        self.rekey: tuple[str, str] | None = None
        self.smc_reads: dict[str, Any] = {}
        self.tf_status: dict[str, Any] = {}


def select(
    symbol: str,
    smc_reads: dict[str, dict[str, Any]],
    evidence: dict[str, Any],
    regimes: dict[str, dict[str, Any]],
    mtf: dict[str, Any],
    levels: Any,
    current_price: float | None,
    candles_by_tf: dict[str, list[Any]],
    now: Any,
    store: lc.LifecycleStore = lc.DEFAULT_STORE,
    market_bias: Any = None,
) -> Selection:
    candidates = build_candidates(smc_reads, evidence, regimes, mtf, levels, current_price, market_bias=market_bias)
    by_key = {c["key"]: c for c in candidates}
    with store.lock:
        st = store.state(symbol)
        memory = dict(st.active) if st.active else None
        retired = set(st.retired)

    terminal: list[tuple[dict[str, Any], str, list[str]]] = []
    chosen = None
    switch = None
    rekey = None
    if memory:
        cur = by_key.get(memory["key"])
        bar = _bar_time(candles_by_tf, CONFIRMATION_TF.get(memory["timeframe"], "M5"))
        spec = BY_ID.get(memory["strategy_id"])
        age = lc.bars_since(memory.get("since_bar"), bar, memory["timeframe"]) if bar else None
        stub = {**memory, "zone": {}, "invalidation_price": None, "key": memory["key"]}
        if cur is None:
            cur = _successor(memory, candidates, retired)
            rekey = (memory["key"], cur["key"]) if cur else None
        if cur is None:
            terminal.append((stub, "EXPIRED", ["setup no longer reported by the detectors (out of range or superseded)"]))
        elif not cur["eligible"]:
            terminal.append((cur, "INVALIDATED" if cur["invalidated"] else "EXPIRED", cur["blockers"]))
        elif memory.get("state") == "ENTRY_VALID" and memory.get("entry_bar") not in (None, bar):
            terminal.append((cur, "EXPIRED", [f"entry signalled on the {memory['entry_bar']} bar; setup consumed "
                                              "(shadow mode, no order sent)"]))
        elif (memory.get("state") != "ENTRY_VALID" and age is not None
              and age > cur.get("expiry_bars", spec.expiry_bars if spec else 0)):
            terminal.append((cur, "EXPIRED", [f"no entry within {cur.get('expiry_bars')} {memory['timeframe']} bars"]))
        else:
            chosen = cur
            top = next((c for c in candidates if c["eligible"] and c["key"] not in retired), None)
            if (memory.get("state") != "ENTRY_VALID" and top is not None and top["key"] != cur["key"]
                    and top["score"] >= cur["score"] + SWITCH_MARGIN
                    and _formed_after(top, memory.get("since_time"))):
                terminal.append((cur, "EXPIRED", [f"superseded by {top['name']} {top['direction']} {top['timeframe']} "
                                                  f"(score {top['score']} vs {cur['score']}, new evidence "
                                                  f"{top['primary']['id']})"]))
                switch = {"from": cur["key"], "to": top["key"], "reason": "material new evidence",
                          "score_from": cur["score"], "score_to": top["score"]}
                chosen = top

    if chosen is None:
        dropped = {t[0]["key"] for t in terminal}
        chosen = next((c for c in candidates if c["eligible"] and c["key"] not in retired | dropped), None)
        if memory and terminal:
            switch = {"from": memory["key"], "to": chosen["key"] if chosen else None,
                      "reason": f"previous setup {terminal[0][1].lower()}: {(terminal[0][2] or [''])[0]}"}

    selection = Selection(symbol, candidates, chosen, terminal, switch, _iso(now))
    selection.rekey = rekey
    selection.smc_reads = smc_reads or {}
    selection.tf_status = (evidence or {}).get("timeframes") or {}
    return selection


def _successor(memory: dict[str, Any], candidates: list[dict[str, Any]], retired: set[str]) -> dict[str, Any] | None:
    """Same setup under a new detector id: same strategy, direction and zone
    timeframe, eligible, and a zone overlapping the remembered one."""
    zone = memory.get("zone") or {}
    lo, hi = zone.get("low"), zone.get("high")
    if lo is None or hi is None:
        return None
    for c in candidates:
        z = c["zone"]
        if (c["eligible"] and c["key"] not in retired and c["strategy_id"] == memory["strategy_id"]
                and c["direction"] == memory["direction"] and c["timeframe"] == memory["timeframe"]
                and z.get("low") is not None and z.get("high") is not None
                and zones_overlap(lo, hi, z["low"], z["high"], price_tolerance(lo))):
            return c
    return None


def empty_selection(symbol: str, now: Any) -> Selection:
    """No strategy (e.g. the engine failed): the plan can only be WAIT."""
    return Selection(symbol, [], None, [], None, _iso(now))


def scenario_for(selection: Selection, current_price: float | None) -> Scenario | None:
    """The active candidate as a Scenario for the existing plan path."""
    c = selection.chosen
    if c is None:
        return None
    zone, d, inv = c["zone"], c["direction"], c["invalidation_price"]
    bullish = d == "bullish"
    trigger = zone["high"] if bullish else zone["low"]
    atr = c.get("atr")

    def dist(x):
        return abs(current_price - x) if current_price is not None and x is not None else None

    def ratio(x):
        return dist(x) / atr if dist(x) is not None and atr else None

    scenario = Scenario(
        name=f"strategy_{c['strategy_id']}_{d}",
        direction=d,
        status="conditional",
        trigger=f"rejection_close_{'above' if bullish else 'below'}_{trigger}_{c['confirmation_tf']}",
        invalidation=f"close_{'below' if bullish else 'above'}_{inv}",
        breakout_status="awaiting",
        conviction="high" if c["score"] >= 70 else "medium" if c["score"] >= 50 else "low",
        confluence_score=c["score"],
        trigger_reference=trigger,
        invalidation_reference=inv,
        trigger_distance=dist(trigger),
        invalidation_distance=dist(inv),
        atr_reference=atr,
        trigger_distance_atr=ratio(trigger),
        invalidation_distance_atr=ratio(inv),
        near_trigger=bool(ratio(trigger) is not None and ratio(trigger) <= 0.25),
        trigger_confirmed=False,
        rationale=[f"strategy {c['strategy_id']} ({c['timeframe']})", f"zone: {zone.get('source')}"]
        + [f"evidence {e}" for e in c["evidence_for"][:3]],
        confirmation_mode="rejection",
        strategy=c["strategy_id"],
    )
    selection.scenario = scenario
    return scenario


def _px(value: Any, digits: int | None) -> Any:
    """Display rounding to broker digits only (same as the Trade Plan)."""
    return round(value, digits) if isinstance(value, float) and isinstance(digits, int) else value


def _compact(c: dict[str, Any], digits: int | None = None) -> dict[str, Any]:
    zone = c["zone"]
    return {
        "key": c["key"], "strategy_id": c["strategy_id"], "name": c["name"], "direction": c["direction"],
        "timeframe": c["timeframe"], "eligible": c["eligible"], "score": c["score"],
        "zone": {**zone, "low": _px(zone.get("low"), digits), "high": _px(zone.get("high"), digits)},
        "invalidation_price": _px(c["invalidation_price"], digits), "distance_atr": c["distance_atr"],
        "regime": c["regime"],
        "primary": {k: c["primary"].get(k) for k in ("id", "type", "status", "freshness_bars", "time")},
        "zone_formed_time": c.get("zone_formed_time"),
        "blockers": c["blockers"][:3],
    }


MAX_ALTERNATIVES = 3


def _why_secondary(alt: dict[str, Any], chosen: dict[str, Any]) -> tuple[str, str]:
    """(why the alternative is not primary, what could make it primary), from
    the engine's own ranking (rank_key) and switching rule only."""
    margin = f"its score exceeds the active setup's by >= {SWITCH_MARGIN} with evidence newer than the active selection"
    if rank_key(alt) < rank_key(chosen):
        return (f"ranks higher now (score {alt['score']} vs {chosen['score']}) but the active setup is kept: "
                f"switching needs a >= {SWITCH_MARGIN}-point lead and newer evidence (no flip-flopping)",
                f"the active setup is invalidated or expires, or {margin}")
    alt_ct = (alt.get("htf") or {}).get("state") == "QUALIFIED_COUNTERTREND"
    if alt_ct and (chosen.get("htf") or {}).get("state") != "QUALIFIED_COUNTERTREND":
        why = "counter-trend to the HTF bias; HTF-aligned setups rank first"
    elif alt["score"] < chosen["score"]:
        why = f"lower score ({alt['score']} vs {chosen['score']})"
    else:
        why = "same score; older evidence or farther from price (tie-break)"
    return why, f"the active setup is invalidated or expires, or {margin}"


def _selection_view(selection: Selection, lifecycle: dict[str, Any]) -> dict[str, Any]:
    """Primary / alternatives / no-active view of THIS selection (engine data
    only; no new score). The selected strategy and entry validity are separate:
    `entry_valid` is the lifecycle's, never implied by status PRIMARY."""
    c = selection.chosen
    eligible = [x for x in sorted(selection.candidates, key=rank_key) if x["eligible"]]
    blocked = [x for x in sorted(selection.candidates, key=rank_key) if not x["eligible"]]
    htf_bias = next(((x.get("htf") or {}).get("htf_bias") for x in selection.candidates if x.get("htf")), None)
    out: dict[str, Any] = {
        "entry_valid": bool(lifecycle.get("entry_valid")),
        "lifecycle_state": lifecycle.get("state"),
        "counts": {"evaluated": len(selection.candidates), "eligible": len(eligible)},
        "not_eligible": [{"key": x["key"], "name": x["name"], "direction": x["direction"],
                          "timeframe": x["timeframe"], "score": x["score"], "role": "NOT_ELIGIBLE",
                          "blocker": (x["blockers"] or ["blocked"])[0]} for x in blocked[:MAX_ALTERNATIVES]],
    }
    if c is None:
        conflicted = htf_bias == "conflicted"
        out.update(
            status="MIXED" if conflicted else "NO_ACTIVE_STRATEGY",
            primary_key=None, alternatives=[], why_selected=[], learning=None,
            reason=("no eligible strategy; HTF external structure is conflicted (D1 vs H4)" if conflicted
                    else "no strategy has its required evidence, location and HTF context right now"),
        )
        return out
    spec = BY_ID[c["strategy_id"]]
    rest = [x for x in eligible if x["key"] != c["key"]]
    why = []
    rank = next((i for i, x in enumerate(eligible) if x["key"] == c["key"]), None)
    if rank == 0:
        why.append(f"ranked first of {len(eligible)} eligible setup(s) (score {c['score']}"
                   + (f"; next {rest[0]['name']} {rest[0]['score']})" if rest else ")"))
    else:
        why.append(f"active setup kept (selected earlier; switching needs a >= {SWITCH_MARGIN}-point lead "
                   "and newer evidence)")
    htf = c.get("htf") or {}
    if htf.get("state"):
        why.append(f"HTF gate {htf['state']}: {(htf.get('reasons') or [''])[0]}")
    why.append(f"{c['timeframe']} regime {c['regime']}"
               + (" (preferred by this strategy)" if c["regime"] in spec.preferred_regimes else ""))
    for k, v in (c.get("score_breakdown") or {}).items():
        if k != "base" and v:
            why.append(f"score {k.replace('_', ' ')} {v:+d}")
    alts = []
    for x in rest[:MAX_ALTERNATIVES]:
        w, could = _why_secondary(x, c)
        alts.append({"key": x["key"], "name": x["name"], "strategy_id": x["strategy_id"], "direction": x["direction"],
                     "timeframe": x["timeframe"], "score": x["score"], "role": "ALTERNATIVE",
                     "opposite_direction": x["direction"] != c["direction"],
                     "why_secondary": w, "could_become_primary": could})
    out.update(
        status="PRIMARY", primary_key=c["key"], alternatives=alts, why_selected=why,
        reason=f"{c['name']} {c['direction']} on {c['timeframe']} has its required evidence, location and HTF context",
        contested=any(a["opposite_direction"] for a in alts),
        learning={"what": spec.activation, "confirmation": spec.confirmation,
                  "entry": spec.entry_criteria, "invalidation": spec.invalidation, "expiry": spec.expiry},
    )
    return out


def candle_evidence(candidate: dict[str, Any], candles: list[Any]) -> dict[str, Any] | None:
    """Candle patterns (technical/candlestick_patterns.py, existing detector) on
    the latest CLOSED confirmation candle when it interacted with the zone
    after the zone formed. Observation only: never a gate, never an entry."""
    from app.services.strategy.lifecycle import _candle, _opened_before, _touches
    from app.services.technical.candlestick_patterns import detect_patterns

    if not candles:
        return None
    last = _candle(candles[-1])
    zone = candidate.get("zone") or {}
    lo, hi = zone.get("low"), zone.get("high")
    formed = ltf_zone_formed_time(candidate)
    if last is None or lo is None or hi is None or not _touches(last, lo, hi):
        return None
    if formed is not None and _opened_before(candles[-1], formed):
        return None
    try:
        found = detect_patterns(list(candles[-3:]), at_zone=True)
    except Exception:  # noqa: BLE001 - candles without OHLC attributes
        return None
    d = candidate["direction"]
    raw = candles[-1]
    t = raw.get("time_utc") if isinstance(raw, dict) else getattr(raw, "time_utc", None)
    return {
        "timeframe": candidate.get("confirmation_tf"), "candle_time": _iso(t),
        "aligned": [p.name for p in found if p.direction == d],
        "opposed": [p.name for p in found if p.direction not in (d, "neutral")],
        "neutral": [p.name for p in found if p.direction == "neutral"],
        "note": "pattern = observation only; entry needs the strategy confirmation + Trade Plan",
    }


def finalize(
    selection: Selection,
    plan: Any,
    candles_by_tf: dict[str, list[Any]],
    store: lc.LifecycleStore = lc.DEFAULT_STORE,
) -> dict[str, Any]:
    """Lifecycle + alerts for this analysis, then the downgrade-only gate on
    the Trade Plan object (mutated in place). Returns the strategy payload."""
    from app.services.analysis.trade_plan import apply_strategy_gate

    symbol, now = selection.symbol, selection.now
    plan_dict = {k: getattr(plan, k, None) for k in (
        "scenario_name", "direction", "status", "action", "entry_price", "stop_price",
        "target_price", "rr_ratio", "rr_net", "warnings")}
    previous = []
    if selection.rekey:
        lc.rekey(store, symbol, *selection.rekey)
    for cand, state, reasons in selection.terminal:
        bar = _bar_time(candles_by_tf, CONFIRMATION_TF.get(cand.get("timeframe"), "M5"))
        lc.record(store, symbol, cand, state, reasons, bar, now, plan_dict)
        previous.append({"key": cand["key"], "strategy_id": cand.get("strategy_id"), "state": state,
                         "reasons": reasons[:2]})
    if selection.switch:
        with store.lock:
            store.state(symbol).switches.append({**selection.switch, "time_utc": now})

    c = selection.chosen
    lifecycle: dict[str, Any] = {"state": None, "reasons": ["no eligible strategy"], "entry_valid": False}
    if c is not None:
        candles = candles_by_tf.get(c["confirmation_tf"]) or []
        carried = (selection.scenario is not None and plan_dict["scenario_name"] == selection.scenario.name)
        structure = None
        if _ltf_enabled():
            structure = ltf_evaluate(c, selection.smc_reads, selection.tf_status, candles_by_tf)
        state, reasons = lc.compute_state(c, candles, plan_dict, carried, structure)
        bar = _bar_time(candles_by_tf, c["confirmation_tf"])
        lc.record(store, symbol, c, state, reasons, bar, now, plan_dict)
        with store.lock:
            mem = store.state(symbol).active
            mem = dict(mem) if mem and mem.get("key") == c["key"] else None
        lifecycle = {
            "state": state,
            "reasons": reasons[:4],
            "entry_valid": state == "ENTRY_VALID",
            "plan_carried": carried,
            "bar_time": bar,
            "since_bar": (mem or {}).get("since_bar"),
            "state_since_bar": (mem or {}).get("state_since_bar"),
            "bars_in_setup": lc.bars_since((mem or {}).get("since_bar"), bar, c["timeframe"]) if bar else None,
            "expiry_bars": c["expiry_bars"],
            "confirmation_evidence": structure,
            "candle_evidence": candle_evidence(c, candles),
            "htf": c.get("htf"),
        }
        if state in lc.TERMINAL:
            previous.append({"key": c["key"], "strategy_id": c["strategy_id"], "state": state,
                             "reasons": reasons[:2]})

    reason = "; ".join(lifecycle["reasons"][:2]) if lifecycle["reasons"] else None
    apply_strategy_gate(
        plan,
        entry_valid=lifecycle["entry_valid"],
        strategy_id=c["strategy_id"] if c else None,
        lifecycle_state=lifecycle["state"],
        reason=reason or "no eligible strategy",
    )

    snap = store.snapshot(symbol)
    digits = getattr(plan, "price_digits", None)
    active = None
    if c is not None:
        spec = BY_ID[c["strategy_id"]]
        active = {
            **_compact(c, digits),
            "confirmation_tf": c["confirmation_tf"],
            "score_breakdown": c["score_breakdown"],
            "evidence_for": c["evidence_for"][:8],
            "evidence_against": c["evidence_against"][:6],
            "anchor_time": c.get("anchor_time"),
            "plan_scenario": selection.scenario.name if selection.scenario else None,
            "rules": {"activation": spec.activation, "confirmation": spec.confirmation,
                      "entry": spec.entry_criteria, "invalidation": spec.invalidation, "expiry": spec.expiry},
        }
    return {
        "mode": MODE,
        "active": active,
        "lifecycle": lifecycle,
        # Primary / alternatives / NO_ACTIVE_STRATEGY / MIXED (additive key).
        "selection": _selection_view(selection, lifecycle),
        "candidates": [_compact(x, digits) for x in sorted(selection.candidates, key=rank_key)[:MAX_CANDIDATES_OUT]],
        "candidate_counts": {
            "total": len(selection.candidates),
            "eligible": sum(1 for x in selection.candidates if x["eligible"]),
        },
        "switch": selection.switch,
        "previous": previous,
        "alerts": snap["alerts"][:10],
        "transitions": snap["transitions"][:10],
        "rejected_transitions": snap["rejected_transitions"],
        "catalog": catalog_summary(),
        "unsupported": [{"id": i, "reason": BY_ID[i].unsupported_reason} for i in UNSUPPORTED_IDS],
        "rules": {"switch_margin": SWITCH_MARGIN, "approach_atr": lc.APPROACH_ATR,
                  "states": list(lc.STATES)},
        "note": "Shadow mode: analysis only, no order is ever sent. Entry/SL/TP/RR/action come only "
                "from trade_plan; the strategy layer can only keep or downgrade the action to WAIT.",
    }
