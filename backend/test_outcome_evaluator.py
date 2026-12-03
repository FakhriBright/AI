"""Outcome evaluator rules (fill, SL, TP, spread, ambiguous, expired,
unresolved, gaps, metrics, determinism). Synthetic M1 bars only: no market
data, no network, no strategy code involved.

Run:  python test_outcome_evaluator.py
"""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from scripts.outcome_evaluator import Bar, EvaluatorConfig, Signal, evaluate, simulate, summarize  # noqa: E402

passed = failed = 0
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
POINT, DIGITS = 0.01, 2


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def bars(rows, start=T0, spread=10):
    """rows: (open, high, low, close[, spread_points]) per M1 bar from `start`."""
    out = []
    for i, r in enumerate(rows):
        sp = r[4] if len(r) > 4 else spread
        out.append(Bar(time=start + timedelta(minutes=i), open=r[0], high=r[1], low=r[2], close=r[3], spread_points=sp))
    return out


def sig(direction="bullish", entry=100.0, stop=99.0, target=102.0, t=T0, sid="s1", **kw):
    return Signal(id=sid, symbol="T", time=t, direction=direction, entry=entry, stop=stop, target=target, **kw)


def sim(s, b, cfg=EvaluatorConfig(), use_spread=True):
    return simulate(s, b, [x.time for x in b], POINT, DIGITS, cfg, use_spread)


# ---------------------------------------------------------------- market fill
def test_buy_fill_at_ask_and_tp():
    b = bars([(100.0, 100.5, 99.8, 100.4), (100.4, 102.1, 100.3, 102.0)])
    r = sim(sig(), b)
    check("BUY fills at the next M1 open + spread (Ask)", r["fill_price"] == 100.1 and r["fill_time"] == T0.isoformat(), r)
    check("BUY TP hit when Bid high >= TP; exit at TP", r["status"] == "tp_hit" and r["exit_price"] == 102.0, r)
    check("net R uses the spread: (102 - 100.1) / 1R", abs(r["r"] - 1.9) < 1e-9, r["r"])
    g = sim(sig(), b, use_spread=False)
    check("gross R = same rules without spread", g["fill_price"] == 100.0 and abs(g["r"] - 2.0) < 1e-9, g)


def test_sell_exits_at_ask_so_spread_can_trigger_the_stop():
    # Bid high 100.95 < SL 101; Ask high = 100.95 + 0.10 = 101.05 >= SL
    b = bars([(100.0, 100.2, 99.9, 100.0), (100.0, 100.95, 99.9, 100.1)])
    s = sig("bearish", entry=100.0, stop=101.0, target=98.0)
    net, gross = sim(s, b), sim(s, b, use_spread=False)
    check("SELL fills at Bid open", net["fill_price"] == 100.0, net)
    check("SELL SL triggers on Ask (spread) although Bid never reached it", net["status"] == "sl_hit"
          and abs(net["r"] + 1.0) < 1e-9, net)
    check("without spread the same path is unresolved (outcome differs, not only R)", gross["status"] == "unresolved", gross)


def test_signal_time_boundary_no_lookahead():
    early = bars([(105.0, 110.0, 90.0, 105.0)], start=T0 - timedelta(minutes=1))
    later = bars([(100.0, 100.2, 99.9, 100.1)])
    r = sim(sig(), early + later)
    check("bars opening before the signal time are never used (fill = first bar at/after t)",
          r["fill_time"] == T0.isoformat() and r["status"] == "unresolved", r)
    r2 = sim(sig(t=T0 + timedelta(seconds=1)), early + later + bars([(100.0, 100.1, 99.9, 100.0)], start=T0 + timedelta(minutes=1)))
    check("a signal at t+1s fills on the next bar, not the one already open", r2["fill_time"] == (T0 + timedelta(minutes=1)).isoformat(), r2)


def test_rejected_at_fill():
    check("BUY next open already at/below SL -> rejected_at_fill",
          sim(sig(), bars([(98.9, 99.0, 98.5, 98.8)]))["status"] == "rejected_at_fill")
    check("BUY next open already at/above TP -> rejected_at_fill",
          sim(sig(), bars([(102.0, 102.2, 101.9, 102.1)]))["status"] == "rejected_at_fill")
    check("SELL: Ask open beyond SL -> rejected (spread counted)",
          sim(sig("bearish", entry=100.0, stop=101.0, target=98.0), bars([(100.95, 101.0, 100.9, 100.95)]))["status"] == "rejected_at_fill")


