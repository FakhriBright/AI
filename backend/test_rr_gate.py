"""Minimum-RR gate (Batch A hotfix): BUY/SELL only when RR >= configured minimum.

Fixed fixtures only (no market data, no network, no LLM). Uses the configured
value from core/config.py (minimum_rr); a few tests pass min_rr explicitly to
prove the parameter path, never a second hard-coded threshold.

Run inside the backend container:  python test_rr_gate.py
"""

import json
import math
from types import SimpleNamespace

from app.api.routes.analysis import _json_safe
from app.core.config import settings
from app.services.ai.desk import build_entry_gate, build_plan_view
from app.services.analysis.confirmation import ConfirmationResult
from app.services.analysis.levels import KeyLevels, LevelZone
from app.services.analysis.scenario import Scenario
from app.services.analysis.stop import StopPlan
from app.services.analysis.trade_plan import (
    EXECUTABLE_STATUSES,
    build_trade_plan,
    effective_rr,
    minimum_rr,
)
from app.services.chart.overlays import build_chart_overlays

passed = failed = 0
RISK = SimpleNamespace(risk_percent=1.0, risk_amount=10.0, volume=0.1, estimated_loss=10.0)


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def zone(p):
    return LevelZone(price=p, low=p, high=p, level_type="level")


def plan(direction, entry, stop, target, risk=RISK, spread=None, digits=5, min_rr=None, confirmed=True):
    sc = Scenario(name=f"t_{direction}", direction=direction, status="conditional", trigger="t", invalidation="i",
                  trigger_reference=entry, invalidation_reference=stop)
    conf = ConfirmationResult("x", confirmed, "test", entry_price=entry if confirmed else None,
                              stop_price=stop if direction == "bearish" else None)
    stop_plan = None if stop is None or not confirmed else StopPlan(direction=direction, entry_price=entry, stop_price=stop,
                                                                     stop_distance=abs(entry - stop), method="test", reasons=[])
    levels = KeyLevels(symbol="T", current_price=entry,
                       resistances=[zone(target)] if direction == "bullish" and target else [],
                       supports=[zone(target)] if direction == "bearish" and target else [])
    return build_trade_plan("T", sc, conf, stop_plan=stop_plan, risk_plan=risk, levels=levels,
                            price_digits=digits, spread=spread, min_rr=min_rr)


# ---------------------------------------------------------------- configuration
def test_minimum_comes_from_config():
    check("configured minimum RR is 2.00 (core/config.py)", settings.minimum_rr == 2.0 and minimum_rr() == 2.0)
    p = plan("bullish", 100.0, 99.0, 102.0)
    check("plan reports the minimum it was gated with", p.minimum_rr == 2.0)
    old = settings.minimum_rr
    try:
        settings.minimum_rr = 3.0  # proves the gate READS config (no second literal)
        check("gate follows the configured value (3.0 -> RR 2.0 is WAIT)", plan("bullish", 100.0, 99.0, 102.0).action == "WAIT")
    finally:
        settings.minimum_rr = old


# ---------------------------------------------------------------- RR boundary
def test_rr_boundaries_buy_and_sell():
    b199 = plan("bullish", 100.0, 99.0, 101.99)
    check("BUY RR 1.99 -> WAIT (status rr_below_minimum)", b199.action == "WAIT" and b199.status == "rr_below_minimum" and b199.rr_ratio == 1.99, (b199.action, b199.status, b199.rr_ratio))
    s199 = plan("bearish", 100.0, 101.0, 98.01)
    check("SELL RR 1.99 -> WAIT", s199.action == "WAIT" and s199.status == "rr_below_minimum" and s199.rr_ratio == 1.99, (s199.action, s199.status, s199.rr_ratio))
    b2 = plan("bullish", 100.0, 99.0, 102.0)
    check("BUY RR exactly 2.00 -> BUY", b2.action == "BUY" and b2.status == "ready_for_manual_review" and b2.rr_ratio == 2.0, (b2.action, b2.status, b2.rr_ratio))
    s2 = plan("bearish", 100.0, 101.0, 98.0)
    check("SELL RR exactly 2.00 -> SELL", s2.action == "SELL" and s2.status == "ready_for_manual_review" and s2.rr_ratio == 2.0, (s2.action, s2.status))
    b3 = plan("bullish", 100.0, 99.0, 103.5)
    s3 = plan("bearish", 100.0, 101.0, 96.0)
    check("BUY RR 3.5 / SELL RR 4.0 -> permitted", b3.action == "BUY" and s3.action == "SELL")
    nr = plan("bullish", 100.0, 99.0, 102.5, risk=None)
    check("RR >= 2 without account sizing -> BUY with status confirmed_needs_risk", nr.action == "BUY" and nr.status == "confirmed_needs_risk")
    nr_low = plan("bullish", 100.0, 99.0, 101.5, risk=None)
    check("RR 1.5 without account sizing -> WAIT (rr_below_minimum wins)", nr_low.action == "WAIT" and nr_low.status == "rr_below_minimum")
    edge = plan("bullish", 100.0, 99.0, 101.996)
    check("RR 1.996 is DISPLAYED 1.99 (rounded down) and is WAIT", edge.rr_ratio == 1.99 and edge.action == "WAIT", (edge.rr_ratio, edge.action))


