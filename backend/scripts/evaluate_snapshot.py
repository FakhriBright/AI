"""Replay a frozen snapshot and evaluate the outcome of every signal.

    python scripts/evaluate_snapshot.py SNAPSHOT.json.gz --hours 44 [--end ISO_UTC]
        [--fill-mode next_bar_open|limit_at_plan_entry] [--limit-expiry-minutes 60]
        [--max-hold-minutes N] [--out RESULT.json | -]

1. Loads the snapshot (frozen_dataset.read_snapshot verifies its dataset_id);
   the MT5 bridge is never contacted.
2. Runs the unmodified historical replay (replay_strategy.replay) on it: at
   each M5 close t the pipeline only sees candles closed at t.
3. Every replay step whose Trade Plan action is BUY/SELL is one signal; the
   evaluator walks the snapshot's M1 bars from t onwards (outcome_evaluator).
4. Writes the result (config, assumptions, dataset_id, replay summary, trades,
   metrics, result_id) - exclusively: an existing file is never overwritten.

Same snapshot + same options -> byte-identical result (the replay and the
evaluator are deterministic; no wall-clock value is stored in the result).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend root

from scripts.frozen_dataset import closed_rows, read_snapshot, to_provider_data  # noqa: E402
from scripts.outcome_evaluator import Bar, EvaluatorConfig, Signal, evaluate, parse_time, result_hash  # noqa: E402

# analysis/builder.py: a timeframe needs >= 200 closed candles to be analysed.
MIN_ANALYSIS_CANDLES = 200


def signal_eligibility(e: dict) -> str | None:
    """None when a replay row is an executable signal under the Trade Plan
    contract; otherwise why not. The plan's action is the single source of
    truth (trade_plan.py sets BUY/SELL only for an executable status with net
    RR >= minimum; apply_strategy_gate downgrades it unless the lifecycle is
    ENTRY_VALID). The status and lifecycle are re-checked here so a contract
    break is reported, never evaluated as a trade. `confirmed_needs_risk` is
    executable: levels complete, only position sizing missing (replay has no
    account data, so every executable replay plan carries it)."""
    from app.services.analysis.trade_plan import EXECUTABLE_STATUSES

    if e.get("action") not in ("BUY", "SELL"):
        return "action is not BUY/SELL"
    if e.get("status") not in EXECUTABLE_STATUSES:
        return f"action {e.get('action')} with non-executable status {e.get('status')}"
    if e.get("state") != "ENTRY_VALID":
        return f"action {e.get('action')} while the strategy lifecycle is {e.get('state')}"
    if None in (e.get("entry"), e.get("stop"), e.get("target")):
        return "entry / stop / target incomplete"
    return None


def signals_from_replay(symbol: str, replay_out: dict) -> tuple[list[Signal], list[dict]]:
    """(executable signals, replay rows with action BUY/SELL that break the contract)."""
    out, rejected = [], []
    for e in replay_out.get("entries") or []:
        if e.get("action") not in ("BUY", "SELL"):
            continue
        why = signal_eligibility(e)
        if why is not None:
            rejected.append({"t": e.get("t"), "strategy": e.get("strategy"), "action": e.get("action"),
                             "status": e.get("status"), "state": e.get("state"), "reason": why})
            continue
        out.append(Signal(
            id=f"{symbol}:{e['t']}:{e['strategy']}:{e['dir']}:{e['tf']}",
            symbol=symbol, time=parse_time(e["t"]), direction=e["dir"],
            entry=e["entry"], stop=e["stop"], target=e["target"],
            strategy=e["strategy"], timeframe=e["tf"],
            extra={"action": e["action"], "plan_status": e["status"], "lifecycle_state": e["state"],
                   "plan_rr": e["rr"], "plan_rr_net": e["rr_net"]},
        ))
    return out, rejected


def data_coverage(data: dict, window_utc: list[str], evaluated: int) -> dict:
    """Why replay steps were (not) evaluated, from the snapshot alone.

    steps ........................ M5 closes in the window (one replay step each)
    before_m1_coverage ........... no closed M1 bar yet: the snapshot's M1 history
                                   starts later (fetch depth), not a market gap
    m1_warmup .................... 1..199 closed M1 bars: fewer than the analysis needs
    sufficient_m1_not_evaluated .. >= 200 closed M1 bars but the step still failed
                                   (any other data error - genuine, must be explained)
    m1_gap_bars_inside_coverage .. M5 bars after the first M1 bar with no M1 bar in
                                   their 5 minutes (genuine missing M1 data)
    Nothing is filled in; unevaluated steps are not market observations."""
    from bisect import bisect_left, bisect_right
    from datetime import timedelta

    from app.services.analysis.candles import candle_close_time

    start, end = (parse_time(x) for x in window_utc)
    m5_steps = [candle_close_time(c.time_utc, "M5") for c in data["M5"]
                if start < candle_close_time(c.time_utc, "M5") <= end]
    m1_open = sorted(c.time_utc for c in data.get("M1") or [])
    m1_close = [candle_close_time(t, "M1") for t in m1_open]
    before = warm = enough = 0
    for t in m5_steps:
        n = bisect_right(m1_close, t)
        if n == 0:
            before += 1
        elif n < MIN_ANALYSIS_CANDLES:
            warm += 1
        else:
            enough += 1
    gaps = 0
    if m1_open:
        five = timedelta(minutes=5)
        for c in data["M5"]:
            if c.time_utc >= m1_open[0] and start < candle_close_time(c.time_utc, "M5") <= end:
                i = bisect_left(m1_open, c.time_utc)
                if i >= len(m1_open) or m1_open[i] >= c.time_utc + five:
                    gaps += 1
    return {
        "steps": len(m5_steps), "evaluated": evaluated, "not_evaluated": len(m5_steps) - evaluated,
        "before_m1_coverage": before, "m1_warmup": warm,
        "sufficient_m1_not_evaluated": enough - evaluated,
        "m1_gap_bars_inside_coverage": gaps,
        "m1_first_bar": m1_open[0].isoformat() if m1_open else None,
        "evaluated_market_hours": round(evaluated * 5 / 60, 2),
    }


def bars_from_snapshot(snapshot: dict) -> list[Bar]:
    """M1 bars CLOSED at the snapshot's as_of (a forming bar has partial OHLC)."""
    return [Bar(time=parse_time(r[0]), open=r[1], high=r[2], low=r[3], close=r[4], spread_points=r[6])
            for r in closed_rows(snapshot, "M1")]


