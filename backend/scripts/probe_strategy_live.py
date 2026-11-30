"""Live read-only probe of the deterministic pipeline + strategy engine.
No AI call (run_ai=False), no order. Prints a compact summary per symbol.

Usage (backend root): python scripts/probe_strategy_live.py [SYMBOL ...]   (default XAUUSDm EURUSDm)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend root (like check_validator.py)

import asyncio
import json

from app.api.routes.analysis import _build_response
from app.core.config import settings
from app.services.analysis.pipeline import analyze_symbol
from app.services.market_data.mt5_bridge import MT5BridgeProvider


async def main(symbols):
    provider = MT5BridgeProvider(settings.mt5_bridge_url, settings.mt5_bridge_timeout_seconds)
    try:
        for sym in symbols:
            res = await analyze_symbol(sym, provider, ai_service=None, run_ai=False)
            resp = _build_response(res).model_dump()
            s = resp["strategy"]
            p = resp["trade_plan"]
            print(f"===== {sym} @ {resp['generated_at_utc']} price {resp['key_levels']['current_price']}")
            print("plan:", {k: p.get(k) for k in ("scenario_name", "direction", "status", "action", "entry_price",
                                                   "stop_price", "target_price", "rr_ratio", "rr_net",
                                                   "lifecycle_state", "strategy_id")})
            print("ai provider:", resp["ai"]["provider"])
            a = s["active"]
            if a:
                print("active:", a["name"], a["direction"], a["timeframe"], "score", a["score"], "zone", a["zone"],
                      "inv", a["invalidation_price"], "regime", a["regime"])
                print("  evidence_for:", a["evidence_for"][:4], " against:", a["evidence_against"][:3])
            print("lifecycle:", s["lifecycle"])
            print("counts:", s["candidate_counts"], "switch:", s["switch"], "previous:", s["previous"])
            for c in s["candidates"]:
                print("  cand:", c["name"], c["direction"], c["timeframe"], c["score"], "eligible" if c["eligible"] else c["blockers"][:1])
            ov = [o for o in resp["chart_overlays"]["overlays"] if o["layer"] in ("strategy", "trade_plan")]
            for o in ov:
                print("  overlay:", o["id"], o["kind"], o["status"], o.get("price"), o.get("price_low"), o.get("price_high"))
            print("alerts:", [(x["state"], x["strategy"], x["direction"]) for x in s["alerts"]])
            print("intel counts:", resp["intelligence"]["evidence"]["counts"], "mtf:", resp["intelligence"]["mtf"]["alignment"])
            json.dumps(resp)  # serializable
    finally:
        await provider.aclose()


asyncio.run(main(sys.argv[1:] or ["XAUUSDm", "EURUSDm"]))