def test_levels_are_not_moved_to_reach_the_minimum():
    p = plan("bullish", 3576.889, 3570.123, 3590.123, digits=3)  # RR 1.956
    check("below-minimum plan keeps the engine's own levels (no SL/TP moved)",
          (p.entry_price, p.stop_price, p.target_price) == (3576.889, 3570.123, 3590.123) and p.action == "WAIT", (p.entry_price, p.stop_price, p.target_price))
    check("direction stays the scenario's direction (not flipped)", p.direction == "bullish")
    check("warning explains the reason", any("below the minimum 2.00" in w for w in p.warnings), p.warnings)


# ---------------------------------------------------------------- missing / invalid inputs
def test_missing_and_invalid_inputs_are_wait():
    check("missing stop -> WAIT", plan("bullish", 100.0, None, 103.0).action == "WAIT")
    no_target = plan("bullish", 100.0, 99.0, None)
    check("missing target -> WAIT (confirmed_needs_target)", no_target.action == "WAIT" and no_target.status == "confirmed_needs_target", no_target.status)
    check("unconfirmed -> WAIT", plan("bullish", 100.0, 99.0, 103.0, confirmed=False).action == "WAIT")
    wrong = plan("bullish", 100.0, 101.0, 103.0)  # stop above a BUY entry
    check("invalid geometry (BUY stop above entry) -> WAIT", wrong.action == "WAIT", (wrong.status, wrong.action))
    check("effective_rr: wrong-side geometry -> None", effective_rr("bullish", 100, 101, 103) is None and effective_rr("bearish", 100, 99, 97) is None)
    check("effective_rr: NaN / inf / missing -> None",
          effective_rr("bullish", math.nan, 99, 103) is None and effective_rr("bullish", 100, 99, math.inf) is None
          and effective_rr("bullish", 100, None, 103) is None)
    check("effective_rr: unknown direction -> None", effective_rr("mixed", 100, 99, 103) is None)
    nan_plan = plan("bullish", 100.0, 99.0, math.nan)
    check("non-finite target in a plan -> WAIT", nan_plan.action == "WAIT", (nan_plan.status, nan_plan.action))


# ---------------------------------------------------------------- transaction cost
def test_spread_is_deducted_before_the_gate():
    gross_ok = plan("bullish", 100.0, 99.0, 102.1)  # gross 2.10
    check("gross 2.10 without spread data -> BUY (gate on gross RR)", gross_ok.action == "BUY" and gross_ok.rr_net is None)
    net_low = plan("bullish", 100.0, 99.0, 102.1, spread=0.05)  # net (2.10-0.05)/(1+0.05) = 1.952
    check("gross 2.10, spread 0.05 -> net 1.95 -> WAIT", net_low.action == "WAIT" and net_low.rr_net == 1.95 and net_low.rr_ratio == 2.1,
          (net_low.action, net_low.rr_ratio, net_low.rr_net))
    net_ok = plan("bearish", 100.0, 101.0, 97.5, spread=0.05)  # net (2.5-0.05)/1.05 = 2.333
    check("SELL gross 2.50, spread 0.05 -> net 2.33 -> SELL", net_ok.action == "SELL" and net_ok.rr_net == 2.33 and net_ok.spread_cost == 0.05)
    xau = plan("bullish", 3660.345, 3655.997, 3665.687, spread=0.199, digits=3)  # live-like XAU: gross 1.23
    check("XAU live-like setup (gross 1.23, spread 0.199) -> WAIT", xau.action == "WAIT" and xau.status == "rr_below_minimum", (xau.rr_ratio, xau.rr_net))