# ---------------------------------------------------------------- same bar / gaps
def test_same_bar_sl_and_tp_is_ambiguous():
    b = bars([(100.0, 100.2, 99.9, 100.0), (100.0, 102.5, 98.5, 100.0)])
    r = sim(sig(), b)
    check("SL and TP inside one M1 bar -> ambiguous (no favourable pick)", r["status"] == "ambiguous" and r["r"] is None, r)
    check("ambiguous keeps both bounds (r_if_sl / r_if_tp)", r["r_if_sl"] < 0 < r["r_if_tp"], r)
    r0 = sim(sig(), bars([(100.0, 102.5, 98.5, 100.0)]))
    check("both inside the fill bar itself -> ambiguous too", r0["status"] == "ambiguous", r0)


def test_gaps():
    b = bars([(100.0, 100.2, 99.9, 100.0), (98.0, 98.5, 97.5, 98.2)])
    r = sim(sig(), b)
    check("gap through the SL exits at the open (worse than the stop)", r["status"] == "sl_hit" and r["exit_price"] == 98.0
          and r["r"] < -1.0, r)
    b2 = bars([(100.0, 100.2, 99.9, 100.0), (103.0, 103.5, 102.8, 103.2)])
    r2 = sim(sig(), b2)
    check("gap through the TP exits at the TP (no positive slippage)", r2["status"] == "tp_hit" and r2["exit_price"] == 102.0, r2)
    b3 = bars([(100.0, 100.2, 99.9, 100.0), (98.0, 103.0, 97.0, 100.0)])
    check("open beyond SL decides the bar even if TP is also touched later", sim(sig(), b3)["status"] == "sl_hit")


# ---------------------------------------------------------------- limit mode
LIMIT = EvaluatorConfig(fill_mode="limit_at_plan_entry", limit_expiry_minutes=3)


def test_limit_fill_expiry_and_cancel():
    b = bars([(100.5, 100.6, 100.3, 100.4, 0), (100.4, 100.5, 99.95, 100.2, 0), (100.2, 102.2, 100.1, 102.0, 0)])
    r = sim(sig(), b, LIMIT)
    check("limit fills at the plan entry (no price improvement)", r["fill_price"] == 100.0
          and r["fill_time"] == (T0 + timedelta(minutes=1)).isoformat(), r)
    check("then TP on a later bar", r["status"] == "tp_hit" and abs(r["r"] - 2.0) < 1e-9, r)
    never = bars([(100.5, 100.7, 100.3, 100.5, 0)] * 5)
    check("limit not touched within the expiry -> expired_without_fill", sim(sig(), never, LIMIT)["status"] == "expired_without_fill")
    up = bars([(100.5, 102.1, 100.3, 102.0, 0)])
    check("target reached before the fill -> cancelled (expired_without_fill)", sim(sig(), up, LIMIT)["status"] == "expired_without_fill")
    keep = EvaluatorConfig(fill_mode="limit_at_plan_entry", limit_expiry_minutes=3, cancel_if_target_before_fill=False)
    check("with cancel off the order stays alive", sim(sig(), up + bars([(101.0, 101.0, 99.9, 100.0, 0)], start=T0 + timedelta(minutes=1)), keep)["fill_price"] == 100.0)
    check("data ends before the limit could fill or expire -> unresolved", sim(sig(), never[:1], LIMIT)["status"] == "unresolved")


def test_limit_fill_bar_rules():
    both = bars([(100.5, 102.5, 99.95, 101.0, 0)])
    check("limit fill and TP in the same bar -> ambiguous", sim(sig(), both, LIMIT)["status"] == "ambiguous")
    down = bars([(100.5, 100.6, 98.9, 99.0, 0)])
    r = sim(sig(), down, LIMIT)
    check("limit fill and SL in the same bar -> SL (the stop lies beyond the limit)", r["status"] == "sl_hit" and abs(r["r"] + 1) < 1e-9, r)
    gap = bars([(98.5, 98.6, 98.4, 98.5, 0)])
    check("limit bar opening beyond the SL -> rejected_at_fill", sim(sig(), gap, LIMIT)["status"] == "rejected_at_fill")


