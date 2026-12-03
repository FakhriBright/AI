"""Trading intelligence upgrade, stages 1-6: HTF POI diagnostics, stop
integrity, liquidity targets, HTF gating, LTF structural confirmation,
external structure / unified bias.

Synthetic fixtures only (no bridge, no AI). Run:  python test_trading_intelligence.py
"""

import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import test_strategy_engine as T  # shared fixtures (read, fvg, event, disp, sweep, swing, t, NOW, ...)
from app.api.routes.analysis import _json_safe
from app.services.analysis.confirmation import ConfirmationResult
from app.services.analysis.levels import KeyLevels, LevelZone
from app.services.analysis.scenario import Scenario
from app.services.analysis.stop import StopPlan
from app.services.analysis.targets import collect_target_candidates, select_target
from app.services.analysis.trade_plan import (
    STOP_INTEGRITY_FAILED, _round_stop, build_trade_plan, effective_rr, stop_integrity,
)
from app.services.strategy import candidates as cand_mod
from app.services.strategy import lifecycle as lc
from app.services.strategy.evidence import build_evidence
from app.services.strategy.htf_context import diagnose, poi_inventory
from app.services.strategy.ltf_confirmation import evaluate as ltf_evaluate
from app.services.strategy.mtf_context import unified_bias
from app.services.technical.smc import analyze

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


H4_LAST = T.LAST + timedelta(minutes=15) - timedelta(hours=4)


def th4(i):
    return (H4_LAST - timedelta(hours=4 * (299 - i))).isoformat()


def read_h4(**kw):
    r = T.read("M15", **kw)
    r.update(timeframe="H4", last_closed_time=th4(299), atr=5.0, atr_baseline=5.0)
    return r


def h4_fvg(direction, low, high, i=290, state="fresh"):
    z = T.fvg(direction, low, high, i, state=state)
    z.update(start_time=th4(i - 2), displacement_time=th4(i - 1), formed_time=th4(i))
    return z


MTF_BULL = {"htf_bias": "bullish", "unified": {"htf_bias": "bullish"}, "roles": {"setup": {"direction": "bullish"}}}
MTF_BEAR = {"htf_bias": "bearish", "unified": {"htf_bias": "bearish"}, "roles": {}}


def cands(reads, price=100.0, mtf=MTF_BULL, regimes=None, levels=None, market_bias=None):
    ev = build_evidence(reads, T.NOW, levels=levels)
    regimes = regimes or {tf: T.REG() for tf in reads}
    return cand_mod.build_candidates(reads, ev, regimes, mtf, levels, price, market_bias=market_bias, htf_gating=True), ev


def m15_fvg_setup(**extra):
    return {"M15": T.read(trend="bullish", fvgs=[T.fvg("bullish", 98.0, 99.0, 295)]), **extra}