# ---------------------------------------------------------------- consumers / serialization
def test_serialization_and_consumers_are_consistent():
    grid = []
    for direction, entry, stop in (("bullish", 100.0, 99.0), ("bearish", 100.0, 101.0)):
        for reward in (0.5, 1.5, 1.99, 2.0, 2.01, 3.0):
            target = entry + reward if direction == "bullish" else entry - reward
            for risk in (RISK, None):
                for spread in (None, 0.02):
                    grid.append(plan(direction, entry, stop, target, risk=risk, spread=spread))
    bad = []
    for p in grid:
        d = json.loads(json.dumps(_json_safe(p)))
        rr = effective_rr(p.direction, p.entry_price, p.stop_price, p.target_price, p.spread_cost)
        if d["action"] != p.action or "rr_net" not in d or "minimum_rr" not in d:
            bad.append(("serialization", d.get("action"), p.action))
        if p.action in ("BUY", "SELL") and not (p.status in EXECUTABLE_STATUSES and rr is not None and rr >= p.minimum_rr - 1e-9):
            bad.append(("action without gate", p.status, rr))
        if p.status == "ready_for_manual_review" and p.action == "WAIT":
            bad.append(("ready but WAIT", p.rr_ratio, p.rr_net))
        if p.action == "WAIT" and p.status in EXECUTABLE_STATUSES and rr is not None and rr >= p.minimum_rr:
            bad.append(("eligible but WAIT", p.status, rr))
    check(f"{len(grid)} plans: API dict == plan action; BUY/SELL only with gate; ready <=> executable", not bad, bad[:5])

    ready_low = {"status": "ready_for_manual_review", "entry_price": 100.0, "action": "WAIT"}
    gate = build_entry_gate({"trade_plan": ready_low, "scenarios": {}})
    check("entry gate never opens on WAIT, even with status ready", gate["can_enter_now"] is False)
    gate = build_entry_gate({"trade_plan": {"status": "rr_below_minimum", "entry_price": 100.0, "action": "WAIT"}, "scenarios": {}})
    check("entry gate explains rr_below_minimum", gate["can_enter_now"] is False and "RR" in gate["blockers"][0], gate["blockers"])

    def overlays_for(p):
        ctx = {"symbol": "T", "generated_at_utc": "2026-11-27T00:00:00+00:00", "multi_timeframe": {},
               "key_levels": {"current_price": 100.0}, "scenarios": {}, "trade_plan": json.loads(json.dumps(_json_safe(p)))}
        return [o for o in build_chart_overlays(ctx)["overlays"] if o["layer"] == "trade_plan"]
    low = overlays_for(plan("bullish", 100.0, 99.0, 101.5))
    ok = overlays_for(plan("bullish", 100.0, 99.0, 102.5))
    check("chart: RR below minimum draws no position (WAITING label only)", [o["kind"] for o in low] == ["label"], low)
    check("chart: valid RR >= minimum draws the position with the plan's own levels",
          len(ok) == 1 and ok[0]["kind"] == "position" and (ok[0]["entry"], ok[0]["stop"], ok[0]["target"]) == (100.0, 99.0, 102.5), ok)

    # AI Desk reads the engine's plan verbatim (no own RR / verdict logic)
    def desk_view(p):
        return build_plan_view({"trade_plan": json.loads(json.dumps(_json_safe(p)))})
    d199 = desk_view(plan("bullish", 100.0, 99.0, 101.99))
    d2 = desk_view(plan("bullish", 100.0, 99.0, 102.0))
    check("AI desk: RR 1.99 plan -> not executable, WAIT and levels copied verbatim",
          d199["executable"] is False and d199["action"] == "WAIT" and d199["status"] == "rr_below_minimum"
          and (d199["entry_price"], d199["stop_price"], d199["target_price"], d199["rr_ratio"]) == (100.0, 99.0, 101.99, 1.99), d199)
    check("AI desk: RR 2.00 plan -> executable BUY, same numbers as the Trade Plan",
          d2["executable"] is True and d2["action"] == "BUY" and d2["rr_ratio"] == 2.0 and d2["minimum_rr"] == 2.0, d2)


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                check(name, False, repr(exc))
    print(f"\n{passed}/{passed + failed} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
