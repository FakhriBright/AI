"""Historical replay of the deterministic pipeline + strategy engine.

Uses REAL candles fetched once from the MT5 bridge (read-only) and replays the
full pipeline as of each M5 close in the window, with an isolated lifecycle
store. At step t the provider serves only candles CLOSED at t (no forming bar,
no look-ahead); the spread is that bar's own recorded M1 spread when the
bridge provides it, otherwise None (the gate then uses gross RR).

Reports what actually happened in the replay: strategy selection, regime
changes, switches, lifecycle transitions, entry confirmations (plan levels
copied from the Trade Plan), invalidations / expiries, RR-gate and SL/TP
validity, plus every invariant violation. It does NOT simulate fills,
outcomes or profitability.

Usage (backend root): python scripts/replay_strategy.py SYMBOL HOURS [--end ISO_UTC] [--twice]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend root (like check_validator.py)

import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.api.routes.analysis import _build_response
from app.core.config import settings
from app.services.ai.base import AIResponse
from app.services.analysis.candles import candle_close_time
from app.services.analysis.pipeline import AnalysisPipelineResult, _build_deterministic
from app.services.market_data.base import SymbolInfo
from app.services.market_data.mt5_bridge import MT5BridgeProvider
from app.services.strategy import lifecycle as lc
from scripts.forward_shadow import check_cycle

FETCH = {"M1": 3500, "M5": 1500, "M15": 1000, "M30": 1000, "H1": 1000, "H4": 1000, "D1": 1000}


class ReplayProvider:
    def __init__(self, data, info):
        self.data, self.info, self.now = data, info, None

    def _closed(self, tf):
        return [c for c in self.data[tf] if candle_close_time(c.time_utc, tf) <= self.now]

    async def get_candles(self, symbol, timeframe, count):
        return self._closed(timeframe)[-count:]

    async def symbol_info(self, symbol):
        m1 = self._closed("M1")
        spread = m1[-1].spread if m1 and m1[-1].spread is not None else None
        return SymbolInfo(**{**self.info.model_dump(), "spread_current": spread})

    async def account_info(self):
        raise RuntimeError("no account data in replay")


async def fetch(symbol):
    live = MT5BridgeProvider(settings.mt5_bridge_url, 120)  # large one-off history fetch
    try:
        data = {tf: await live.get_candles(symbol, tf, n) for tf, n in FETCH.items()}
        info = await live.symbol_info(symbol)
    finally:
        await live.aclose()
    return data, info


async def replay(symbol, data, info, hours, end=None):
    rp = ReplayProvider(data, info)
    store = lc.LifecycleStore()
    m5 = data["M5"]
    # Window end: --end (UTC) or the last fully closed M5 bar of the fetched set.
    end = end or candle_close_time(m5[-2].time_utc, "M5")
    start = end - timedelta(hours=hours)
    steps = [candle_close_time(c.time_utc, "M5") for c in m5 if start < candle_close_time(c.time_utc, "M5") <= end]
    rows, violations, errors = [], [], Counter()
    regimes_prev, regime_changes = {}, Counter()
    for t in steps:
        rp.now = t + timedelta(seconds=1)
        try:
            det = await _build_deterministic(symbol, rp, None, 300, now=rp.now, store=store)
        except Exception as exc:  # noqa: BLE001 - e.g. market closed gap / insufficient data
            key = f"{type(exc).__name__}: {str(exc)[:80]}"
            if key not in errors:
                import traceback
                print(f"ERROR at {t.isoformat()}:\n" + "".join(traceback.format_exception(exc)[-4:]), flush=True)
            errors[key] += 1
            continue
        res = AnalysisPipelineResult(**{k: getattr(det, k) for k in det.__dataclass_fields__},
                                     ai_response=AIResponse(provider="skipped", model="skipped", analysis=""))
        resp = json.loads(json.dumps(_build_response(res).model_dump(), default=str))
        bad = check_cycle(resp, det.ai_context)
        violations += [f"{t.isoformat()}: {b}" for b in bad]
        s, p = resp["strategy"], resp["trade_plan"]
        a = s["active"] or {}
        for tf, r in resp["intelligence"]["regimes"].items():
            if tf in regimes_prev and regimes_prev[tf] != r["regime"]:
                regime_changes[tf] += 1
            regimes_prev[tf] = r["regime"]
        rows.append({
            "t": t.isoformat(), "strategy": a.get("strategy_id"), "dir": a.get("direction"), "tf": a.get("timeframe"),
            "state": s["lifecycle"].get("state"), "action": p["action"], "status": p["status"],
            "entry": p["entry_price"], "stop": p["stop_price"], "target": p["target_price"],
            "rr": p["rr_ratio"], "rr_net": p["rr_net"], "switch": s["switch"], "previous": s["previous"],
        })
    snap = store.snapshot(symbol)
    entries = [r for r in rows if r["action"] in ("BUY", "SELL")]
    confirmed_blocked = Counter(r["status"] for r in rows if r["state"] == "WAITING_CONFIRMATION")
    return {
        "symbol": symbol, "window_utc": [start.isoformat(), end.isoformat()], "steps": len(steps),
        "evaluated": len(rows), "errors": dict(errors),
        "strategies_selected": dict(Counter(f"{r['strategy']}:{r['dir']}:{r['tf']}" for r in rows)),
        "lifecycle_state_steps": dict(Counter(r["state"] or "NONE" for r in rows)),
        "actions": dict(Counter(r["action"] for r in rows)),
        "plan_statuses": dict(Counter(r["status"] for r in rows)),
        "waiting_confirmation_by_plan_status": dict(confirmed_blocked),
        "switches": [r["switch"] for r in rows if r["switch"]],
        "terminal": dict(Counter(p["state"] for r in rows for p in r["previous"])),
        "regime_changes": dict(regime_changes),
        "transitions_total": len(snap["transitions"]), "alerts_kept": len(snap["alerts"]),
        "rejected_transitions": snap["rejected_transitions"],
        "entries": entries,
        "violations": violations,
        "sequence": [(r["t"][11:16], r["strategy"], r["dir"], r["state"], r["action"]) for r in rows],
    }


async def main():
    symbol, hours = sys.argv[1], float(sys.argv[2])
    end = None
    if "--end" in sys.argv:
        end = datetime.fromisoformat(sys.argv[sys.argv.index("--end") + 1].replace("Z", "+00:00"))
    data, info = await fetch(symbol)
    print("fetched", {tf: (len(v), v[0].time_utc.isoformat(), v[-1].time_utc.isoformat()) for tf, v in data.items()},
          "M1 spread present:", sum(1 for c in data["M1"] if c.spread is not None), flush=True)
    out = await replay(symbol, data, info, hours, end)
    if "--twice" in sys.argv:
        again = await replay(symbol, data, info, hours, end)
        out["deterministic_rerun_identical"] = again["sequence"] == out["sequence"] and again["entries"] == out["entries"]
    seq = out.pop("sequence")
    print("REPLAY " + json.dumps(out, default=str))
    print("SEQUENCE_HEAD", seq[:5], "TAIL", seq[-5:])


if __name__ == "__main__":
    asyncio.run(main())