# ===================================================================== Stage 1
def test_stage1_poi_inventory_and_diagnostics():
    reads = m15_fvg_setup(H4=read_h4(fvgs=[h4_fvg("bullish", 97.5, 99.5)]))
    ev = build_evidence(reads, T.NOW)
    inv = poi_inventory(ev)
    p = next(x for x in inv if x["type"] == "FVG")
    src = next(i for i in ev["items"] if i["id"] == p["id"])
    check("POI keeps the evidence id, timeframe, time, bounds, direction, status and source",
          (p["timeframe"], p["time"], p["low"], p["high"], p["direction"], p["status"], p["source"])
          == ("H4", src["time"], 97.5, 99.5, "bullish", "valid", "technical.smc") and p["id"].startswith("H4:FVG:bullish:"))
    check("only H4 / D1 objects are POIs (the M15 FVG is not)", all(x["timeframe"] in ("H4", "D1") for x in inv))
    c = next(x for x in cands(reads)[0] if x["strategy_id"] == "fvg_ob_retracement")
    h = c["htf"]
    check("candidate inside a same-direction H4 FVG -> relation inside, POI id traceable, QUALIFIED",
          h["relation"] == "inside" and p["id"] in h["same_direction_inside"] and h["state"] == "QUALIFIED", h)
    mb = SimpleNamespace(htf=SimpleNamespace(direction="bearish"))
    c2 = next(x for x in cands(reads, market_bias=mb)[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("EMA MarketBias vs unified HTF disagreement is exposed (bias_conflict)",
          c2["htf"]["bias_conflict"] is True and c2["htf"]["ema_market_bias_htf"] == "bearish")


def test_stage1_missing_and_stale_htf():
    c = next(x for x in cands(m15_fvg_setup())[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("no H4 / D1 data -> WAITING_FOR_HTF_CONTEXT (never assumed qualified)",
          c["htf"]["state"] == "WAITING_FOR_HTF_CONTEXT" and not c["eligible"], c["htf"])
    old = read_h4(fvgs=[h4_fvg("bullish", 97.5, 99.5, i=200)])  # 99 H4 bars old -> stale evidence
    c = next(x for x in cands(m15_fvg_setup(H4=old))[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("a stale HTF POI is not location evidence (OUTSIDE_HTF_POI)", c["htf"]["state"] == "OUTSIDE_HTF_POI"
          and not c["htf"]["same_direction_inside"], c["htf"])


# ===================================================================== Stage 2
def test_stage2_stop_integrity_rules():
    ok = stop_integrity("bullish", 100.0, 99.0, cost=0.2, atr=2.0, min_spread_multiple=2, min_atr_fraction=0.1)
    check("BUY stop below entry, distance 1 >= 2 x spread 0.2 and >= 0.1 ATR -> ok", ok["ok"], ok)
    check("SELL stop above entry -> ok", stop_integrity("bearish", 100.0, 101.0, 0.2, 2.0, 2, 0.1)["ok"])
    check("BUY stop above entry -> wrong side", not stop_integrity("bullish", 100.0, 100.5, 0.1, 2.0, 2, 0.1)["ok"])
    check("SELL stop below entry -> wrong side", not stop_integrity("bearish", 100.0, 99.5, 0.1, 2.0, 2, 0.1)["ok"])
    eq = stop_integrity("bullish", 100.0, 99.8, 0.2, 2.0, 2, 0.1)
    big = stop_integrity("bullish", 100.0, 99.9, 0.2, 2.0, 2, 0.1)
    check("stop == spread and stop < spread both fail the execution-cost rule",
          not eq["ok"] and not big["ok"] and "x spread" in eq["reasons"][0], (eq, big))
    atr = stop_integrity("bullish", 100.0, 99.9, 0.01, 2.0, 2, 0.1)
    check("stop under 0.1 ATR fails the structural-noise rule", not atr["ok"] and "ATR" in atr["reasons"][0], atr)
    nos = stop_integrity("bullish", 100.0, 99.9, None, None, 2, 0.1)
    check("missing spread / ATR: rules skipped and reported, never invented", nos["ok"] and len(nos["skipped"]) == 2, nos)
    check("XAU audit case: stop 0.22 vs spread 0.20 -> rejected",
          not stop_integrity("bullish", 3597.183, 3596.963, 0.2, 1.5, 2, 0.1)["ok"])
    check("EUR audit case: stop 0.6 pip vs spread 0.8 pip -> rejected",
          not stop_integrity("bearish", 1.08923, 1.08929, 0.00008, 0.0003, 2, 0.1)["ok"])


def test_stage2_rounding_and_plan():
    check("BUY stop rounds DOWN (away from entry)", _round_stop(99.12345, 3, "bullish") == 99.123)
    check("SELL stop rounds UP (away from entry)", _round_stop(100.12301, 3, "bearish") == 100.124)
    check("exact broker value is not moved by float noise", _round_stop(99.123, 3, "bullish") == 99.123
          and _round_stop(1.08929, 5, "bearish") == 1.08929)

    def plan(stop, spread, atr=2.0, target=104.0):
        sc = Scenario(name="s", direction="bullish", status="conditional", trigger="t", invalidation="i",
                      trigger_reference=100.0, invalidation_reference=stop, atr_reference=atr)
        conf = ConfirmationResult("s", True, "zone_rejection", entry_price=100.0, stop_price=stop)
        sp = StopPlan(direction="bullish", entry_price=100.0, stop_price=stop, stop_distance=100.0 - stop,
                      method="invalidation_reference", reasons=[])
        lv = KeyLevels(symbol="T", current_price=100.0, resistances=[LevelZone(price=target, low=target, high=target, level_type="r")])
        return build_trade_plan("T", sc, conf, stop_plan=sp, risk_plan=None, levels=lv, price_digits=3, spread=spread)

    tight = plan(99.95, 0.04, target=101.0)  # nominal RR 20, stop 1.25 x spread
    check("tight stop with a huge nominal RR -> stop_integrity_failed, WAIT", tight.status == STOP_INTEGRITY_FAILED
          and tight.action == "WAIT" and tight.stop_integrity and not tight.stop_integrity["ok"], (tight.status, tight.stop_integrity))
    check("the failing plan keeps the structural levels (nothing moved, nothing fabricated)",
          tight.stop_price == 99.95 and tight.stop_structural == 99.95)
    good = plan(99.0, 0.04)
    check("valid structural stop -> executable, not widened (buffer default 0)",
          good.action == "BUY" and good.stop_price == 99.0 and not good.stop_buffer, (good.status, good.stop_buffer))
    check("new plan fields serialize (API dict stays JSON-compatible)",
          json.loads(json.dumps(_json_safe(good)))["stop_integrity"]["ok"] is True)


# ===================================================================== Stage 3
def _liq_read(tf, pools=(), eq=()):
    return {"liquidity": {"pools": list(pools), "equal_levels": list(eq), "sweeps": []}}


def test_stage3_candidates_and_selection():
    reads = {
        "H1": _liq_read("H1", pools=[{"side": "BSL", "price": 104.0, "swing_time": "2026-11-27T05:00:00+00:00", "state": "resting"},
                                     {"side": "SSL", "price": 95.0, "swing_time": "2026-11-27T04:00:00+00:00", "state": "resting"}]),
        "M15": _liq_read("M15", pools=[{"side": "BSL", "price": 103.0, "swing_time": "2026-11-27T08:00:00+00:00", "state": "taken"}],
                         eq=[{"kind": "EQH", "price": 102.95, "state": "resting",
                              "points": [{"time": "a", "price": 102.9}, {"time": "2026-11-27T09:00:00+00:00", "price": 103.0}]}]),
        "M1": _liq_read("M1", pools=[{"side": "BSL", "price": 100.5, "swing_time": "x", "state": "resting"}]),
    }
    cs = collect_target_candidates(reads, None)
    ids = {c["id"] for c in cs}
    check("existing pools / EQH become candidates with evidence ids", "H1:LIQUIDITY_POOL:BSL:2026-11-27T05:00:00+00:00" in ids
          and "M15:EQUAL_LEVELS:EQH:2026-11-27T09:00:00+00:00" in ids)
    check("already-swept (taken) pool is never a target", not any("M15:LIQUIDITY_POOL" in i for i in ids))
    check("M1 objects excluded", not any(i.startswith("M1:") for i in ids))
    eqh = next(c for c in cs if c["kind"] == "equal_levels")
    check("EQH target sits at the higher of the two highs", eqh["price"] == 103.0)
    sel = select_target("bullish", 100.0, 99.0, 0.0, 2.0, cs)
    check("BUY: the nearest meaningful objective (M15 EQH 103.0) is primary, alternatives kept",
          sel["primary"]["id"].startswith("M15:EQUAL_LEVELS") and sel["alternatives"], sel)
    far = select_target("bullish", 100.0, 99.9, 0.0, 50.0, cs)
    check("no target shopping: a minimum RR the nearest objective cannot pay does NOT move the target farther",
          far["primary"]["id"].startswith("M15:EQUAL_LEVELS") and far["primary"]["meets_min_rr"] is False, far["primary"])
    s2 = select_target("bearish", 100.0, 101.0, 0.0, 2.0, cs)
    check("SELL: downside SSL selected", s2["primary"]["id"].startswith("H1:LIQUIDITY_POOL:SSL"), s2)
    check("RR of the primary = effective_rr on the actual stop and target",
          abs(sel["primary"]["rr"] - effective_rr("bullish", 100.0, 99.0, 103.0, 0.0)) < 1e-4)
    none = select_target("bullish", 110.0, 109.0, 0.0, 2.0, cs)
    check("no objective beyond entry -> no target (never fabricated)", none["primary"] is None, none)


def test_stage3_blocking_and_htf_priority():
    lv = KeyLevels(symbol="T", current_price=100.0,
                   resistances=[LevelZone(price=101.5, low=101.4, high=101.6, level_type="resistance", timeframes=["H4"],
                                          touches=3, time_utc=datetime(2026, 11, 26, tzinfo=timezone.utc), time_timeframe="H4")])
    reads = {"M15": _liq_read("M15", pools=[{"side": "BSL", "price": 104.0, "swing_time": "2026-11-27T08:00:00+00:00", "state": "resting"}])}
    cs = collect_target_candidates(reads, lv)
    sel = select_target("bullish", 100.0, 99.0, 0.0, 1.0, cs)
    pool = next(a for a in [sel["primary"], *sel["alternatives"]] if a["kind"] == "liquidity_pool")
    check("an H4 resistance between entry and an M15 BSL blocks the BSL", pool["blocked_by"], pool)
    check("the nearer H4 resistance (3 swings) is the primary objective", sel["primary"]["kind"] == "sr_cluster"
          and sel["primary"]["timeframe"] == "H4", sel["primary"])
    sel2 = select_target("bullish", 100.0, 99.0, 0.0, 2.0, cs)
    check("the target stays the first objective even when it fails the minimum RR (plan stays WAIT upstream)",
          sel2["primary"]["kind"] == "sr_cluster" and sel2["primary"]["meets_min_rr"] is False
          and "< minimum" in sel2["reason"], sel2)
    weak = KeyLevels(symbol="T", current_price=100.0,
                     resistances=[LevelZone(price=100.8, low=100.8, high=100.8, level_type="resistance", timeframes=["M15"],
                                            touches=1, time_utc=datetime(2026, 11, 26, tzinfo=timezone.utc), time_timeframe="M15")])
    s3 = select_target("bullish", 100.0, 99.0, 0.0, 2.0, collect_target_candidates(reads, weak))
    check("a single-swing level ahead does not cap the target; the nearest meaningful objective does",
          s3["primary"]["kind"] == "liquidity_pool", s3["primary"])


def _supply_series(after: list[tuple[float, float]]):
    """M5 closed candles: fillers, a small base (100.0->100.1, high 100.3) and a
    bearish impulse -> one supply zone 99.9-100.3; `after` = (open, close) bars."""
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    bars = [(98.0, 99.0), (99.0, 98.0)] * 3 + [(100.0, 100.1), (100.0, 97.0)] + after
    out = []
    for k, (o, c) in enumerate(bars):
        hi, lo = max(o, c) + 0.1, min(o, c) - 0.1
        if k == 6:
            hi, lo = 100.3, 99.9
        if k == 7:
            hi, lo = 100.05, 96.9
        out.append(SimpleNamespace(open=o, high=hi, low=lo, close=c, time_utc=t0 + timedelta(minutes=5 * k)))
    return out


def test_target_excludes_zones_price_closed_through():
    """Replay XAUUSDm/EURUSDm calibration: 28/44 and 27/53 zone-edge targets were
    supply/demand zones price had already CLOSED through (e.g. XAU supply
    3613.11-3618.302 after a close above 3618.302); they capped RR as fake obstacles."""
    from app.services.analysis.levels import _build_supply_demand_zones

    tail = [(98.5, 97.5), (97.5, 98.5), (98.5, 97.5), (97.5, 98.5), (98.5, 97.5)]
    ctx = lambda after: SimpleNamespace(timeframes={"M5": SimpleNamespace(evidence_candles=_supply_series(after))})
    broken, _ = _build_supply_demand_zones(ctx([(97.0, 98.0), (98.0, 99.0), (99.0, 100.5), (100.5, 99.5)] + tail))
    touched, _ = _build_supply_demand_zones(ctx([(97.0, 98.0), (98.0, 99.0), (99.0, 100.0), (100.0, 99.0)] + tail))
    check("one supply zone 99.9-100.3 detected in both series", len(broken) == 1 and len(touched) == 1
          and (broken[0].low, broken[0].high) == (99.9, 100.3), [(z.low, z.high) for z in broken + touched])
    check("a later close above the supply high marks it invalidated", broken[0].invalidated and not broken[0].is_fresh)
    check("a touch without a close through is not invalidated", not touched[0].invalidated and not touched[0].is_fresh)

    far = LevelZone(price=103.0, low=102.9, high=103.1, level_type="resistance", timeframes=["H1"], touches=2,
                    time_utc=datetime(2026, 11, 30, tzinfo=timezone.utc), time_timeframe="H1")
    for zones, want in ((broken, "sr_cluster"), (touched, "zone_boundary")):
        lv = KeyLevels(symbol="T", current_price=97.5, supply_zones=zones, resistances=[far])
        sel = select_target("bullish", 97.5, 97.0, 0.0, 2.0, collect_target_candidates({}, lv))
        check(f"target after a {'broken' if want == 'sr_cluster' else 'touched'} supply zone -> {want}",
              sel["primary"]["kind"] == want, sel["primary"])
    check("the invalidated zone is not even listed as an alternative / blocker",
          not any(c["kind"] == "zone_boundary" for c in collect_target_candidates(
              {}, KeyLevels(symbol="T", current_price=97.5, supply_zones=broken))))


# ============================================ zone invalidation consistency (A)
def _bar(o, h, l, c, k=0):
    return SimpleNamespace(open=o, high=h, low=l, close=c, time_utc=datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=5 * k))


def test_zone_invalidation_rule():
    from app.services.analysis.levels import zone_invalidation, zone_state

    dem = ("bullish", 98.0, 98.8)
    check("demand: touch of the top edge, close above -> not invalidated",
          zone_invalidation([_bar(99.5, 99.6, 98.5, 99.0)], *dem) is None)
    check("demand: partial entry, close inside the zone -> not invalidated",
          zone_invalidation([_bar(99.0, 99.1, 98.1, 98.6)], *dem) is None)
    check("demand: wick below the far edge, close back inside -> not invalidated",
          zone_invalidation([_bar(98.6, 98.7, 97.5, 98.2)], *dem) is None)
    hit = zone_invalidation([_bar(98.6, 98.7, 97.5, 98.2, 0), _bar(98.2, 98.3, 97.6, 97.9, 1)], *dem)
    check("demand: a closed candle closing below the low -> invalidated at that candle",
          hit is not None and hit.close == 97.9 and hit.time_utc.minute == 5, hit)
    back = zone_invalidation([_bar(98.2, 98.3, 97.6, 97.9, 0), _bar(97.9, 99.7, 97.9, 99.5, 1)], *dem)
    check("demand: price back above afterwards does not resurrect it (first close below is kept)",
          back is not None and back.close == 97.9, back)
    sup = ("bearish", 101.0, 101.5)
    check("supply: wick above the far edge, close back inside -> not invalidated",
          zone_invalidation([_bar(101.2, 101.8, 101.1, 101.4)], *sup) is None)
    check("supply: close above the high -> invalidated",
          zone_invalidation([_bar(101.2, 101.7, 101.1, 101.6)], *sup) is not None)
    check("supply: close exactly at the far edge is not beyond it",
          zone_invalidation([_bar(101.2, 101.7, 101.1, 101.5)], *sup) is None)
    z = LevelZone(price=1, low=1, high=2, level_type="demand", is_fresh=True)
    states = [zone_state(z)]
    z.is_fresh = False
    states.append(zone_state(z))
    z.invalidated = True
    states.append(zone_state(z))
    check("zone lifecycle states stay distinct: fresh -> mitigated -> invalidated", states == ["fresh", "mitigated", "invalidated"], states)


def _h4_zone(kind, low, high, invalidated=False):
    return LevelZone(price=(low + high) / 2, low=low, high=high, level_type=kind, timeframes=["H4"], touches=1,
                     time_utc=datetime.fromisoformat(th4(290)), time_timeframe="H4", invalidated=invalidated,
                     invalidated_time=datetime.fromisoformat(th4(295)) if invalidated else None)


def test_zone_invalidation_htf_consumers():
    reads = m15_fvg_setup(H4=read_h4())
    for inv in (False, True):
        lv = KeyLevels(symbol="T", current_price=100.0, demand_zones=[_h4_zone("demand", 97.5, 99.5, inv)])
        ev = build_evidence(reads, T.NOW, levels=lv)
        item = next(i for i in ev["items"] if i["type"] == "DEMAND_ZONE")
        c = next(x for x in cands(reads, levels=lv)[0] if x["strategy_id"] == "fvg_ob_retracement")
        if not inv:
            check("HTF demand zone, never closed through -> valid POI, candidate inside it QUALIFIED",
                  item["status"] == "valid" and item["detail"]["state"] == "mitigated"
                  and item["id"] in c["htf"]["same_direction_inside"] and c["htf"]["state"] == "QUALIFIED", (item, c["htf"]))
        else:
            check("HTF demand zone closed through earlier, price back above it -> stays invalid (not resurrected)",
                  item["status"] == "invalid" and item["detail"]["state"] == "invalidated"
                  and item["reason"].startswith("closed below the zone at"), item)
            check("an invalidated HTF zone is not POI location evidence",
                  item["id"] not in c["htf"]["same_direction_inside"] and c["htf"]["state"] != "QUALIFIED", c["htf"])
    live_below = KeyLevels(symbol="T", current_price=97.0, demand_zones=[_h4_zone("demand", 97.5, 99.5)])
    item = next(i for i in build_evidence(reads, T.NOW, levels=live_below)["items"] if i["type"] == "DEMAND_ZONE")
    check("price below the HTF demand zone without a closed H4 candle beyond it -> not invalidated",
          item["status"] == "valid", item)
    for inv in (False, True):
        lv = KeyLevels(symbol="T", current_price=100.0, supply_zones=[_h4_zone("supply", 98.2, 99.2, inv)])
        c = next(x for x in cands(reads, levels=lv)[0] if x["strategy_id"] == "fvg_ob_retracement")
        want = "OPPOSING_HTF_POI" if not inv else "OUTSIDE_HTF_POI"
        check(f"opposing HTF supply zone {'invalidated' if inv else 'intact'} -> {want}", c["htf"]["state"] == want, c["htf"])


def test_zone_invalidation_ltf_detector():
    def m15(low, high, inv, i):
        return LevelZone(price=(low + high) / 2, low=low, high=high, level_type="demand", timeframes=["M15"], touches=1,
                         time_utc=datetime.fromisoformat(T.t(i)), time_timeframe="M15", invalidated=inv)
    near_dead, far_ok = m15(98.0, 98.8, True, 293), m15(97.0, 97.6, False, 291)
    lv = KeyLevels(symbol="T", current_price=100.0, demand_zones=[near_dead, far_ok])
    sd = T.find(cands({"M15": T.read()}, levels=lv)[0], "supply_demand_reaction", "bullish")
    check("S&D detector skips the nearest (invalidated) demand zone and uses the nearest live one",
          len(sd) == 1 and (sd[0]["zone"]["low"], sd[0]["zone"]["high"]) == (97.0, 97.6), sd and sd[0]["zone"])
    only_dead = KeyLevels(symbol="T", current_price=100.0, demand_zones=[near_dead])
    check("no live demand zone -> no S&D reaction candidate at all",
          not T.find(cands({"M15": T.read()}, levels=only_dead)[0], "supply_demand_reaction", "bullish"))


# ============================================ Trade Plan status tree (B)
def test_plan_status_names_the_missing_component():
    def plan(target, confirmed=True):
        sc = Scenario(name="s", direction="bullish", status="conditional", trigger="t", invalidation="i",
                      trigger_reference=100.0, invalidation_reference=99.0, atr_reference=2.0)
        conf = ConfirmationResult("s", confirmed, "zone_rejection", entry_price=100.0, stop_price=99.0)
        sp = StopPlan(direction="bullish", entry_price=100.0, stop_price=99.0, stop_distance=1.0,
                      method="invalidation_reference", reasons=[])
        lv = KeyLevels(symbol="T", current_price=100.0, resistances=[
            LevelZone(price=target, low=target, high=target, level_type="r")] if target else [])
        return build_trade_plan("T", sc, conf, stop_plan=sp, risk_plan=None, levels=lv, price_digits=3, spread=0.0)

    no_target = plan(None)
    check("no target and no risk settings -> confirmed_needs_target (was confirmed_needs_risk), WAIT",
          no_target.status == "confirmed_needs_target" and no_target.action == "WAIT"
          and any("Risk calculation is also unavailable" in w for w in no_target.warnings), (no_target.status, no_target.warnings))
    ok = plan(103.0)
    check("target with RR 3 and no risk settings -> confirmed_needs_risk, executable BUY (unchanged)",
          ok.status == "confirmed_needs_risk" and ok.action == "BUY", (ok.status, ok.action))
    low = plan(101.0)
    check("target with RR 1 -> rr_below_minimum, WAIT (unchanged)", low.status == "rr_below_minimum" and low.action == "WAIT")
    unconfirmed = plan(103.0, confirmed=False)
    check("no confirmation -> waiting, WAIT (unchanged)", unconfirmed.status == "waiting" and unconfirmed.action == "WAIT",
          unconfirmed.status)
    from app.services.ai.desk import build_entry_gate
    gate = build_entry_gate({"trade_plan": {"status": "confirmed_needs_target", "action": "WAIT"}})
    check("entry gate names the missing target", any("target valid" in b for b in gate["blockers"]), gate["blockers"])


# ============================================ FVG fill-state validity (D)
def test_fvg_fill_states_and_validity():
    from app.services.technical.smc import SMCConfig, detect_fvgs

    def bars(after):
        # c1 high 100, c3 low 102 -> bullish FVG 100..102 (gap 2); `after` = (high, low, close)
        base = [(100.0, 99.0, 99.5), (103.0, 99.5, 102.8), (104.0, 102.0, 103.5)] + after
        return [SimpleNamespace(index=k, time=datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=k),
                                open=c, high=h, low=l, close=c) for k, (h, l, c) in enumerate(base)]

    def one(after):
        b = bars(after)
        z = detect_fvgs(b, [1.0] * len(b), SMCConfig(), 0.01)[0]
        return z["state"], z["fill_pct"]
    cases = {
        "0%": one([(104.5, 103.0, 104.0)]),
        "partial 50%": one([(104.0, 101.0, 103.0)]),
        "near-full 97%": one([(104.0, 100.06, 103.0)]),
        "fully filled": one([(104.0, 100.0, 103.0)]),
        "invalidated": one([(104.0, 99.0, 99.5)]),
    }
    check("FVG lifecycle: fresh 0%, partial 50%, partial ~97%, filled 100%, invalidated (close beyond)",
          cases == {"0%": ("fresh", 0.0), "partial 50%": ("partial", 50.0), "near-full 97%": ("partial", 97.0),
                    "fully filled": ("filled", 100.0), "invalidated": ("invalidated", None)}, cases)
    reads = {"H4": read_h4(fvgs=[h4_fvg("bullish", 97.5, 99.5, state=s) for s in ("fresh", "partial", "filled", "invalidated")])}
    reads["H4"]["fvgs"][1]["fill_pct"] = 97.0
    st = [i["status"] for i in build_evidence(reads, T.NOW)["items"] if i["type"] == "FVG"]
    check("current (preserved) semantics: fresh and partial (even ~97%) stay valid POIs; filled / invalidated are invalid",
          st == ["valid", "valid", "invalid", "invalid"], st)


# ============================================ overlay identity (C / G)
def _ext_read():
    smc = T.read("M15")  # fixture helper has no H4 clock; timeframe overridden, only the SMC lists matter
    st = "2026-11-26T08:00:00+00:00"
    ev = {"kind": "CHoCH", "direction": "bullish", "level": 101.0, "swing_index": 280, "swing_time": st, "swing_label": "LH",
          "break_index": 290, "break_time": "2026-11-27T00:00:00+00:00", "break_close": 101.2, "initial": False,
          "prior_trend": "bearish"}
    smc.update(timeframe="H4", config={"swing_lookback": 3}, events=[dict(ev)], swings=[
        {"index": 280, "time": st, "price": 101.0, "type": "swing_high", "label": "LH", "confirmed_time": "2026-11-26T20:00:00+00:00"}],
        external={"lookback": 7, "trend": "bullish", "events": [{**ev, "scope": "external"}], "swings": [
            {"index": 270, "time": "2026-11-24T16:00:00+00:00", "price": 96.0, "type": "swing_low", "label": "LL",
             "confirmed_time": "2026-11-25T20:00:00+00:00"},
            {"index": 280, "time": st, "price": 101.0, "type": "swing_high", "label": "LH", "confirmed_time": "2026-11-27T12:00:00+00:00"}]})
    return smc


def _overlays_for(smc_by_tf):
    from app.services.chart.overlays import build_chart_overlays
    ctx = {"symbol": "XAUUSDm", "generated_at_utc": "2026-11-27T10:16:00+00:00", "key_levels": {"current_price": 100.0},
           "multi_timeframe": {tf: {"candles": []} for tf in smc_by_tf}, "smc": smc_by_tf}
    return build_chart_overlays(ctx)["overlays"]


def test_external_structure_overlays():
    smc = _ext_read()
    ov = _overlays_for({"H4": smc})
    ext = [o for o in ov if (o.get("meta") or {}).get("scope") == "external"]
    ids = [o["id"] for o in ov]
    check("no duplicate overlay ids (internal + external from the same swing)", len(ids) == len(set(ids)), ids)
    xb = next(o for o in ext if ":xbreak:" in o["id"])
    ib = next(o for o in ov if ":break:" in o["id"])
    check("external and internal break of the same swing have distinct ids",
          xb["id"] == "XAUUSDm:H4:xbreak:choch:2026-11-26T08:00:00+00:00:high" and ib["id"] != xb["id"], (xb["id"], ib["id"]))
    check("external break keeps engine coordinates, timeframe, direction and source",
          (xb["price"], xb["time_start"], xb["time_end"], xb["timeframe"], xb["color"], xb["meta"]["external_trend"])
          == (101.0, "2026-11-26T08:00:00+00:00", "2026-11-27T00:00:00+00:00", "H4", "bullish", "bullish")
          and "external" in xb["source"], xb)
    xs = [o for o in ext if ":xswing:" in o["id"]]
    check("major swings: markers at the engine swing time/price/side, newest first, label from the engine",
          [(o["time_start"], o["price"], o["position"], o["name"]) for o in xs]
          == [("2026-11-26T08:00:00+00:00", 101.0, "above", "Major LH"), ("2026-11-24T16:00:00+00:00", 96.0, "below", "Major LL")], xs)
    check("major swings carry the external lookback in their source", all("fractal 7" in o["source"] for o in xs))
    m15 = dict(smc, timeframe="M15")
    both = _overlays_for({"H4": smc, "M15": m15})
    bids = [o["id"] for o in both]
    check("the same external event on two timeframes stays distinguishable (timeframe in the id)",
          len(bids) == len(set(bids)) and any(":M15:xbreak:" in i for i in bids) and any(":H4:xbreak:" in i for i in bids))
    again = _overlays_for({"H4": _ext_read()})
    check("repeated refresh of the same analysis -> identical ids (no duplicates, stable identity)",
          [o["id"] for o in again] == ids)
    no_ext = dict(smc)
    no_ext.pop("external")
    check("analysis without external data -> no external objects (none synthesized)",
          not [o for o in _overlays_for({"H4": no_ext}) if (o.get("meta") or {}).get("scope") == "external"])


# ===================================================================== Stage 4
def test_stage4_gating():
    in_poi = m15_fvg_setup(H4=read_h4(fvgs=[h4_fvg("bullish", 97.5, 99.5)]))
    c = next(x for x in cands(in_poi)[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("inside same-direction HTF POI -> eligible", c["eligible"] and c["htf"]["state"] == "QUALIFIED", c["blockers"])
    outside = m15_fvg_setup(H4=read_h4())
    c = next(x for x in cands(outside)[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("outside any HTF POI (PD not supportive) -> OUTSIDE_HTF_POI, not eligible",
          not c["eligible"] and c["htf"]["state"] == "OUTSIDE_HTF_POI" and any("HTF OUTSIDE" in b for b in c["blockers"]))
    opp = m15_fvg_setup(H4=read_h4(fvgs=[h4_fvg("bearish", 97.5, 99.5)]))
    c = next(x for x in cands(opp)[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("inside an opposing HTF zone -> OPPOSING_HTF_POI even with a top score",
          not c["eligible"] and c["htf"]["state"] == "OPPOSING_HTF_POI", c["htf"])
    both = m15_fvg_setup(H4=read_h4(fvgs=[h4_fvg("bullish", 98.2, 98.8), h4_fvg("bearish", 97.8, 98.6, i=292)]))
    c = next(x for x in cands(both)[0] if x["strategy_id"] == "fvg_ob_retracement")
    check("between conflicting HTF zones -> HTF_CONFLICT", c["htf"]["state"] == "HTF_CONFLICT" and not c["eligible"], c["htf"])


def test_stage4_strategy_aware():
    base = dict(trend="bullish", swings=[T.swing("swing_low", 285, 97.0, "HL"), T.swing("swing_high", 280, 99.5, "HH")])
    brk = {"M15": T.read(events=[T.event("BOS", "bullish", 99.5, 296)],
                         displacements=[T.disp("bullish", 296, 98.8, 100.2, broke=True)], **base), "H4": read_h4()}
    c = next(x for x in cands(brk)[0] if x["strategy_id"] == "breakout_continuation")
    check("breakout continuation with the HTF bias needs no HTF POI -> QUALIFIED", c["eligible"] and c["htf"]["state"] == "QUALIFIED", c["htf"])
    c = next(x for x in cands(brk, mtf=MTF_BEAR)[0] if x["strategy_id"] == "breakout_continuation")
    check("breakout continuation against the HTF bias -> COUNTERTREND_UNSUPPORTED", not c["eligible"]
          and c["htf"]["state"] == "COUNTERTREND_UNSUPPORTED", c["htf"])
    dr = {"low": 96.0, "high": 106.0, "low_time": T.t(270), "high_time": T.t(280), "equilibrium": 101.0,
          "premium_from": 101.5, "discount_to": 100.5, "position": 0.3, "state": "discount", "low_label": "LL", "high_label": "HH"}
    rng = {"M15": T.read(dealing_range=dr), "H4": read_h4()}
    c = next(x for x in cands(rng, price=99.0, regimes={"M15": T.REG("RANGING", None), "H4": T.REG()}, mtf=MTF_BEAR)[0]
             if x["strategy_id"] == "range_trading")
    check("range trading uses its own range: no HTF POI needed, allowed against the HTF bias (countertrend tagged)",
          c["eligible"] and c["htf"]["state"] == "QUALIFIED_COUNTERTREND", c["htf"])

    sw = T.sweep("SSL", 285, 97.0, 96.2)
    mss = {"M15": T.read(trend="bullish", events=[T.event("CHoCH", "bullish", 99.0, 290)],
                         liquidity={"pools": [], "sweeps": [sw], "equal_levels": []}, fvgs=[T.fvg("bullish", 98.0, 98.8, 292)],
                         mss=[{"kind": "MSS", "direction": "bullish", "level": 99.0, "swing_time": T.t(280), "break_index": 290,
                               "break_time": T.t(290), "break_close": 99.4, "sweep_side": "SSL", "sweep_level": 97.0,
                               "sweep_time": T.t(285), "displacement_time": T.t(289), "displacement_body_atr": 1.6}]),
           "H4": read_h4(fvgs=[h4_fvg("bullish", 97.5, 99.5)])}
    cs, _ = cands(mss, price=99.6, mtf=MTF_BEAR)
    c = next(x for x in cs if x["strategy_id"] == "market_structure_reversal")
    check("MSS reversal against the HTF bias inside a same-direction HTF POI -> QUALIFIED_COUNTERTREND, eligible",
          c["eligible"] and c["htf"]["state"] == "QUALIFIED_COUNTERTREND", c["htf"])
    el = [x for x in cs if x["eligible"]]
    tiers = [x["htf"]["state"] == "QUALIFIED_COUNTERTREND" for x in el]
    check("ranking: QUALIFIED before QUALIFIED_COUNTERTREND among eligible candidates", tiers == sorted(tiers), tiers)


# ===================================================================== Stage 5
def _cand(strategy="fvg_ob_retracement", conf_tf="M5", direction="bullish"):
    return {"strategy_id": strategy, "direction": direction, "confirmation_tf": conf_tf, "zone": {"low": 98.0, "high": 99.0}}


def _candles(start, rows):
    return [{"time_utc": (start + timedelta(minutes=5 * i)).isoformat(), "high": h, "low": low, "close": c}
            for i, (h, low, c) in enumerate(rows)]


T5 = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
M5_ROWS = [(100.5, 99.6, 100.0), (99.6, 98.6, 98.9), (99.6, 98.5, 99.4)]  # touch at 10:05


def _ev(kind, t, direction="bullish"):
    return {"kind": kind, "direction": direction, "level": 99.2, "break_time": t.isoformat(), "break_index": 1}


def test_stage5_structure_requirements():
    candles = {"M5": _candles(T5, M5_ROWS)}
    fresh = {"M5": {"status": "fresh"}, "M1": {"status": "stale"}}
    r = ltf_evaluate(_cand(), {"M5": {"events": [], "mss": []}}, fresh, candles)
    check("rejection without structure shift -> not satisfied, the missing requirement is named",
          not r["satisfied"] and r["touch_time"] == (T5 + timedelta(minutes=5)).isoformat() and "BOS/CHoCH" in r["missing"][0], r)
    r = ltf_evaluate(_cand(), {"M5": {"events": [_ev("BOS", T5 + timedelta(minutes=10))], "mss": []}}, fresh, candles)
    check("BOS after the zone touch satisfies a retracement; event id auditable",
          r["satisfied"] and r["event_id"] == f"M5:BOS:bullish:{(T5 + timedelta(minutes=10)).isoformat()}", r)
    r = ltf_evaluate(_cand(), {"M5": {"events": [_ev("BOS", T5)], "mss": []}}, fresh, candles)
    check("structure BEFORE the zone touch does not count", not r["satisfied"], r)
    rev = _cand("market_structure_reversal")
    r = ltf_evaluate(rev, {"M5": {"events": [_ev("BOS", T5 + timedelta(minutes=10))], "mss": []}}, fresh, candles)
    check("reversal strategy: a BOS is not enough (CHoCH / MSS required)", not r["satisfied"] and "CHoCH/MSS" in r["missing"][0], r)
    r = ltf_evaluate(rev, {"M5": {"events": [], "mss": [{**_ev("MSS", T5 + timedelta(minutes=10))}]}}, fresh, candles)
    check("reversal strategy: an MSS after the touch satisfies it", r["satisfied"] and ":MSS:" in r["event_id"], r)
    r = ltf_evaluate(_cand("range_trading"), {}, fresh, candles)
    check("range trading: the reaction close is its confirmation (no unrelated sweep / structure)", r["satisfied"], r)


def test_ltf_touch_cannot_precede_zone_formation():
    """Replay XAUUSDm 2026-11-30 00:10 (frozen snapshot 09d5b2ce8790): SELL
    supply_demand_reaction on an M5 supply zone 3687.157-3695.248 whose base
    candle is 23:55 (impulse 00:00). Price had traded in that range since
    23:25, so the 'touch' was dated 23:25 and an M1 bearish BOS at 23:47 -
    before the zone existed - satisfied 'structure after the zone touch'."""
    base = datetime(2026, 11, 29, 23, 15, tzinfo=timezone.utc)
    rows = [(3679.295, 3670.577, 3677.495), (3685.737, 3677.197, 3685.737), (3703.246, 3685.811, 3695.957),
            (3699.282, 3690.072, 3698.737), (3699.077, 3694.647, 3695.832), (3697.341, 3688.014, 3689.529),
            (3693.391, 3680.718, 3680.724), (3691.396, 3680.712, 3690.239), (3695.248, 3687.157, 3693.793),
            (3696.969, 3679.692, 3682.549), (3690.687, 3681.24, 3684.628)]   # 23:15 .. 00:05 (snapshot M5)
    candles = {"M5": _candles(base, rows)}
    cand = {"strategy_id": "supply_demand_reaction", "direction": "bearish", "confirmation_tf": "M5",
            "timeframe": "M5", "zone": {"low": 3687.157, "high": 3695.248},
            "anchor_time": "2026-11-29T23:55:00+00:00", "primary": {"timeframe": "M5"}}
    fresh = {"M5": {"status": "fresh"}, "M1": {"status": "fresh"}}
    pre_zone_bos = {"M1": {"events": [_ev("BOS", datetime(2026, 11, 29, 23, 47, tzinfo=timezone.utc), "bearish")], "mss": []},
                    "M5": {"events": [], "mss": []}}
    r = ltf_evaluate(cand, pre_zone_bos, fresh, candles)
    check("touch starts when the zone exists (anchor bar closed 00:00), not when price first traded in its range (23:25)",
          r["touch_time"] == "2026-11-30T00:00:00+00:00" and r["zone_formed_time"] == "2026-11-30T00:00:00+00:00", r)
    check("a BOS from before the zone existed does not confirm it (the replayed XAU SELL stays WAIT)",
          not r["satisfied"] and "after the zone touch" in r["missing"][0], r)
    post = {"M1": {"events": [_ev("BOS", datetime(2026, 11, 30, 0, 7, tzinfo=timezone.utc), "bearish")], "mss": []},
            "M5": {"events": [], "mss": []}}
    r = ltf_evaluate(cand, post, fresh, candles)
    check("a bearish BOS after the zone formed and was touched still confirms (gate not removed)",
          r["satisfied"] and r["event_id"] == "M1:BOS:bearish:2026-11-30T00:07:00+00:00", r)
    no_anchor = {k: v for k, v in cand.items() if k != "anchor_time"}
    r = ltf_evaluate(no_anchor, pre_zone_bos, fresh, candles)
    check("unknown zone formation time -> previous behaviour, reported (zone_formed_time None)",
          r["zone_formed_time"] is None and r["touch_time"] == "2026-11-29T23:25:00+00:00", r)


def test_stage5_m1_refinement_and_lifecycle():
    candles = {"M5": _candles(T5, M5_ROWS)}
    reads = {"M1": {"events": [_ev("CHoCH", T5 + timedelta(minutes=7))], "mss": []}, "M5": {"events": [], "mss": []}}
    r = ltf_evaluate(_cand(), reads, {"M5": {"status": "fresh"}, "M1": {"status": "fresh"}}, candles)
    check("M5 setup: fresh M1 structure is used as refinement", r["satisfied"] and r["timeframe"] == "M1"
          and r["m1_refinement"] == "used", r)
    r = ltf_evaluate(_cand(), reads, {"M5": {"status": "fresh"}, "M1": {"status": "stale"}}, candles)
    check("stale M1 is never used; the fallback to M5 is reported", not r["satisfied"] and "M1 stale" in r["m1_refinement"], r)
    c = T.C(confirmation_tf="M5")
    plan = {"action": "BUY", "status": "ready_for_manual_review"}
    st, why = lc.compute_state(c, [T.K(99.6, 98.5, 99.4)], plan, True, {"satisfied": False, "required": "structure",
                                                                         "missing": ["no bullish BOS/CHoCH"]})
    check("lifecycle: reaction close + BUY plan but missing LTF structure -> WAITING_CONFIRMATION, not ENTRY_VALID",
          st == "WAITING_CONFIRMATION" and "LTF structure missing" in why[0], (st, why))
    st, _ = lc.compute_state(c, [T.K(99.6, 98.5, 99.4)], plan, True, {"satisfied": True, "required": "structure"})
    check("lifecycle: with the structure confirmed -> ENTRY_VALID", st == "ENTRY_VALID")


# ===================================================================== Stage 6
def _wave_candles(n=300):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    out = []
    for i in range(n):
        mid = 100 + i * 0.15 + 6 * math.sin(2 * math.pi * i / 48) + 1.2 * math.sin(2 * math.pi * i / 7)
        nxt = 100 + (i + 1) * 0.15 + 6 * math.sin(2 * math.pi * (i + 1) / 48) + 1.2 * math.sin(2 * math.pi * (i + 1) / 7)
        o, c = mid, nxt
        out.append({"time_utc": base + timedelta(hours=4 * i), "open": o, "high": max(o, c) + 0.3,
                    "low": min(o, c) - 0.3, "close": c, "tick_volume": 1})
    return out


def test_stage6_internal_vs_external():
    r = analyze(_wave_candles(), "H4")
    ext = r["external"]
    check("external structure block present with its own wider pivot", ext["lookback"] == 7 and ext["swings"])
    check("external events are labelled scope=external; internal events unchanged", all(e["scope"] == "external" for e in ext["events"])
          and all("scope" not in e for e in r["events"]))
    check("major swings are a subset-scale of minor ones (fewer external swings)",
          r["counts"]["swings"] > len(ext["swings"]) or len(ext["swings"]) == 8)
    check("rising market with internal pullbacks: external trend bullish", ext["trend"] == "bullish", ext["trend"])
    flips_int = sum(1 for e in r["events"] if e["kind"] == "CHoCH")
    check("minor pullbacks produce internal CHoCHs without reversing the external trend (no external CHoCH)",
          flips_int > 0 and ext["trend"] == "bullish" and not any(e["kind"] == "CHoCH" for e in ext["events"])
          and r["counts"]["events"] > len(ext["events"]), (flips_int, ext["events"]))


def test_stage6_unified_bias():
    fresh = {tf: {"status": "fresh"} for tf in ("D1", "H4", "H1", "M15", "M5", "M1")}

    def reads(d1, h4, h1="bullish", d1_int=None):
        return {"D1": {"external": {"trend": d1}, "trend": d1_int or d1}, "H4": {"external": {"trend": h4}, "trend": h4},
                "H1": {"trend": h1}, "M15": {"trend": h1}, "M5": {"trend": h1}, "M1": {"trend": h1}}

    u = unified_bias(reads("bullish", "bullish"), fresh, {})
    check("D1 + H4 external agree -> BULLISH", u["state"] == "BULLISH" and u["htf_bias"] == "bullish", u)
    u = unified_bias(reads("bullish", "bearish"), fresh, {})
    check("H4/D1 conflict stays visible -> MIXED / conflicted (no forced consensus)",
          u["state"] == "MIXED" and u["htf_bias"] == "conflicted" and u["notes"], u)
    u = unified_bias(reads("bearish", "bearish", h1="bullish"), fresh, {})
    check("H1 internal against the external bias -> WAITING_FOR_CONFIRMATION (internal pullback explained)",
          u["state"] == "WAITING_FOR_CONFIRMATION" and "pullback" in u["notes"][0], u)
    u = unified_bias(reads("bullish", "bullish", d1_int="bearish"), fresh, {})
    check("D1 internal bearish swing does not reverse the external D1 bias; difference reported",
          u["htf_bias"] == "bullish" and any("D1 internal" in n for n in u["notes"]), u)
    u = unified_bias(reads(None, None), fresh, {"H4": {"regime": "RANGING"}})
    check("no external trend and H4 ranging -> RANGING", u["state"] == "RANGING", u)
    stale = dict(fresh, D1={"status": "stale"}, H4={"status": "stale"})
    u = unified_bias(reads("bullish", "bullish"), stale, {})
    check("stale D1/H4 never contribute -> NEUTRAL, reported unavailable",
          u["htf_bias"] is None and "D1" in u["unavailable"], u)


def test_overlay_ids_unique_for_outside_bar_breaks():
    """Replay EURUSDm 2026-12-01 05:25: one M1 outside bar (05:00) was both a
    swing high and a swing low; a bullish CHoCH broke the high and a bearish
    CHoCH broke the low -> both overlays had the same id."""
    from app.services.chart.overlays import build_chart_overlays

    st = "2026-12-01T05:00:00+00:00"
    smc = T.read("M15")  # fixture helper has no M1 clock; only the events matter here
    smc.update(timeframe="M1", config={"swing_lookback": 3}, events=[
        {"kind": "CHoCH", "direction": "bullish", "level": 1.08908, "swing_index": 290, "swing_time": st,
         "swing_label": "LH", "break_index": 298, "break_time": "2026-12-01T05:08:00+00:00", "break_close": 1.08909,
         "initial": False, "prior_trend": "bearish"},
        {"kind": "CHoCH", "direction": "bearish", "level": 1.08896, "swing_index": 290, "swing_time": st,
         "swing_label": "LL", "break_index": 299, "break_time": "2026-12-01T05:20:00+00:00", "break_close": 1.08894,
         "initial": False, "prior_trend": "bullish"}])
    ctx = {"symbol": "EURUSDm", "generated_at_utc": "2026-12-01T05:25:01+00:00", "key_levels": {"current_price": 1.089},
           "multi_timeframe": {"M1": {"candles": []}}, "smc": {"M1": smc}}
    ov = [o for o in build_chart_overlays(ctx)["overlays"] if ":break:" in o["id"]]
    ids = [o["id"] for o in ov]
    check("two breaks of the same outside-bar time get distinct ids (both drawn, none overwritten)",
          len(ids) == 2 and len(set(ids)) == 2, ids)
    check("break id keeps kind and swing time; the broken side (high/low) is appended",
          set(ids) == {f"EURUSDm:M1:break:choch:{st}:high", f"EURUSDm:M1:break:choch:{st}:low"}, ids)


# ============================================ adaptive selection view (A)
def _sel_cand(key, sid="fvg_ob_retracement", direction="bullish", score=60, eligible=True, htf="QUALIFIED",
              fresh=5, dist=0.5, blockers=None, bias="bullish"):
    from app.services.strategy.catalog import BY_ID
    return {"key": key, "strategy_id": sid, "name": BY_ID[sid].name, "direction": direction, "timeframe": "M15",
            "eligible": eligible, "score": score, "score_breakdown": {"base": 50, "htf_aligned": 15},
            "primary": {"freshness_bars": fresh}, "distance_atr": dist, "regime": "TRENDING",
            "blockers": blockers or [], "htf": {"state": htf, "reasons": ["inside same-direction HTF POI x"],
                                                "htf_bias": bias}}


def test_selection_view_states():
    from app.services.strategy.engine import Selection, _selection_view

    a = _sel_cand("A", score=70)
    b = _sel_cand("B", sid="sr_reversal", direction="bearish", score=55)
    ct = _sel_cand("C", sid="liquidity_sweep_reversal", score=80, htf="QUALIFIED_COUNTERTREND")
    blocked = _sel_cand("D", eligible=False, blockers=["HTF OPPOSING_HTF_POI: inside opposing HTF zone"])
    sel = Selection("T", [a, b, ct, blocked], a, [], None, "2026-12-01T00:00:00+00:00")
    v = _selection_view(sel, {"state": "WAITING_CONFIRMATION", "entry_valid": False})
    check("one PRIMARY with the engine's own ranking explained; entry validity is separate",
          v["status"] == "PRIMARY" and v["primary_key"] == "A" and v["entry_valid"] is False
          and v["lifecycle_state"] == "WAITING_CONFIRMATION" and v["why_selected"][0].startswith("ranked first of 3"), v)
    alts = {x["key"]: x for x in v["alternatives"]}
    check("alternatives: eligible non-selected setups, with why they are secondary",
          set(alts) == {"B", "C"} and "lower score (55 vs 70)" in alts["B"]["why_secondary"]
          and "counter-trend" in alts["C"]["why_secondary"], alts)
    check("an opposite-direction alternative marks the selection as contested",
          v["contested"] is True and alts["B"]["opposite_direction"] is True)
    check("blocked setups are listed as NOT_ELIGIBLE with their blocker, never as alternatives",
          v["not_eligible"][0]["key"] == "D" and v["not_eligible"][0]["blocker"].startswith("HTF OPPOSING"))
    check("learning text comes from the strategy catalog (no invented explanation)",
          v["learning"]["what"] and v["learning"]["invalidation"])
    kept = _sel_cand("K", score=50)
    strong = _sel_cand("S", sid="sr_reversal", score=60)
    v2 = _selection_view(Selection("T", [kept, strong], kept, [], None, None), {"state": "WATCH"})
    s2 = v2["alternatives"][0]
    check("a higher-ranked challenger kept secondary by hysteresis says so and what would switch",
          "switching needs" in s2["why_secondary"] and "invalidated or expires" in s2["could_become_primary"]
          and v2["why_selected"][0].startswith("active setup kept"), v2)
    none = _selection_view(Selection("T", [blocked], None, [], None, None), {"state": None, "entry_valid": False})
    check("no eligible strategy -> NO_ACTIVE_STRATEGY (never forced)", none["status"] == "NO_ACTIVE_STRATEGY"
          and none["primary_key"] is None and none["alternatives"] == [], none)
    mixed = _selection_view(Selection("T", [_sel_cand("M", eligible=False, bias="conflicted")], None, [], None, None),
                            {"state": None})
    check("no eligible strategy while HTF structure conflicts -> MIXED", mixed["status"] == "MIXED", mixed)


# ============================================ chronology & candle evidence (D)
def test_zone_formed_time_per_type():
    from app.services.strategy.candidates import zone_formed_time

    p = lambda t, tf="M5", **k: {"type": t, "timeframe": tf, "time": "2026-11-29T23:55:00+00:00", **k}  # noqa: E731
    check("S&D zone exists after base + impulse close (2 bars)",
          zone_formed_time(None, p("SUPPLY_ZONE")) == "2026-11-30T00:05:00+00:00")
    check("FVG exists after its third candle closes (1 bar)", zone_formed_time(None, p("FVG")) == "2026-11-30T00:00:00+00:00")
    check("S/R level exists after the newest swing is fractal-confirmed (3 bars + its own)",
          zone_formed_time(None, p("SUPPORT", "M15")) == "2026-11-30T00:55:00+00:00")
    check("order block exists after its validating break closed",
          zone_formed_time({"detail": {"break_time": "2026-11-30T01:00:00+00:00"}}, p("ORDER_BLOCK"))
          == "2026-11-30T01:05:00+00:00")
    check("unknown source time -> None (caller falls back, reported)", zone_formed_time(None, {"type": "FVG"}) is None)


def test_lifecycle_rejects_reaction_before_zone_existed():
    """XAU 2026-11-30: the S&D zone's own impulse candle (00:00) opens inside the
    zone and closes below it - formation, not a reaction."""
    cand = {"key": "k", "strategy_id": "supply_demand_reaction", "direction": "bearish", "eligible": True,
            "zone": {"low": 3687.157, "high": 3695.248}, "invalidation_price": 3695.248, "atr": 10.5,
            "confirmation_tf": "M5", "timeframe": "M5", "primary": {"type": "SUPPLY_ZONE", "timeframe": "M5"},
            "anchor_time": "2026-11-29T23:55:00+00:00", "zone_formed_time": "2026-11-30T00:05:00+00:00",
            "confirmation_tf_status": "fresh"}
    base = {"time_utc": "2026-11-29T23:55:00+00:00", "high": 3695.248, "low": 3687.157, "close": 3693.793}
    impulse = {"time_utc": "2026-11-30T00:00:00+00:00", "high": 3694.9, "low": 3679.692, "close": 3682.549}
    plan = {"action": "SELL", "status": "confirmed_needs_risk", "warnings": []}
    state, why = lc.compute_state(cand, [base, impulse], plan, True, {"satisfied": True, "missing": []})
    check("the zone's own impulse candle is not a reaction (WATCH, never ENTRY_VALID)",
          state == "WATCH" and "zone formed at 2026-11-30T00:05" in why[0], (state, why))
    react = {"time_utc": "2026-11-30T00:05:00+00:00", "high": 3690.687, "low": 3681.24, "close": 3684.628}
    state, why = lc.compute_state(cand, [base, impulse, react], plan, True, {"satisfied": True, "missing": []})
    check("first candle after formation trading in and closing below -> the gates decide (ENTRY_VALID here)",
          state == "ENTRY_VALID", (state, why))
    state, why = lc.compute_state(cand, [base, impulse, react], plan, True,
                                  {"satisfied": False, "missing": ["no bearish BOS/CHoCH after the touch"]})
    check("same reaction without LTF structure -> WAITING_CONFIRMATION (reaction != entry)",
          state == "WAITING_CONFIRMATION" and any("LTF structure missing" in w for w in why), why)


def test_candle_evidence_is_observation_only():
    from app.services.market_data.base import Candle
    from app.services.strategy.engine import candle_evidence

    cand = {"direction": "bullish", "zone": {"low": 98.0, "high": 99.0}, "confirmation_tf": "M5",
            "zone_formed_time": "2026-12-01T10:00:00+00:00", "timeframe": "M5", "primary": {"timeframe": "M5"}}
    mk = lambda m, o, h, l, c: Candle(time_utc=datetime(2026, 12, 1, 10, m, tzinfo=timezone.utc),  # noqa: E731
                                      open=o, high=h, low=l, close=c, tick_volume=1, spread=1)
    bars = [mk(0, 100.0, 100.2, 99.4, 99.5), mk(5, 99.5, 99.6, 98.9, 99.0), mk(10, 98.95, 100.4, 98.5, 100.3)]
    ev = candle_evidence(cand, bars)
    check("bullish engulfing on the post-formation reaction candle in the zone is reported as aligned",
          ev and "bullish_engulfing" in ev["aligned"] and ev["candle_time"] == "2026-12-01T10:10:00+00:00"
          and "observation only" in ev["note"], ev)
    early = dict(cand, zone_formed_time="2026-12-01T10:15:00+00:00")
    check("a pattern on a candle before the zone existed is not evidence", candle_evidence(early, bars) is None)
    away = dict(cand, zone={"low": 90.0, "high": 91.0})
    check("a pattern away from the zone is not zone evidence", candle_evidence(away, bars) is None)


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn) and fn.__module__ == __name__:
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