async def run(snapshot_path: str, hours: float, end: str | None, cfg: EvaluatorConfig) -> dict:
    from scripts.replay_strategy import replay

    snap = read_snapshot(snapshot_path)
    data, info = to_provider_data(snap)
    rep = await replay(snap["symbol"], data, info, hours, parse_time(end) if end else None)
    signals, ineligible = signals_from_replay(snap["symbol"], rep)
    si = snap["symbol_info"]
    result = evaluate(signals, bars_from_snapshot(snap), point=si["point"], digits=si["digits"], cfg=cfg,
                      dataset_id=snap["dataset_id"])
    result["replay"] = {
        "symbol": snap["symbol"], "hours": hours, "end": end, "window_utc": rep["window_utc"],
        "steps": rep["steps"], "evaluated": rep["evaluated"], "errors": rep["errors"],
        "data_coverage": data_coverage(data, rep["window_utc"], rep["evaluated"]),
        "violations": len(rep["violations"]), "violation_messages": rep["violations"][:20],
        "rejected_transitions": rep["rejected_transitions"],
        "plan_statuses": rep["plan_statuses"], "lifecycle_state_steps": rep["lifecycle_state_steps"],
        "signals": len(signals), "ineligible_actions": ineligible,
    }
    # The replay depends on the runtime: without the IANA time-zone database
    # the kill zone is "unsupported" (no +5 score), so candidates can rank
    # differently. Recorded (and hashed) so results are compared like for like.
    result["environment"] = runtime_environment()
    result["result_id"] = result_hash(result)  # covers the replay summary too
    return result


def runtime_environment() -> dict:
    import platform

    from app.services.technical.sessions import _new_york

    return {"python": platform.python_version(), "platform": sys.platform,
            "iana_tz_new_york": _new_york() is not None}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("snapshot")
    ap.add_argument("--hours", type=float, required=True)
    ap.add_argument("--end")
    ap.add_argument("--fill-mode", default="next_bar_open", choices=["next_bar_open", "limit_at_plan_entry"])
    ap.add_argument("--limit-expiry-minutes", type=int, default=60)
    ap.add_argument("--max-hold-minutes", type=int)
    ap.add_argument("--out", default="-")
    a = ap.parse_args()
    cfg = EvaluatorConfig(fill_mode=a.fill_mode, limit_expiry_minutes=a.limit_expiry_minutes,
                          max_hold_minutes=a.max_hold_minutes)
    result = asyncio.run(run(a.snapshot, a.hours, a.end, cfg))
    raw = json.dumps(result, sort_keys=True, indent=1, default=str)
    if a.out == "-":
        print(raw)
    else:
        with open(a.out, "x", encoding="utf-8") as fh:  # never overwrite
            fh.write(raw)
        print(f"wrote {a.out} {result['result_id']}", file=sys.stderr)


if __name__ == "__main__":
    main()
