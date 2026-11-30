"""Desk router + token budget tests. Offline: no MT5, no API keys."""
import asyncio
import json
from datetime import datetime, timezone

from test_ai_candle_evidence import FORMING_MARK, FakeProvider, TIMEFRAMES
from app.services.ai.base import AIResponse
from app.services.ai.chat_context import select_chat_context
from app.services.ai.desk import (
    build_desk_brief,
    chat_context_max_chars,
    collapse_patterns,
    context_size,
    dumps,
    killzone,
    pattern_family,
    shrink_to_budget,
)

from app.services.ai.prompt import build_analysis_prompt
from app.services.ai.reasoning import AIReasoningService
from app.services.analysis.pipeline import analyze_symbol


def _ai_context():
    r = asyncio.run(analyze_symbol("XAUUSDm", FakeProvider(), ai_service=None, run_ai=False))
    return r.ai_context


def test_alias_collapse_one_evidence_per_family():
    out = collapse_patterns(
        [
            {"name": "pin_bar", "direction": "bullish", "strength": "moderate", "reasons": ["a"], "confirmation": "x"},
            {"name": "hammer", "direction": "bullish", "strength": "weak", "reasons": ["b"], "confirmation": "y"},
            {"name": "engulfing", "direction": "bullish", "strength": "strong", "reasons": ["c"], "confirmation": "z"},
            {"name": "bullish_engulfing", "direction": "bullish", "strength": "moderate", "reasons": ["d"], "confirmation": "w"},
        ]
    )
    fams = {(c["family"], c["dir"]): c for c in out}
    assert len(out) == 2
    assert set(fams[("rejection", "bullish")]["names"]) == {"pin_bar", "hammer"}
    assert fams[("rejection", "bullish")]["strength"] == "moderate"
    assert fams[("displacement", "bullish")]["strength"] == "strong"


def test_families():
    assert pattern_family("morning_doji_star") == "reversal_multi"
    assert pattern_family("dragonfly_doji") == "rejection"
    assert pattern_family("long_legged_doji") == "indecision"
    assert pattern_family("inverted_hammer") == "rejection"
    assert pattern_family("three_black_crows") == "continuation_multi"
    assert pattern_family("matching_low") == "equal_level"


def test_killzone_dst_without_tzdata():
    # 2026-10-06 is EDT (UTC-4): 13:00Z -> 09:00 NY -> NY AM
    assert killzone("2026-10-06T13:00:00+00:00")["active"] == "NY AM"
    # 2026-01-15 is EST (UTC-5): 13:00Z -> 08:00 NY -> before NY AM
    assert killzone("2026-01-15T13:00:00+00:00")["active"] is None
    assert killzone("2026-01-15T07:30:00+00:00")["active"] == "London Open"


def test_desk_brief_routes_pin_bar_and_stays_closed_only():
    brief = build_desk_brief(_ai_context())
    assert brief["reads"], "pin bar fixture must produce reads"
    block = brief["reads"][0]
    assert block["candle"] and len(block["candle"]) == 5
    rej = [p for p in block["patterns"] if p["family"] == "rejection"][0]
    assert rej["dir"] == "bullish"
    assert set(rej["names"]) >= {"pin_bar", "hammer"}  # merged, one evidence
    assert rej["route"]["desk"] and rej["route"]["needs"]
    assert len({b["tf"] for b in brief["reads"]}) == len(brief["reads"])
    assert str(FORMING_MARK) not in dumps(brief)
    assert brief["entry_gate"]["can_enter_now"] in (True, False)
    assert "SNR" in brief["desks"]


def test_chat_context_fits_budget_and_is_much_smaller_than_full():
    full = _ai_context()
    full_size = context_size(full)
    for q in (
        "coba analisis dan kasih gw setup buat entry",
        "yakin ngga sell",
        "Why bearish?",
        "berapa risk amount?",
    ):
        ctx = select_chat_context(full, q)
        size = context_size(shrink_to_budget(ctx, chat_context_max_chars()))
        assert size <= chat_context_max_chars(), (q, size)
        assert size < full_size / 3
        for key in ("symbol", "trade_plan", "desk"):
            assert key in ctx


