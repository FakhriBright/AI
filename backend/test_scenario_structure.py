"""Stage 1 regression tests: structural invalidation + scale-aware zone/level matching.

Fixed fixtures only (no market data, no network, no LLM).
Run inside the backend container:  python test_scenario_structure.py
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.analysis.confirmation import confirm_scenario
from app.services.analysis.levels import (
    KeyLevels,
    LevelZone,
    build_key_levels,
    price_tolerance,
)
from app.services.analysis.pipeline import _build_stop_plan
from app.services.analysis.scenario import _zone_at_level, build_scenarios
from app.services.analysis.trade_plan import build_trade_plan

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def zone(price, kind, low=None, high=None, fresh=False):
    return LevelZone(price=price, low=price if low is None else low, high=price if high is None else high,
                     level_type=kind, timeframes=["M15"], touches=1, is_fresh=fresh)


def ctx(price, entry_trend="bullish", htf_trend="bullish", atr=None):
    tf = lambda trend: SimpleNamespace(trend=trend, atr14=atr, price=price, evidence_candles=[], swings=[])
    return SimpleNamespace(symbol="TEST", timeframes={"M15": tf(entry_trend), "H4": tf(htf_trend), "M5": tf(entry_trend)})


def bias(entry="bullish", htf="bullish"):
    g = lambda d: SimpleNamespace(direction=d)
    return SimpleNamespace(htf=g(htf), intraday=g(htf), entry=g(entry), conflicts=[])


def scenario(analysis, name_prefix):
    return next(s for s in analysis.scenarios if s.name.startswith(name_prefix))


# ---------------------------------------------------------------- Issue E: level tolerance
def test_price_tolerance_is_scale_aware():
    check("EURUSD ~1.09: tolerance ~0.0002 (previous FX value preserved)", abs(price_tolerance(1.09) - 0.000218) < 1e-9, price_tolerance(1.09))
    check("XAUUSDm ~3575: tolerance 0.715 (was 0.20 = 0.6 bp)", abs(price_tolerance(3575.0) - 0.715) < 1e-9, price_tolerance(3575.0))
    check("USDJPY ~150: tolerance 0.03 (was 0.20 = 13 bp)", abs(price_tolerance(150.0) - 0.03) < 1e-12, price_tolerance(150.0))
    check("tolerance scales linearly with price (no step at 10)",
          abs(price_tolerance(9.99) / 9.99 - price_tolerance(10.01) / 10.01) < 1e-15)


def _levels_context(price, lows, highs):
    t0 = datetime(2026, 11, 2, tzinfo=timezone.utc)
    sw = [SimpleNamespace(price=p, type="swing_low", time_utc=t0 + timedelta(hours=i)) for i, p in enumerate(lows)]
    sw += [SimpleNamespace(price=p, type="swing_high", time_utc=t0 + timedelta(hours=10 + i)) for i, p in enumerate(highs)]
    tf = SimpleNamespace(price=price, swings=sw, evidence_candles=[])
    return SimpleNamespace(symbol="TEST", timeframes={"M1": tf})


def test_level_clustering_same_relative_structure_any_scale():
    # two swing lows 1.4 bp apart (merge) and one 8 bp away (separate), at three price scales
    for name, scale in (("XAUUSDm", 3575.0), ("EURUSD", 1.09), ("USDJPY", 150.0)):
        lows = [scale * 0.990, scale * 0.990 * (1 + 0.00014), scale * 0.990 * (1 - 0.0008)]
        lv = build_key_levels(_levels_context(scale, lows, [scale * 1.01]))
        check(f"{name}: 1.4 bp apart -> one support zone, 8 bp apart -> separate (2 zones)", len(lv.supports) == 2, [(z.low, z.high) for z in lv.supports])
    lv = build_key_levels(_levels_context(3575.0, [3570.0, 3570.5], [3580.0]))
    check("XAUUSDm: swing lows 0.5 apart now one zone (old fixed 0.20 split them)",
          len(lv.supports) == 1 and (lv.supports[0].low, lv.supports[0].high) == (3570.0, 3570.5), lv.supports)
    lv = build_key_levels(_levels_context(3575.0, [3570.0, 3572.0], [3580.0]))
    check("XAUUSDm: swing lows 2.0 apart stay separate", len(lv.supports) == 2)


# ---------------------------------------------------------------- Issue B: zone matching
def test_zone_matching_uses_bounds_not_absolute_price():
    support = zone(3570.25, "support", 3570.0, 3570.5)
    demand = zone(3569.55, "demand", 3568.9, 3570.2, fresh=True)  # mid 0.7 away: old abs<0.001 never matched
    check("XAUUSDm: demand overlapping the support zone matches", _zone_at_level([demand], support, "demand", 3575.0) is demand)
    far = zone(3560.5, "demand", 3560.0, 3561.0, fresh=True)
    check("XAUUSDm: demand far below support does not match", _zone_at_level([far], support, "demand", 3575.0) is None)
    near = zone(3569.9, "demand", 3569.0, 3569.6)  # 0.4 below support low, within 0.71 tolerance
    check("XAUUSDm: demand within the scale tolerance of the support matches", _zone_at_level([near], support, "demand", 3575.0) is near)
    s_fx = zone(1.09025, "support", 1.09020, 1.09030)
    d_fx = zone(1.09015, "demand", 1.09005, 1.09022)
    check("EURUSD: same geometry at FX scale matches", _zone_at_level([d_fx], s_fx, "demand", 1.0915) is d_fx)
    d_fx_far = zone(1.08900, "demand", 1.08890, 1.08910)
    check("EURUSD: distant demand does not match", _zone_at_level([d_fx_far], s_fx, "demand", 1.0915) is None)


def test_zone_label_alone_is_not_enough():
    support = zone(100.0, "support", 99.8, 100.2)
    check("zone with a supply label in the demand list is rejected",
          _zone_at_level([zone(100.0, "supply", 99.9, 100.1)], support, "demand", 101.0) is None)
    check("degenerate zone (low == high) is rejected",
          _zone_at_level([zone(100.0, "demand", 100.0, 100.0)], support, "demand", 101.0) is None)
    check("demand zone price already broke below is rejected (contradictory location)",
          _zone_at_level([zone(100.0, "demand", 99.9, 100.1)], support, "demand", 99.5) is None)
    check("supply zone price already broke above is rejected",
          _zone_at_level([zone(100.0, "supply", 99.9, 100.1)], support, "supply", 100.5) is None)


# ---------------------------------------------------------------- Issue C: zone semantics
def test_bullish_reversal_uses_demand_at_support():
    support = zone(99.0, "support", 98.8, 99.2)
    base = KeyLevels(symbol="T", current_price=100.0, supports=[support], resistances=[zone(102.0, "resistance")])
    with_demand = KeyLevels(**{**base.__dict__, "demand_zones": [zone(98.9, "demand", 98.6, 99.1, fresh=True)]})
    with_supply_only = KeyLevels(**{**base.__dict__, "supply_zones": [zone(102.0, "supply", 101.8, 102.2, fresh=True)]})
    a = scenario(build_scenarios(ctx(100.0), bias(), base), "bullish_reversal").confluence_score
    b = scenario(build_scenarios(ctx(100.0), bias(), with_demand), "bullish_reversal").confluence_score
    c = scenario(build_scenarios(ctx(100.0), bias(), with_supply_only), "bullish_reversal").confluence_score
    check("bullish reversal: fresh demand at support adds the zone evidence (+10)", b == a + 10, (a, b))
    check("bullish reversal: a fresh SUPPLY zone at resistance is not bullish evidence", c == a, (a, c))


def test_bearish_continuation_uses_supply_and_records_opposing_demand():
    support, resistance = zone(99.0, "support", 98.8, 99.2), zone(102.0, "resistance", 101.9, 102.1)
    base = KeyLevels(symbol="T", current_price=100.0, supports=[support], resistances=[resistance])
    with_supply = KeyLevels(**{**base.__dict__, "supply_zones": [zone(102.1, "supply", 101.95, 102.4, fresh=True)]})
    with_demand = KeyLevels(**{**base.__dict__, "demand_zones": [zone(98.9, "demand", 98.6, 99.1, fresh=True)]})
    b0 = scenario(build_scenarios(ctx(100.0, "bearish", "bearish"), bias("bearish", "bearish"), base), "bearish_continuation")
    b1 = scenario(build_scenarios(ctx(100.0, "bearish", "bearish"), bias("bearish", "bearish"), with_supply), "bearish_continuation")
    b2 = scenario(build_scenarios(ctx(100.0, "bearish", "bearish"), bias("bearish", "bearish"), with_demand), "bearish_continuation")
    check("bearish continuation: fresh supply at resistance adds the zone evidence (+10)", b1.confluence_score == b0.confluence_score + 10, (b0.confluence_score, b1.confluence_score))
    check("bearish continuation: fresh demand at the support is NOT a bonus (contradictory)", b2.confluence_score == b0.confluence_score, (b0.confluence_score, b2.confluence_score))
    check("-> the opposing demand is recorded in the rationale", "fresh_demand_at_support_opposes_breakdown" in b2.rationale, b2.rationale)


def test_missing_zones_give_no_zone_evidence():
    lv = KeyLevels(symbol="T", current_price=100.0, supports=[zone(99.0, "support")], resistances=[zone(102.0, "resistance")])
    a = build_scenarios(ctx(100.0), bias(), lv)
    check("no demand/supply zones: scenarios still built, no zone bonus, no crash", scenario(a, "bullish_reversal").confluence_score >= 0)


# ---------------------------------------------------------------- Issue D: bullish structural stop
def test_bullish_reversal_invalidation_is_structural():
    support = zone(99.0, "support", 98.7, 99.3)
    lv = KeyLevels(symbol="T", current_price=100.0, supports=[support], resistances=[zone(102.0, "resistance")])
    sc = scenario(build_scenarios(ctx(100.0, atr=5.0), bias(), lv), "bullish_reversal")
    check("invalidation = lowest swing low of the support cluster (no ATR buffer)", sc.invalidation_reference == 98.7, sc.invalidation_reference)
    check("invalidation below the trigger (correct side for BUY)", sc.invalidation_reference < sc.trigger_reference)
    check("invalidation text names the structure", sc.invalidation == "close_below_support_structure_98.7", sc.invalidation)
    lv_d = KeyLevels(**{**lv.__dict__, "demand_zones": [zone(98.8, "demand", 98.4, 99.0)]})
    sc = scenario(build_scenarios(ctx(100.0, atr=5.0), bias(), lv_d), "bullish_reversal")
    check("a demand zone forming the same support extends the structure to its low", sc.invalidation_reference == 98.4, sc.invalidation_reference)
    sc = scenario(build_scenarios(ctx(100.0, atr=None), bias(), lv), "bullish_reversal")
    check("independent of ATR availability", sc.invalidation_reference == 98.7)
    none = KeyLevels(symbol="T", current_price=100.0, supports=[], resistances=[zone(102.0, "resistance")])
    sc = scenario(build_scenarios(ctx(100.0), bias(), none), "bullish_reversal")
    check("no support structure -> no invalidation reference (nothing fabricated)", sc.invalidation_reference is None and sc.trigger_reference is None)


def test_bullish_stop_direction_and_wait_states():
    support = zone(99.0, "support", 98.7, 99.3)
    lv = KeyLevels(symbol="T", current_price=100.0, supports=[support], resistances=[zone(102.0, "resistance")])
    sc = scenario(build_scenarios(ctx(100.0), bias(), lv), "bullish_reversal")
    conf = confirm_scenario(None, sc, latest_open=99.6, latest_high=99.9, latest_low=98.95, latest_close=99.6)
    stop, err = _build_stop_plan(conf, sc)
    check("touch + close back above support -> stop at the structural low, below entry",
          conf.confirmed and stop is not None and stop.stop_price == 98.7 and stop.stop_price < stop.entry_price, (conf, stop, err))
    plan = build_trade_plan("T", sc, conf, stop_plan=stop, levels=lv)
    check("plan keeps a non-READY status without risk data (not forced)", plan.status == "confirmed_needs_risk" and plan.action == "BUY", (plan.status, plan.action))
    sc.invalidation_reference = 100.5  # wrong side for a BUY
    conf = confirm_scenario(None, sc, latest_open=99.6, latest_high=99.9, latest_low=98.95, latest_close=99.6)
    check("wrong-side reference -> confirmation derives no stop (not repaired with the candle low)", conf.confirmed and conf.stop_price is None)
    stop, err = _build_stop_plan(conf, sc)
    check("wrong-side reference -> no stop, reason given", stop is None and "below entry" in (err or ""), err)
    sc.invalidation_reference = None
    conf = confirm_scenario(None, sc, latest_open=99.6, latest_high=99.9, latest_low=98.95, latest_close=99.6)
    stop, err = _build_stop_plan(conf, sc)
    plan = build_trade_plan("T", sc, conf, stop_plan=stop, stop_error=err, levels=lv)
    check("unavailable reference -> confirmed_needs_stop, action WAIT", plan.status == "confirmed_needs_stop" and plan.action == "WAIT", plan.status)


def test_rejection_wick_below_structure_becomes_the_stop():
    support = zone(99.0, "support", 98.7, 99.3)
    lv = KeyLevels(symbol="T", current_price=100.0, supports=[support], resistances=[zone(102.0, "resistance")])
    sc = scenario(build_scenarios(ctx(100.0), bias(), lv), "bullish_reversal")
    conf = confirm_scenario(None, sc, latest_open=99.2, latest_high=99.8, latest_low=98.4, latest_close=99.5)
    stop, err = _build_stop_plan(conf, sc)
    check("wick swept below the structural low (98.4 < 98.7) -> stop at the rejection low",
          stop is not None and stop.stop_price == 98.4 and any("rejection low" in r for r in conf.reasons), (stop, conf.reasons))


def test_single_swing_support_stop_is_below_entry():
    # Live case: support cluster = one swing, so structural low == trigger.
    support = zone(3652.807, "support")
    lv = KeyLevels(symbol="T", current_price=3659.0, supports=[support], resistances=[zone(3665.687, "resistance")])
    sc = scenario(build_scenarios(ctx(3659.0), bias(), lv), "bullish_reversal")
    check("single-swing support: invalidation reference = that swing low", sc.invalidation_reference == 3652.807)
    conf = confirm_scenario(None, sc, latest_open=3653.5, latest_high=3655.0, latest_low=3652.1, latest_close=3654.2)
    stop, err = _build_stop_plan(conf, sc)
    check("-> confirmed bounce stops below the rejection low, strictly below entry",
          stop is not None and stop.stop_price == 3652.1 < stop.entry_price == 3654.2, (stop, err))


def test_bearish_continuation_invalidation_is_resistance_upper_edge():
    res = zone(102.0, "resistance", 101.6, 102.4)  # cluster of swing highs 101.6..102.4, mean 102.0
    lv = KeyLevels(symbol="T", current_price=100.0, supports=[zone(99.0, "support")], resistances=[res])
    sc = scenario(build_scenarios(ctx(100.0, "bearish", "bearish"), bias("bearish", "bearish"), lv), "bearish_continuation")
    check("bearish invalidation = highest swing high of the resistance cluster (not the 102.0 mean)",
          sc.invalidation_reference == 102.4 and sc.invalidation == "close_above_resistance_structure_102.4", (sc.invalidation_reference, sc.invalidation))
    check("bearish invalidation above the trigger (correct side for SELL)", sc.invalidation_reference > sc.trigger_reference)
    none = KeyLevels(symbol="T", current_price=100.0, supports=[zone(99.0, "support")], resistances=[])
    sc = scenario(build_scenarios(ctx(100.0, "bearish", "bearish"), bias("bearish", "bearish"), none), "bearish_continuation")
    check("no resistance structure -> no bearish invalidation reference", sc.invalidation_reference is None)


# ---------------------------------------------------------------- Issue A: scalp invalidation
def test_scalp_invalidation_is_the_zone_far_edge():
    lv = KeyLevels(symbol="T", current_price=3575.0, supports=[], resistances=[],
                   demand_zones=[zone(3570.0, "demand", 3568.5, 3571.5, fresh=True)],
                   supply_zones=[zone(3582.0, "supply", 3580.5, 3583.5, fresh=True)])
    bull = scenario(build_scenarios(ctx(3575.0), bias("bullish", "bullish"), lv), "scalp_bullish")
    check("bullish scalp: trigger = demand zone, invalidation = demand LOW (below trigger)",
          (bull.trigger_reference, bull.invalidation_reference) == (3570.0, 3568.5) and bull.invalidation_reference < bull.trigger_reference,
          (bull.trigger_reference, bull.invalidation_reference))
    bear = scenario(build_scenarios(ctx(3575.0, "bearish", "bearish"), bias("bearish", "bearish"), lv), "scalp_bearish")
    check("bearish scalp: trigger = supply zone, invalidation = supply HIGH (above trigger)",
          (bear.trigger_reference, bear.invalidation_reference) == (3582.0, 3583.5) and bear.invalidation_reference > bear.trigger_reference,
          (bear.trigger_reference, bear.invalidation_reference))
    check("invalidation distance is reported", bull.invalidation_distance == 6.5 and bear.invalidation_distance == 8.5)


def test_scalp_skips_broken_zones_and_keeps_wait_without_structure():
    lv = KeyLevels(symbol="T", current_price=3575.0, supports=[], resistances=[],
                   demand_zones=[zone(3577.0, "demand", 3576.0, 3578.0), zone(3566.0, "demand", 3565.0, 3567.0)])
    bull = scenario(build_scenarios(ctx(3575.0), bias("bullish", "bullish"), lv), "scalp_bullish")
    check("demand zone price already broke below is skipped; next valid zone used",
          (bull.trigger_reference, bull.invalidation_reference) == (3566.0, 3565.0), (bull.trigger_reference, bull.invalidation_reference))
    lv = KeyLevels(symbol="T", current_price=3575.0, supports=[], resistances=[],
                   demand_zones=[zone(3577.0, "demand", 3576.0, 3578.0)])
    bull = scenario(build_scenarios(ctx(3575.0), bias("bullish", "bullish"), lv), "scalp_bullish")
    check("no valid zone -> no trigger, no invalidation (nothing fabricated)", bull.trigger_reference is None and bull.invalidation_reference is None)
    conf = confirm_scenario(None, bull, latest_open=3575, latest_high=3576, latest_low=3574, latest_close=3575.5)
    stop, err = _build_stop_plan(conf, bull)
    plan = build_trade_plan("T", bull, conf, stop_plan=stop, stop_error=err)
    check("-> plan stays WAITING / action WAIT", plan.status == "waiting" and plan.action == "WAIT", plan.status)


def test_scalp_confirmed_bounce_gets_structural_stop():
    lv = KeyLevels(symbol="T", current_price=3575.0, supports=[], resistances=[],
                   demand_zones=[zone(3570.0, "demand", 3568.5, 3571.5)])
    bull = scenario(build_scenarios(ctx(3575.0), bias("bullish", "bullish"), lv), "scalp_bullish")
    conf = confirm_scenario(None, bull, latest_open=3571.0, latest_high=3572.0, latest_low=3569.4, latest_close=3571.2)
    stop, err = _build_stop_plan(conf, bull)
    check("confirmed bullish bounce -> stop at the demand low, below entry",
          stop is not None and stop.stop_price == 3568.5 and stop.stop_price < stop.entry_price == 3571.2, (stop, err))
    lv_b = KeyLevels(symbol="T", current_price=3575.0, supports=[], resistances=[],
                     supply_zones=[zone(3578.0, "supply", 3576.5, 3579.5)])
    bear = scenario(build_scenarios(ctx(3575.0, "bearish", "bearish"), bias("bearish", "bearish"), lv_b), "scalp_bearish")
    conf = confirm_scenario(None, bear, latest_open=3578.5, latest_high=3579.0, latest_low=3577.2, latest_close=3577.4)
    stop, err = _build_stop_plan(conf, bear)
    check("confirmed bearish trigger -> stop at the supply high, above entry",
          stop is not None and stop.stop_price == 3579.5 and stop.stop_price > stop.entry_price, (stop, err))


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
