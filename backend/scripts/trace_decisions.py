"""Trace every strategy candidate of a frozen-snapshot replay through the
decision pipeline (diagnostics only; no decision logic is changed).

    python scripts/trace_decisions.py SNAPSHOT.json.gz --hours 44 [--end ISO]

It runs the same replay steps as replay_strategy.replay (pipeline as of each
M5 close, candles closed at t only) and records, read-only:
  * every candidate built at each step (strategy.engine.select is wrapped to
    keep a reference to its Selection; nothing in it is modified)
  * for the ACTIVE candidate: lifecycle state, LTF confirmation evidence, and
    the Trade Plan's entry / structural stop / final stop / stop integrity /
    target + source / gross and net RR / status / action.
Candidates are deduplicated by their stable key, so a setup evaluated on
many steps counts once in the funnel (its furthest stage is kept).

Funnel stages (in pipeline order):
  discovered -> detector_eligible (all blockers except HTF) -> htf_pass ->
  selected_active -> zone_interaction (IN_ZONE / WAITING_CONFIRMATION /
  ENTRY_VALID) -> reaction_confirmed (Trade Plan confirmation) ->
  ltf_structure -> stop_integrity -> target -> rr_min -> executable
For every candidate that reached the reaction, each later check is recorded
independently (pass / fail / not evaluated) so no reason is hidden by the order.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend root

STAGES = ("discovered", "detector_eligible", "htf_pass", "selected_active", "zone_interaction",
          "reaction_confirmed", "ltf_structure", "stop_integrity", "target", "rr_min", "executable")
PASSED_ALL = "none (passed every check)"


def json_safe_keys(value):
    """Dict keys as strings (None -> "none"): json.dumps(sort_keys=True) cannot
    order mixed None / str keys (e.g. a lifecycle state or HTF state of None)."""
    if isinstance(value, dict):
        return {("none" if k is None else str(k)): json_safe_keys(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe_keys(v) for v in value]
    return value


async def trace(snapshot_path: str, hours: float, end: str | None) -> dict:
    import app.services.analysis.pipeline as pipeline_mod
    from app.services.analysis.candles import candle_close_time
    from app.services.analysis.pipeline import _build_deterministic
    from app.services.strategy import lifecycle as lc
    from scripts.evaluate_snapshot import data_coverage
    from scripts.frozen_dataset import read_snapshot, to_provider_data
    from scripts.outcome_evaluator import parse_time
    from scripts.replay_strategy import ReplayProvider

    snap = read_snapshot(snapshot_path)
    data, info = to_provider_data(snap)
    symbol = snap["symbol"]
    rp, store = ReplayProvider(data, info), lc.LifecycleStore()
    m5 = data["M5"]
    end_t = parse_time(end) if end else candle_close_time(m5[-2].time_utc, "M5")
    start = end_t - timedelta(hours=hours)
    steps = [candle_close_time(c.time_utc, "M5") for c in m5 if start < candle_close_time(c.time_utc, "M5") <= end_t]

    engine = pipeline_mod.strategy_engine
    orig_select = engine.select
    last = {}

    def recording_select(*a, **k):
        sel = orig_select(*a, **k)
        last["sel"] = sel
        return sel

    engine.select = recording_select
    cands: dict[str, dict] = {}
    active_rows = []
    errors = Counter()
    error_span: dict[str, list[str]] = {}
    evaluated = 0
    try:
        for t in steps:
            rp.now = t + timedelta(seconds=1)
            last.clear()
            try:
                det = await _build_deterministic(symbol, rp, None, 300, now=rp.now, store=store)
            except Exception as exc:  # noqa: BLE001 - recorded (count + first/last time), never hidden
                key = f"{type(exc).__name__}: {str(exc)[:80]}"
                errors[key] += 1
                span = error_span.setdefault(key, [t.isoformat(), t.isoformat()])
                span[1] = t.isoformat()
                continue
            evaluated += 1
            sel = last.get("sel")
            chosen = sel.chosen if sel else None
            for c in (sel.candidates if sel else []):
                rec = cands.setdefault(c["key"], {
                    "key": c["key"], "strategy": c["strategy_id"], "direction": c["direction"], "timeframe": c["timeframe"],
                    "first_seen": t.isoformat(), "steps": 0, "stages": set(), "detector_blockers": Counter(),
                    "htf_states": Counter(), "htf_reasons": Counter(), "active_rows": []})
                rec["steps"] += 1
                rec["stages"].add("discovered")
                det_blockers = [b for b in c["blockers"] if not b.startswith("HTF ")]
                for b in det_blockers:
                    rec["detector_blockers"][b.split(":")[0][:70]] += 1
                if not det_blockers:
                    rec["stages"].add("detector_eligible")
                    h = c.get("htf") or {}
                    rec["htf_states"][h.get("state")] += 1
                    if h.get("reasons"):
                        rec["htf_reasons"][h["reasons"][0][:90]] += 1
                    if h.get("passes"):
                        rec["stages"].add("htf_pass")
            if chosen is None:
                continue
            rec = cands[chosen["key"]]
            rec["stages"].add("selected_active")
            life = det.ai_context["strategy"]["lifecycle"]
            plan = det.trade_plan
            ce = life.get("confirmation_evidence") or {}
            conf = det.confirmation
            row = {
                "t": t.isoformat(), "state": life.get("state"), "reasons": (life.get("reasons") or [])[:2],
                "reaction": bool(conf.confirmed), "confirmation_tf": chosen.get("confirmation_tf"),
                "ltf_required": ce.get("required"), "ltf_satisfied": ce.get("satisfied"), "ltf_event": ce.get("event_id"),
                "ltf_touch": ce.get("touch_time"), "ltf_missing": ce.get("missing"), "m1": ce.get("m1_refinement"),
                "htf_state": (chosen.get("htf") or {}).get("state"),
                "entry": plan.entry_price, "stop_structural": plan.stop_structural, "stop": plan.stop_price,
                "stop_integrity": plan.stop_integrity, "target": plan.target_price, "target_source": plan.target_source,
                "target_alternatives": plan.target_alternatives, "target_reason": plan.target_reason,
                "spread": plan.spread_cost, "atr": det.selected_scenario.atr_reference,
                "rr_gross": plan.rr_ratio, "rr_net": plan.rr_net, "status": plan.status, "action": plan.action,
            }
            active_rows.append({"key": chosen["key"], **row})
            rec["active_rows"].append(row)
            if row["state"] in ("IN_ZONE", "WAITING_CONFIRMATION", "ENTRY_VALID"):
                rec["stages"].add("zone_interaction")
            if row["reaction"]:
                rec["stages"].add("reaction_confirmed")
                checks = {
                    "ltf_structure": ce.get("satisfied") is True,
                    "stop_integrity": bool(plan.stop_integrity and plan.stop_integrity.get("ok")),
                    "target": plan.target_price is not None,
                    "rr_min": plan.status not in ("rr_below_minimum",) and plan.target_price is not None
                    and plan.stop_integrity is not None and plan.stop_integrity.get("ok")
                    and (plan.rr_net if plan.rr_net is not None else plan.rr_ratio or 0) >= (plan.minimum_rr or 2.0) - 1e-9,
                    "executable": plan.action in ("BUY", "SELL"),
                }
                row["checks"] = checks
                for k, ok in checks.items():
                    if ok:
                        rec["stages"].add(k)
    finally:
        engine.select = orig_select

    # funnel over unique candidates (furthest stage reached)
    funnel = {s: sum(1 for r in cands.values() if s in r["stages"]) for s in STAGES}
    reacted = []
    for r in cands.values():
        for row in r["active_rows"]:
            if row["reaction"]:
                first_fail = next((k for k in ("ltf_structure", "stop_integrity", "target", "rr_min", "executable")
                                   if not row["checks"][k]), PASSED_ALL)
                reacted.append({"key": r["key"], "strategy": r["strategy"], "direction": r["direction"],
                                "setup_tf": r["timeframe"], "first_fail": first_fail, **row})
    not_selected = Counter()
    for r in cands.values():
        if "selected_active" not in r["stages"]:
            if "detector_eligible" not in r["stages"]:
                not_selected["detector: " + (r["detector_blockers"].most_common(1)[0][0] if r["detector_blockers"] else "?")] += 1
            elif "htf_pass" not in r["stages"]:
                not_selected["htf: " + (r["htf_states"].most_common(1)[0][0] or "?")] += 1
            else:
                not_selected["eligible but never top-ranked / switched to"] += 1
    return {
        "symbol": symbol, "dataset_id": snap["dataset_id"], "window": [start.isoformat(), end_t.isoformat()],
        "steps": len(steps), "evaluated_steps": evaluated, "errors": dict(errors), "error_first_last": error_span,
        "data_coverage": data_coverage(data, [start.isoformat(), end_t.isoformat()], evaluated),
        "unique_candidates": len(cands),
        "funnel_unique_candidates": funnel,
        "not_selected_reasons": dict(not_selected.most_common()),
        "htf_states_eligible_candidates": dict(sum((r["htf_states"] for r in cands.values()), Counter())),
        "htf_reasons_top": dict(sum((r["htf_reasons"] for r in cands.values()), Counter()).most_common(12)),
        "active_states": dict(Counter(r["state"] for r in active_rows)),
        "active_plan_status": dict(Counter(r["status"] for r in active_rows)),
        "reaction_steps": len(reacted),
        "reaction_first_fail": dict(Counter(x["first_fail"] for x in reacted)),
        "reaction_rows": reacted,
        # Every BUY/SELL step with all its gate evidence (lifecycle, HTF, LTF,
        # stop integrity, target source, RR) for auditing a signal.
        "executable_steps": [r for r in active_rows if r["action"] in ("BUY", "SELL")],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot")
    ap.add_argument("--hours", type=float, required=True)
    ap.add_argument("--end")
    a = ap.parse_args()
    print(json.dumps(json_safe_keys(asyncio.run(trace(a.snapshot, a.hours, a.end))), default=str, sort_keys=True))


if __name__ == "__main__":
    main()
