"""Forward validation in shadow mode (read-only, no AI, no order).

Runs the live deterministic pipeline every INTERVAL seconds for the given
symbols, with its own in-memory lifecycle store, and checks invariants on each
cycle:
  - action BUY/SELL only with lifecycle ENTRY_VALID, an executable status and
    net RR (gross when no spread) >= minimum_rr; finite levels, valid geometry
  - every lifecycle transition is allowed (rejected_transitions stays 0)
  - chart position overlay exists iff the plan is BUY/SELL, with the plan's
    own entry/stop/target; strategy overlay = active zone / invalidation
  - desk plan == Trade Plan; desk strategy state == lifecycle state
  - AI provider "skipped" (no AI call)
Prints one line per cycle and a JSON summary at the end. Does not claim
anything beyond the cycles it actually ran.

Usage (backend root): python scripts/forward_shadow.py CYCLES INTERVAL_SECONDS SYMBOL...
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend root (like check_validator.py)

import asyncio
import json
import math
from datetime import datetime, timezone

from app.api.routes.analysis import _build_response
from app.core.config import settings
from app.services.ai.desk import build_desk_brief
from app.services.analysis.pipeline import analyze_symbol
from app.services.analysis.trade_plan import EXECUTABLE_STATUSES, effective_rr
from app.services.market_data.mt5_bridge import MT5BridgeProvider
from app.services.strategy import lifecycle as lc
import app.services.analysis.pipeline as pipeline_mod

STORE = lc.LifecycleStore()


def check_cycle(resp: dict, ai_context: dict) -> list[str]:
    bad = []
    p, s = resp["trade_plan"], resp["strategy"]
    life = s["lifecycle"]
    action = p["action"]
    if action in ("BUY", "SELL"):
        prices = [p.get(k) for k in ("entry_price", "stop_price", "target_price")]
        if any(v is None or not math.isfinite(v) for v in prices):
            bad.append("BUY/SELL with a missing / non-finite level")
        rr = effective_rr(p["direction"], *prices, p.get("spread_cost"))
        if rr is None or rr < p["minimum_rr"] - 1e-9:
            bad.append(f"BUY/SELL below minimum RR ({rr})")
        if p["status"] not in EXECUTABLE_STATUSES:
            bad.append(f"BUY/SELL with status {p['status']}")
        if life.get("state") != "ENTRY_VALID":
            bad.append(f"BUY/SELL while lifecycle {life.get('state')}")
        if (action == "BUY") != (p["direction"] == "bullish"):
            bad.append("action/direction mismatch")
    if life.get("state") == "ENTRY_VALID" and action not in ("BUY", "SELL"):
        bad.append("ENTRY_VALID without an executable plan")
    if s.get("rejected_transitions"):
        bad.append(f"{s['rejected_transitions']} invalid lifecycle transitions refused")
    ov = resp["chart_overlays"]["overlays"]
    pos = [o for o in ov if o["kind"] == "position"]
    if (action in ("BUY", "SELL")) != bool(pos):
        bad.append("chart position overlay does not match the plan action")
    for o in pos:
        if (o["entry"], o["stop"], o.get("target")) != (p["entry_price"], p["stop_price"], p["target_price"]):
            bad.append("chart position levels differ from the Trade Plan")
    ids = [o["id"] for o in ov]
    if len(ids) != len(set(ids)):
        bad.append("duplicate overlay ids")
    a = s.get("active")
    if a:
        zone = [o for o in ov if o["layer"] == "strategy" and ":strategy:zone:" in o["id"]]
        z = a["zone"]
        if not zone or (zone[0].get("price_low", zone[0].get("price")), zone[0].get("price_high", zone[0].get("price"))) != (z["low"], z["high"]):
            bad.append("strategy overlay zone differs from the active strategy")
        if p.get("strategy_id") != a["strategy_id"] or p.get("lifecycle_state") != life.get("state"):
            bad.append("Trade Plan strategy/lifecycle differ from the strategy engine")
    brief = build_desk_brief(ai_context)
    for k in ("entry_price", "stop_price", "target_price", "rr_ratio", "action", "status"):
        if brief["plan"].get(k) != p.get(k):
            bad.append(f"desk plan {k} differs from Trade Plan")
    if brief["strategy"].get("state") != life.get("state"):
        bad.append("desk strategy state differs from lifecycle")
    if resp["ai"]["provider"] != "skipped":
        bad.append(f"AI provider called: {resp['ai']['provider']}")
    return bad


async def main(cycles: int, interval: float, symbols: list[str]):
    provider = MT5BridgeProvider(settings.mt5_bridge_url, settings.mt5_bridge_timeout_seconds)
    orig = pipeline_mod.DEFAULT_STORE
    pipeline_mod.DEFAULT_STORE = STORE  # isolated memory for this run
    summary = {sym: {"cycles": 0, "errors": 0, "violations": [], "states": {}, "actions": {}, "strategies": {},
                     "transitions": 0, "alerts": 0} for sym in symbols}
    started = datetime.now(timezone.utc).isoformat()
    try:
        for i in range(cycles):
            for sym in symbols:
                sm = summary[sym]
                try:
                    res = await analyze_symbol(sym, provider, ai_service=None, run_ai=False)
                    resp = json.loads(json.dumps(_build_response(res).model_dump(), default=str))
                except Exception as exc:  # noqa: BLE001
                    sm["errors"] += 1
                    print(f"{i:03d} {sym} ERROR {type(exc).__name__}: {str(exc)[:120]}", flush=True)
                    continue
                bad = check_cycle(resp, res.ai_context)
                sm["cycles"] += 1
                life = resp["strategy"]["lifecycle"]
                a = resp["strategy"]["active"] or {}
                st = life.get("state") or "NONE"
                sm["states"][st] = sm["states"].get(st, 0) + 1
                act = resp["trade_plan"]["action"]
                sm["actions"][act] = sm["actions"].get(act, 0) + 1
                key = f"{a.get('strategy_id')}:{a.get('direction')}:{a.get('timeframe')}"
                sm["strategies"][key] = sm["strategies"].get(key, 0) + 1
                sm["violations"] += [f"cycle {i}: {b}" for b in bad]
                print(f"{i:03d} {sym} {resp['generated_at_utc'][11:19]} {key} {st} plan={act}/{resp['trade_plan']['status']} "
                      f"tf_status={ {k: v['status'] for k, v in resp['intelligence']['evidence']['timeframes'].items()} } "
                      f"{'OK' if not bad else bad}", flush=True)
            if i < cycles - 1:
                await asyncio.sleep(interval)
    finally:
        pipeline_mod.DEFAULT_STORE = orig
        await provider.aclose()
    for sym in symbols:
        snap = STORE.snapshot(sym)
        summary[sym]["transitions"] = len(snap["transitions"])
        summary[sym]["alerts"] = len(snap["alerts"])
        summary[sym]["rejected_transitions"] = snap["rejected_transitions"]
        summary[sym]["alert_states"] = [a["state"] for a in snap["alerts"]][::-1]
    print("SUMMARY " + json.dumps({"started_utc": started, "ended_utc": datetime.now(timezone.utc).isoformat(),
                                   "interval_s": interval, **summary}))


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]), float(sys.argv[2]), sys.argv[3:] or ["XAUUSDm", "EURUSDm"]))