def test_analysis_prompt_is_routed_and_compact():
    full = _ai_context()
    prompt = build_analysis_prompt(full)
    assert "STRUCTURED MARKET CONTEXT" in prompt
    assert "DESK BRIEF" in prompt
    # forming candle may only appear inside trade_plan's live-check text
    body = prompt.split("STRUCTURED MARKET CONTEXT\n", 1)[1]
    ctx = json.loads(body)
    ctx["trade_plan"].pop("reasons", None)
    ctx["trade_plan"].pop("warnings", None)
    assert str(FORMING_MARK) not in dumps(ctx)
    assert "live_check_note" in body
    # old monolithic prompt + full context was ~55k chars here
    assert len(prompt) < 22000
    minimal = build_analysis_prompt(full, minimal=True)
    assert len(minimal) < len(prompt) * 0.8


class Provider413:
    """First call -> 413 (like Groq), second call succeeds."""

    class E(Exception):
        status_code = 413

    def __init__(self):
        self.calls = []

    async def analyze(self, payload):
        self.calls.append(payload)
        if len(self.calls) == 1:
            raise self.E("too large")
        return AIResponse(provider="mock", model="m", analysis="ok")


def test_chat_retries_smaller_after_413():
    full = _ai_context()
    ctx = select_chat_context(full, "kasih setup entry")
    p = Provider413()
    resp = asyncio.run(AIReasoningService(p).chat(ctx, "kasih setup entry"))
    assert resp.analysis == "ok" and len(p.calls) == 2
    assert len(p.calls[1]["analysis_prompt"]) < len(p.calls[0]["analysis_prompt"])


def test_chat_system_instruction_has_no_fixed_template():
    from app.services.ai.reasoning import CHAT_SYSTEM_INSTRUCTION as S

    assert "Belum ada entry saat ini" not in S
    assert "can_enter_now" in S and "desk.plan" in S


def _setup_ctx():
    return {
        "key_levels": {
            "current_price": 100.0,
            "supports": [{"price": 98.5}, {"price": 95.0}, {"price": 90.0}],
            "resistances": [{"price": 99.4}, {"price": 105.0}],
        },
        "scenarios": {
            "current_price": 100.0,
            "intraday_scenarios": [
                {"name": "bearish_continuation", "direction": "bearish",
                 "trigger_reference": 99.0, "invalidation_reference": 104.0,
                 "conviction": "low", "trigger_confirmed": False},
                {"name": "bullish_reversal", "direction": "bullish",
                 "trigger_reference": 99.0, "invalidation_reference": 98.0,
                 "conviction": "low", "trigger_confirmed": False},
            ],
        },
    }


WAIT_PLAN = {
    "scenario_name": "bearish_continuation", "direction": "bearish", "status": "rr_below_minimum",
    "action": "WAIT", "entry_price": 99.0, "stop_price": 104.0, "target_price": 95.0,
    "rr_ratio": 0.8, "rr_net": None, "minimum_rr": 2.0, "price_digits": 3,
    "warnings": ["RR 0.80 is below the minimum 2.00; no executable setup"],
}
SELL_PLAN = {
    "scenario_name": "bearish_continuation", "direction": "bearish", "status": "ready_for_manual_review",
    "action": "SELL", "entry_price": 99.0, "stop_price": 100.0, "target_price": 96.5,
    "rr_ratio": 2.5, "rr_net": 2.38, "minimum_rr": 2.0, "price_digits": 3,
}


def _plan_ctx(plan, scenarios=None):
    ctx = _setup_ctx()
    ctx["trade_plan"] = dict(plan)
    if scenarios is not None:
        ctx["scenarios"]["intraday_scenarios"] = scenarios
    return ctx


def test_desk_plan_is_the_trade_plan_verbatim():
    from app.services.ai.desk import build_plan_view

    for plan in (WAIT_PLAN, SELL_PLAN):
        view = build_plan_view({"trade_plan": plan})
        for key in ("entry_price", "stop_price", "target_price", "rr_ratio", "rr_net",
                    "minimum_rr", "action", "status", "scenario_name"):
            assert view[key] == plan.get(key), key
    assert build_plan_view({"trade_plan": SELL_PLAN})["executable"] is True
    assert build_plan_view({"trade_plan": WAIT_PLAN})["executable"] is False


def test_wait_plan_is_never_executable_and_missing_levels_are_named():
    from app.services.ai.desk import build_plan_view

    view = build_plan_view({"trade_plan": {"status": "confirmed_needs_stop", "action": "WAIT", "entry_price": 101.0}})
    assert view["executable"] is False
    assert view["missing"] == ["stop loss", "take profit", "risk/reward"]
    empty = build_plan_view({})
    assert empty["executable"] is False and "entry" in empty["missing"]
    # complete levels but no engine action: still not executable (never inferred)
    no_action = {k: v for k, v in SELL_PLAN.items() if k != "action"}
    assert build_plan_view({"trade_plan": no_action})["executable"] is False


