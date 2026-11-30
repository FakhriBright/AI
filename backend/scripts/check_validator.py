"""Run the AI-desk / grounding checks on known cases and print PASS/FAIL.

Works inside the container (unlike unit tests, which are not copied there):

    docker exec ai-backend-1 python scripts/check_validator.py

It exercises the real code paths and exits with status 1 if any check fails.
The AI desk must not compute levels: entry/SL/TP/RR/action come only from the
deterministic Trade Plan (desk.plan); scenario references carry the engine's
trigger/invalidation only.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.ai.answer_audit import audit_answer  # noqa: E402
from app.services.ai import desk  # noqa: E402
from app.services.ai.desk import build_desk_brief, build_plan_view  # noqa: E402


def _ctx(price, plan, scenario):
    return {
        "key_levels": {"current_price": price, "supports": [], "resistances": []},
        "scenarios": {"current_price": price, "intraday_scenarios": [scenario]},
        "trade_plan": plan,
    }


def run_checks() -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        out.append((name, bool(ok), detail))

    bear = {
        "name": "bearish_continuation", "direction": "bearish",
        "trigger_reference": 4131.238, "invalidation_reference": 4134.379,
        "atr_reference": 2.0, "trigger_confirmed": False,
    }
    wait_plan = {"scenario_name": "bearish_continuation", "direction": "bearish", "status": "rr_below_minimum",
                 "action": "WAIT", "entry_price": 4131.0, "stop_price": 4134.379, "target_price": 4125.104,
                 "rr_ratio": 1.74, "minimum_rr": 2.0, "price_digits": 3}

    # 1. the desk copies the Trade Plan; it never replaces the stop or re-targets
    brief = build_desk_brief(_ctx(4133.945, wait_plan, bear))
    plan = brief["plan"]
    check("desk plan == trade plan levels",
          (plan["entry_price"], plan["stop_price"], plan["target_price"], plan["rr_ratio"])
          == (4131.0, 4134.379, 4125.104, 1.74), str(plan))
    check("WAIT plan is not executable", plan["executable"] is False and plan["action"] == "WAIT")
    check("no desk-computed setup views", "setups" not in brief and '"raw_stop"' not in desk.dumps(brief))

    # 2. scenario references are engine values (no entry/SL/TP/RR fields)
    ref = brief["scenario_references"][0]
    check("reference keeps the engine trigger/invalidation",
          (ref["trigger_reference"], ref["invalidation_reference"]) == (4131.238, 4134.379), str(ref))
    check("reference has no levels of its own",
          not ({"entry", "stop", "target", "rr"} & set(ref)) and ref["place_order_now"] is False, str(ref))

    # 3. the calculator is gone (nothing left that could re-derive a stop)
    gone = [n for n in ("build_setups", "_plan_view", "check_view", "MIN_STOP_ATR", "FALLBACK_STOP_ATR")
            if hasattr(desk, n)]
    check("stop/target calculator removed from the desk", not gone, str(gone))
    check("executable only with an engine BUY/SELL action",
          build_plan_view({"trade_plan": {**wait_plan, "action": "SELL", "status": "ready_for_manual_review"}})["executable"] is True
          and build_plan_view({"trade_plan": {k: v for k, v in wait_plan.items() if k != "action"}})["executable"] is False)

    # 4. answer grounding audit
    context = {"x": {"stop": 4173.348, "rr": 1.14}}
    good = audit_answer("SL 4173.35 dan RR 1.14", context)
    fake = audit_answer("SL 4173.35 dan RR 3.77", context)
    check("audit accepts rounded numbers", good["ungrounded"] == [])
    check("audit flags invented number", fake["ungrounded"] == [3.77], str(fake))

    return out


def main() -> int:
    results = run_checks()
    failed = 0
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))
        failed += 0 if ok else 1
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