# ---------------------------------------------------------------- unresolved / spread
def test_unresolved_and_spread_missing():
    flat = bars([(100.0, 100.3, 99.9, 100.1)] * 3)
    r = sim(sig(), flat)
    check("neither level before the data ends -> unresolved with open R info only", r["status"] == "unresolved"
          and r["r"] is None and "open_r_at_data_end" in r, r)
    check("no bar after the signal -> unresolved, not filled", sim(sig(t=T0 + timedelta(hours=1)), flat)["fill_price"] is None)
    mh = sim(sig(), flat, EvaluatorConfig(max_hold_minutes=2))
    check("max_hold_minutes ends the trade as unresolved", mh["status"] == "unresolved" and mh["reason"] == "max hold reached", mh)
    miss = sim(sig(), bars([(100.0, 102.1, 99.9, 102.0, None)]))
    check("missing bar spread = 0 and flagged", miss["spread_missing"] and miss["fill_price"] == 100.0, miss)
    bad = sim(sig(stop=100.5), flat)
    check("invalid plan geometry is never simulated", bad["status"] == "unresolved" and bad["reason"] == "invalid plan geometry")


# ---------------------------------------------------------------- metrics / determinism
def _book():
    b = bars([(100.0, 100.2, 99.9, 100.0, 0)] + [(100.0, 100.1, 99.95, 100.0, 0)] * 30)
    # three signals with known outcomes, at different minutes
    paths = {
        1: (100.0, 102.1, 99.95, 102.0, 0),  # TP  (+2R)
        5: (100.0, 100.1, 98.9, 99.0, 0),    # SL  (-1R)
        9: (100.0, 102.5, 98.5, 100.0, 0),   # ambiguous
    }
    for i, row in paths.items():
        b[i] = Bar(time=b[i].time, open=row[0], high=row[1], low=row[2], close=row[3], spread_points=row[4])
    signals = [
        sig(t=T0 + timedelta(minutes=1), sid="a", strategy="x", timeframe="M5"),
        sig(t=T0 + timedelta(minutes=5), sid="b", strategy="y", timeframe="M15"),
        sig(t=T0 + timedelta(minutes=9), sid="c", strategy="x", timeframe="M5"),
        sig(t=T0 + timedelta(minutes=20), sid="d", strategy="y", timeframe="M15"),  # unresolved
    ]
    return signals, b


def test_metrics():
    signals, b = _book()
    res = evaluate(signals, b, POINT, DIGITS, dataset_id="sha256:test")
    m = res["metrics"]["net"]
    check("counts: 4 signals, 4 filled, 2 resolved, 1 ambiguous, 1 unresolved",
          (m["signals"], m["filled"], m["resolved"], m["ambiguous"], m["unresolved"]) == (4, 4, 2, 1, 1), m)
    check("win rate 0.5, total +1R, avg/expectancy +0.5R", m["win_rate"] == 0.5 and m["total_r"] == 1.0
          and m["avg_r"] == 0.5 and m["expectancy_r"] == 0.5, m)
    check("profit factor 2.0, max drawdown 1R (equity +2 then -1)", m["profit_factor"] == 2.0 and m["max_drawdown_r"] == 1.0, m)
    check("ambiguous sensitivity bounds: all-SL 0R, all-TP +3R",
          m["total_r_if_ambiguous_all_sl"] == 0.0 and m["total_r_if_ambiguous_all_tp"] == 3.0, m)
    by = res["metrics"]["by"]
    check("breakdown by strategy / timeframe / session / direction / symbol",
          set(by) == {"symbol", "strategy", "timeframe", "session", "direction"}
          and by["strategy"]["x"]["resolved"] == 1 and by["session"]["london"]["signals"] == 4, by["session"])
    empty = summarize([], "net")
    check("no resolved trades -> no win rate claimed", empty["win_rate"] is None and "note" in empty)
    check("result stores config, assumptions and dataset id", res["config"]["fill_mode"] == "next_bar_open"
          and res["assumptions"] and res["dataset_id"] == "sha256:test")


def test_determinism():
    signals, b = _book()
    a = evaluate(signals, b, POINT, DIGITS, dataset_id="d")
    c = evaluate(list(reversed(signals)), list(reversed(b)), POINT, DIGITS, dataset_id="d")
    check("same inputs (any order) -> identical result_id", a["result_id"] == c["result_id"])
    d = evaluate(signals, b, POINT, DIGITS, cfg=EvaluatorConfig(fill_mode="limit_at_plan_entry"), dataset_id="d")
    check("a different config -> a different result_id", d["result_id"] != a["result_id"])


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                check(name, False, repr(exc))
    print(f"\n{passed}/{passed + failed} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