def test_desk_computes_no_levels_of_its_own():
    import app.services.ai.desk as desk

    brief = build_desk_brief(_plan_ctx(WAIT_PLAN))
    assert "setups" not in brief
    text = dumps(brief)
    for forbidden in ('"raw_stop"', '"stop_src"', '"stop_note"', '"now"', '"ref"', '"reward"', '"stop_atr"'):
        assert forbidden not in text, forbidden
    plan = brief["plan"]
    assert (plan["entry_price"], plan["stop_price"], plan["target_price"], plan["rr_ratio"]) == (99.0, 104.0, 95.0, 0.8)
    level_keys = {"entry", "stop", "target", "rr", "entry_price", "stop_price", "target_price", "rr_ratio"}
    for ref in brief["scenario_references"]:
        assert not (set(ref) & level_keys), ref
    for gone in ("build_setups", "_plan_view", "check_view", "_order_type", "_work_atr",
                 "MIN_STOP_ATR", "STOP_BUFFER_ATR", "FALLBACK_STOP_ATR", "TARGET_MIN_ATR"):
        assert not hasattr(desk, gone), gone


def test_scenario_references_are_engine_values_only():
    from app.services.ai.desk import build_scenario_references

    sc = [{"name": "bearish_continuation", "direction": "bearish", "trigger_reference": 1.0964049999999999,
           "invalidation_reference": 1.09683, "conviction": "low", "trigger_confirmed": False,
           "trigger_distance_atr": 0.4},
          {"name": "bullish_reversal", "direction": "bullish", "trigger_reference": 1.09609,
           "invalidation_reference": None, "conviction": "low", "trigger_confirmed": False}]
    ctx = _plan_ctx({**SELL_PLAN, "price_digits": 5}, sc)
    refs = {r["scenario"]: r for r in build_scenario_references(ctx)}
    bear, bull = refs["bearish_continuation"], refs["bullish_reversal"]
    assert bear["trigger_reference"] == round(1.0964049999999999, 5) and bear["invalidation_reference"] == 1.09683
    assert bear["is_trade_plan_scenario"] is True and bear["place_order_now"] is False
    assert "1.0964" in bear["confirm_rule"] and "1.096404999" not in bear["confirm_rule"]
    assert bull["invalidation_reference"] is None and "belum memberi level invalidasi" in bull["invalidation_note"]
    assert list(refs)[0] == "bearish_continuation"  # the Trade Plan's scenario is listed first


def test_entry_gate_and_plan_view_always_agree():
    for plan, expected in ((WAIT_PLAN, False), (SELL_PLAN, True)):
        brief = build_desk_brief(_plan_ctx(plan))
        assert brief["entry_gate"]["can_enter_now"] is expected
        assert brief["plan"]["executable"] is expected


def _xau_ctx(price=4133.945, resistances=(4134.379, 4138.864, 4145.0)):
    """The exact shape of the case that produced a bogus 20R setup."""
    return {
        "key_levels": {
            "current_price": price,
            "supports": [{"price": 4131.238}, {"price": 4125.104}, {"price": 4120.0}],
            "resistances": [{"price": r} for r in resistances],
        },
        "scenarios": {
            "current_price": price,
            "intraday_scenarios": [
                {"name": "bearish_continuation", "direction": "bearish",
                 "trigger_reference": 4131.238, "invalidation_reference": 4134.379,
                 "atr_reference": 2.0, "conviction": "medium",
                 "trigger_confirmed": False},
            ],
        },
    }


def test_pattern_relevance_far_pattern_is_not_evidence():
    from app.services.ai.desk import build_scenario_references, pattern_relevance

    candle = {"open": 4132, "high": 4133, "low": 4130, "close": 4131}
    far = pattern_relevance({"at": "resistance", "price": 4170.0}, candle, 4133.945, 2.0)
    assert far[0] == "far"
    near = pattern_relevance({"at": "support", "price": 4133.0}, candle, 4133.945, 2.0)
    assert near[0] == "near"

    reads = [{"tf": "H4", "rel": "far", "patterns": [
        {"dir": "bearish", "family": "rejection", "names": ["tweezer_top"]}]}]
    ref = build_scenario_references(_xau_ctx(), reads)[0]
    assert "patterns_for" not in ref             # far pattern never supports a scenario


def test_brief_has_snapshot_and_mode_labelled_blockers():
    ctx = _xau_ctx()
    ctx["scenarios"]["scalp_scenarios"] = [
        {"name": "scalp_bearish", "direction": "bearish", "trigger_reference": 4132.409,
         "invalidation_reference": 4134.9, "trigger_confirmed": False,
         "breakout_status": "awaiting"}]
    ctx["generated_at_utc"] = "2026-10-09T06:00:00+00:00"
    ctx["multi_timeframe"] = {"M15": {"atr14": 2.0, "candles": [], "patterns": []}}
    brief = build_desk_brief(ctx)
    assert brief["snapshot"]["price"] == 4133.945
    assert brief["snapshot"]["time_utc"] == "2026-10-09T06:00:00+00:00"
    joined = " ".join(brief["entry_gate"]["blockers"])
    assert "[scalp]" in joined and "[intraday]" in joined   # triggers never mixed
    assert {r["mode"] for r in brief["scenario_references"]} == {"intraday", "scalp"}


def test_setup_patterns_only_support_same_direction():
    from app.services.ai.desk import build_scenario_references

    reads = [{"tf": "H1", "patterns": [
        {"dir": "bearish", "family": "displacement", "names": ["bearish_engulfing"]},
        {"dir": "bullish", "family": "reversal_multi", "names": ["morning_star"]},
        {"dir": "neutral", "family": "indecision", "names": ["doji"]},
    ]}]
    reads = [{**r, "rel": "near"} for r in reads]
    by = {r["dir"]: r for r in build_scenario_references(_setup_ctx(), reads)}
    assert by["bearish"]["patterns_for"] == ["H1 displacement [bearish_engulfing]"]
    assert by["bearish"]["patterns_against"] == ["H1 reversal_multi [morning_star]"]
    assert by["bullish"]["patterns_for"] == ["H1 reversal_multi [morning_star]"]
    assert "doji" not in dumps(by)


def test_ict_discount_favors_buy_and_killzone_flag():
    from app.services.ai.desk import premium_discount

    sw = [{"type": "swing_low", "price": 90.0}, {"type": "swing_high", "price": 110.0}]
    assert premium_discount(sw, 95.0)["favors"] == "buy"
    assert premium_discount(sw, 105.0)["favors"] == "sell"
    assert premium_discount(sw, 100.0)["favors"] == "netral"
    assert premium_discount(sw, 115.0)["state"] == "outside_range"
    assert premium_discount(sw, 115.0)["favors"] == "netral"
    # 22:00 NY is not a killzone
    kz = killzone("2026-10-07T02:00:00+00:00")  # EDT -> 22:00 NY
    assert kz["ny_time"] == "22:00" and kz["in_killzone"] is False


def test_chat_instruction_matches_frontend_renderer():
    from app.services.ai.reasoning import CHAT_SYSTEM_INSTRUCTION as S

    for needle in ("DILARANG: tabel", "JANGAN menghitung ulang", "desk.plan", "JANGAN membuat level sendiri",
                   "discount mendukung BUY", "in_killzone", "jangan \"pip\""):
        assert needle in S, needle


if __name__ == "__main__":
    full = _ai_context()
    ctx = select_chat_context(full, "coba analisis dan kasih gw setup buat entry")
    print("full ai_context chars:", context_size(full))
    print("chat context chars   :", context_size(ctx))
    print(json.dumps(ctx["desk"], indent=1, ensure_ascii=False)[:3800])


def test_unconfirmed_setup_is_reference_only_not_an_order_instruction():
    from app.services.ai.desk import build_scenario_references

    ref = next(r for r in build_scenario_references(_setup_ctx()) if r["dir"] == "bullish")
    assert ref["confirmed"] is False
    assert ref["place_order_now"] is False
    assert ref["confirm_rule"].startswith("harga menyentuh/menembus 99.0")


def test_prompts_take_numbers_only_from_the_deterministic_plan():
    from app.services.ai import prompt as P
    from app.services.ai.reasoning import CHAT_SYSTEM_INSTRUCTION as S

    rules = " ".join(P._DESK_RULES.split())
    assert "the only source of entry/SL/TP/RR/action" in rules
    assert "desk.setups" not in S and "desk.setups" not in P._DESK_RULES
    assert "WAIT means WAIT" in P._DESK_RULES
    assert "JANGAN membuat level sendiri" in S and "belum tersedia" in S


def test_instructions_prevent_stale_trigger_order_after_confirmation():
    from app.services.ai.reasoning import CHAT_SYSTEM_INSTRUCTION as S

    assert "BUKAN instruksi untuk memasang pending order" in S
    assert "jangan rekomendasikan order lama di level trigger" in S
    assert "jangan menyebut jarak ke trigger berdasarkan candle close" in S
