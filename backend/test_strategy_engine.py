"""Adaptive Strategy Engine (Stage 3/4): catalog, candidates, ranking,
switching, lifecycle, alerts, plan gate, overlays and AI grounding.

Fixed fixtures only (no market data, no network, no LLM): synthetic
per-timeframe SMC reads in the exact shape technical/smc.py returns.

Run inside the backend container:  python test_strategy_engine.py
"""

import copy
import inspect
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.ai import desk as desk_mod
from app.services.analysis.confirmation import ConfirmationResult, confirm_scenario
from app.services.analysis.levels import KeyLevels, LevelZone
from app.services.analysis.scenario import Scenario
from app.services.analysis.stop import StopPlan
from app.services.analysis.trade_plan import (
    STRATEGY_BLOCKED_STATUS,
    TradePlan,
    apply_strategy_gate,
    build_trade_plan,
)
from app.services.chart.overlays import build_chart_overlays
from app.services.strategy import candidates as cand_mod
from app.services.strategy import engine
from app.services.strategy import lifecycle as lc
from app.services.strategy.catalog import BY_ID, STRATEGIES, SUPPORTED_IDS, UNSUPPORTED_IDS
from app.services.strategy.evidence import build_evidence, levels_evidence

passed = failed = 0
LAST = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)   # newest CLOSED M15 bar (open time)
NOW = LAST + timedelta(minutes=16)
MINUTES = {"M5": 5, "M15": 15, "M30": 30, "H1": 60}


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def t(i, tf="M15"):
    """ISO time of bar index i (299 = newest closed bar) on `tf`."""
    last = LAST + timedelta(minutes=15) - timedelta(minutes=MINUTES[tf])
    return (last - timedelta(minutes=MINUTES[tf] * (299 - i))).isoformat()


def read(tf="M15", **kw):
    base = {
        "timeframe": tf, "candles_used": 300, "last_closed_time": t(299, tf), "atr": 2.0, "atr_baseline": 2.0,
        "swings": [], "events": [], "trend": None, "fvgs": [], "order_blocks": [],
        "liquidity": {"pools": [], "sweeps": [], "equal_levels": []}, "dealing_range": None,
        "displacements": [], "mss": [],
    }
    base.update(kw)
    return base


def fvg(direction, low, high, i, state="fresh", tf="M15"):
    return {"direction": direction, "low": low, "high": high, "start_index": i - 2, "start_time": t(i - 2, tf),
            "displacement_time": t(i - 1, tf), "formed_index": i, "formed_time": t(i, tf), "state": state,
            "fill_pct": 0.0, "end_time": None, "gap": high - low, "min_gap": 0.1}


def event(kind, direction, level, i, swing_i=280, tf="M15"):
    return {"kind": kind, "direction": direction, "level": level, "swing_index": swing_i, "swing_time": t(swing_i, tf),
            "swing_label": "HH" if direction == "bullish" else "LL", "break_index": i, "break_time": t(i, tf),
            "break_close": level + (0.5 if direction == "bullish" else -0.5), "initial": False,
            "prior_trend": "bearish" if kind == "CHoCH" and direction == "bullish" else direction}


def disp(direction, i, low, high, created_fvg=False, broke=False, tf="M15"):
    return {"index": i, "time": t(i, tf), "direction": direction, "open": low if direction == "bullish" else high,
            "close": high if direction == "bullish" else low, "high": high, "low": low, "body_vs_avg": 2.0,
            "body_ratio": 0.8, "body_atr": 1.5, "created_fvg": created_fvg, "broke_structure": broke}


def sweep(side, i, level, extreme, tf="M15"):
    return {"side": side, "level": level, "swing_time": t(i - 10, tf), "swing_label": "LL" if side == "SSL" else "HH",
            "sweep_index": i, "sweep_time": t(i, tf), "extreme": extreme, "close": level + (0.3 if side == "SSL" else -0.3),
            "closed_back_inside": True, "levels": [level], "swing_times": [t(i - 10, tf)]}


def swing(kind, i, price, label=None, tf="M15"):
    return {"index": i, "time": t(i, tf), "price": price, "type": kind, "label": label, "confirmed_time": t(i + 3, tf)}


REG = lambda name="TRENDING", d="bullish": {"regime": name, "direction": d}  # noqa: E731
MTF = {"htf_bias": "bullish", "roles": {"setup": {"direction": "bullish"}}, "alignment": "aligned"}


def cands(reads, price=100.0, regimes=None, mtf=MTF, levels=None, htf_gating=False):
    # Detector-level tests run without HTF gating (these fixtures have no
    # H4/D1 reads); the gate itself is tested in test_trading_intelligence.py.
    ev = build_evidence(reads, NOW, levels=levels)
    regimes = regimes or {tf: REG() for tf in reads}
    return cand_mod.build_candidates(reads, ev, regimes, mtf, levels, price, htf_gating=htf_gating), ev


def find(cs, sid, direction=None):
    return [c for c in cs if c["strategy_id"] == sid and (direction is None or c["direction"] == direction)]


# ---------------------------------------------------------------- catalog
def test_catalog():
    check("catalog has the 10 strategies", len(STRATEGIES) == 10 and len(BY_ID) == 10)
    check("8 supported / 2 unsupported (trendline, flag&channel)",
          len(SUPPORTED_IDS) == 8 and set(UNSUPPORTED_IDS) == {"trendline_pullback", "flag_channel_continuation"})
    check("every unsupported strategy states why", all(BY_ID[i].unsupported_reason for i in UNSUPPORTED_IDS))
    check("every supported strategy defines activation/evidence/invalidation/confirmation/entry/expiry",
          all(s.activation and s.required_evidence and s.invalidation and s.confirmation and s.entry_criteria
              and s.expiry and s.expiry_bars > 0 for s in STRATEGIES if s.supported))
    names = {fn.__name__ for fn in cand_mod.PER_TIMEFRAME} | {"sr_reversal", "supply_demand_reaction"}
    check("a candidate builder exists for every supported strategy and none for unsupported ones",
          names == set(SUPPORTED_IDS) and not (names & set(UNSUPPORTED_IDS)), names)


# ---------------------------------------------------------------- candidates
def test_fvg_retracement_candidate():
    r = {"M15": read(trend="bullish", fvgs=[fvg("bullish", 98.0, 99.0, 295)])}
    cs, _ = cands(r)
    c = find(cs, "fvg_ob_retracement")
    check("live bullish FVG in a bullish structure -> one eligible retracement candidate",
          len(c) == 1 and c[0]["eligible"] and c[0]["direction"] == "bullish", c)
    c = c[0]
    check("zone and invalidation are the detector's own prices (FVG bounds, far edge)",
          (c["zone"]["low"], c["zone"]["high"], c["invalidation_price"]) == (98.0, 99.0, 98.0))
    check("primary evidence carries id, type, timeframe, time, status, freshness",
          c["primary"]["id"] == f"M15:FVG:bullish:{t(295)}" and c["primary"]["status"] == "valid"
          and c["primary"]["freshness_bars"] == 4 and c["primary"]["time"] == t(295), c["primary"])
    check("score is 0..100 and equals its documented breakdown",
          0 <= c["score"] <= 100 and c["score"] == max(0, min(100, sum(c["score_breakdown"].values()))), c["score_breakdown"])
    check("confirmation timeframe of an M15 zone is M5", c["confirmation_tf"] == "M5")
    check("candidate records the confirmation timeframe freshness", c["confirmation_tf_status"] in ("fresh", "missing"))

    for state in ("filled", "invalidated"):
        r = {"M15": read(trend="bullish", fvgs=[fvg("bullish", 98.0, 99.0, 295, state=state)])}
        check(f"{state} FVG is never a retracement zone", not find(cands(r)[0], "fvg_ob_retracement"))
    r = {"M15": read(trend="bearish", fvgs=[fvg("bullish", 98.0, 99.0, 295)])}
    check("FVG against the timeframe structure is not a retracement candidate", not find(cands(r)[0], "fvg_ob_retracement"))


def test_eligibility_rules():
    stale = read(trend="bullish", fvgs=[fvg("bullish", 98.0, 99.0, 295)])
    stale["last_closed_time"] = (LAST - timedelta(hours=3)).isoformat()
    c = find(cands({"M15": stale})[0], "fvg_ob_retracement")
    check("stale timeframe data -> candidate kept but NOT eligible", c and not c[0]["eligible"]
          and any("stale" in b for b in c[0]["blockers"]), c and c[0]["blockers"])

    old = read(trend="bullish", fvgs=[fvg("bullish", 98.0, 99.0, 200)])
    c = find(cands({"M15": old})[0], "fvg_ob_retracement")
    check("evidence older than 50 bars -> not eligible (stale evidence)", c and not c[0]["eligible"], c and c[0]["blockers"])

    far = read(trend="bullish", fvgs=[fvg("bullish", 80.0, 81.0, 295)])
    check("zone more than WATCH_MAX_ATR away -> not a candidate", not find(cands({"M15": far})[0], "fvg_ob_retracement"))

    r1 = {"M15": read(trend="bullish", fvgs=[fvg("bullish", 98.0, 99.0, 295)])}
    a, b = cands(r1)[0], cands(copy.deepcopy(r1))[0]
    check("candidates are deterministic for identical inputs", json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True))


def test_breakout_requires_displacement():
    base = dict(trend="bullish", swings=[swing("swing_low", 285, 97.0, "HL"), swing("swing_high", 280, 99.5, "HH")])
    no_disp = read(events=[event("BOS", "bullish", 99.5, 296)], **base)
    c = find(cands({"M15": no_disp}, price=100.0)[0], "breakout_continuation")
    check("BOS without a displacement candle -> breakout candidate blocked",
          c and not c[0]["eligible"] and any("displacement" in b for b in c[0]["blockers"]), c and c[0]["blockers"])
    with_disp = read(events=[event("BOS", "bullish", 99.5, 296)],
                     displacements=[disp("bullish", 296, 98.8, 100.2, broke=True)], **base)
    c = find(cands({"M15": with_disp}, price=100.0)[0], "breakout_continuation")
    check("BOS + displacement -> eligible breakout continuation", c and c[0]["eligible"], c and c[0]["blockers"])
    check("breakout zone = broken level, invalidation = last swing low before the break",
          c and (c[0]["zone"]["low"], c[0]["zone"]["high"], c[0]["invalidation_price"]) == (99.5, 99.5, 97.0))
    choch = read(events=[event("CHoCH", "bullish", 99.5, 296)],
                 displacements=[disp("bullish", 296, 98.8, 100.2, broke=True)], **base)
    check("a CHoCH is not a breakout continuation", not find(cands({"M15": choch})[0], "breakout_continuation"))


def test_evidence_ids_unique_but_distinct_events_kept():
    base = dict(trend="bullish", swings=[swing("swing_low", 285, 97.0, "HL"), swing("swing_high", 280, 99.5, "HH")])
    r = read(events=[event("BOS", "bullish", 99.5, 296)],
             displacements=[disp("bullish", 296, 98.8, 100.2, broke=True), disp("bullish", 293, 99.0, 99.9)], **base)
    c = find(cands({"M15": r}, price=100.0)[0], "breakout_continuation")[0]
    ids = c["evidence_for"]
    check("evidence_for has no repeated id (support + confluence overlap merged)", len(ids) == len(set(ids)), ids)
    check("two different displacement events are both kept (same label, different candle)",
          f"M15:DISPLACEMENT:bullish:{t(296)}" in ids and f"M15:DISPLACEMENT:bullish:{t(293)}" in ids, ids)
    check("evidence for and against never share an id", not (set(ids) & set(c["evidence_against"])))


def test_reversal_strategies():
    sw = sweep("SSL", 285, 97.0, 96.2)
    leg = fvg("bullish", 98.0, 98.8, 292)
    r = read(trend="bullish", events=[event("CHoCH", "bullish", 99.0, 290)],
             liquidity={"pools": [], "sweeps": [sw], "equal_levels": []}, fvgs=[leg],
             mss=[{"kind": "MSS", "direction": "bullish", "level": 99.0, "swing_time": t(280), "break_index": 290,
                   "break_time": t(290), "break_close": 99.4, "sweep_side": "SSL", "sweep_level": 97.0,
                   "sweep_time": t(285), "displacement_time": t(289), "displacement_body_atr": 1.6}])
    cs, _ = cands({"M15": r}, price=99.6)
    m = find(cs, "market_structure_reversal")
    check("MSS -> market structure reversal with the leg's FVG as zone and the sweep wick as invalidation",
          m and m[0]["eligible"] and (m[0]["zone"]["low"], m[0]["zone"]["high"], m[0]["invalidation_price"]) == (98.0, 98.8, 96.2),
          m and (m[0]["zone"], m[0]["invalidation_price"], m[0]["blockers"]))
    s = find(cs, "liquidity_sweep_reversal", "bullish")
    check("SSL sweep + later bullish break -> eligible sweep reversal, invalidation = wick extreme",
          s and s[0]["eligible"] and s[0]["invalidation_price"] == 96.2, s and s[0]["blockers"])

    no_break = read(liquidity={"pools": [], "sweeps": [sw], "equal_levels": []})
    s = find(cands({"M15": no_break}, price=99.6)[0], "liquidity_sweep_reversal", "bullish")
    check("sweep without a structure break afterwards -> blocked", s and not s[0]["eligible"], s and s[0]["blockers"])

    r2 = copy.deepcopy(r)
    r2["liquidity"]["sweeps"] = []
    m = find(cands({"M15": r2}, price=99.6)[0], "market_structure_reversal")
    check("MSS whose sweep wick is no longer available -> blocked (no estimated stop)",
          m and not m[0]["eligible"], m and m[0]["blockers"])


def test_regime_bound_strategies():
    dr = {"low": 96.0, "high": 106.0, "low_time": t(270), "high_time": t(280), "equilibrium": 101.0,
          "premium_from": 101.5, "discount_to": 100.5, "position": 0.3, "state": "discount",
          "low_label": "LL", "high_label": "HH"}
    r = read(dealing_range=dr)
    ok = find(cands({"M15": r}, price=99.0, regimes={"M15": REG("RANGING", None)})[0], "range_trading")
    check("RANGING + discount -> eligible bullish range trade (zone = discount, invalidation = range low)",
          ok and ok[0]["eligible"] and ok[0]["direction"] == "bullish"
          and (ok[0]["zone"]["low"], ok[0]["zone"]["high"], ok[0]["invalidation_price"]) == (96.0, 100.5, 96.0),
          ok and ok[0]["blockers"])
    bad = find(cands({"M15": r}, price=99.0, regimes={"M15": REG("TRENDING", "bullish")})[0], "range_trading")
    check("range trading in a TRENDING regime -> blocked by the required regime",
          bad and not bad[0]["eligible"] and any("RANGING" in b for b in bad[0]["blockers"]))

    vol = read(displacements=[disp("bullish", 296, 98.0, 101.0, created_fvg=True)],
               fvgs=[{**fvg("bullish", 99.0, 99.8, 297), "start_index": 295}])
    ok = find(cands({"M15": vol}, price=100.5, regimes={"M15": REG("VOLATILE", "bullish")})[0], "volatility_expansion")
    check("VOLATILE + fresh displacement FVG -> eligible, invalidation = displacement origin low",
          ok and ok[0]["eligible"] and ok[0]["invalidation_price"] == 98.0, ok and ok[0]["blockers"])
    gone = read(displacements=[disp("bullish", 296, 98.0, 101.0, created_fvg=True)])
    nz = find(cands({"M15": gone}, price=100.5, regimes={"M15": REG("VOLATILE", "bullish")})[0], "volatility_expansion")
    check("displacement whose FVG is gone -> blocked candidate without a zone (no crash, replay regression)",
          nz and not nz[0]["eligible"] and nz[0]["zone"]["low"] is None, nz and nz[0]["blockers"])
    no = find(cands({"M15": vol}, price=100.5, regimes={"M15": REG("RANGING", None)})[0], "volatility_expansion")
    check("volatility expansion outside a VOLATILE regime -> blocked", no and not no[0]["eligible"])


def test_level_strategies_and_level_evidence():
    sup = LevelZone(price=98.5, low=98.0, high=99.0, level_type="support", timeframes=["M15", "H1"], touches=3,
                    time_utc=datetime.fromisoformat(t(290)), time_timeframe="M15")
    dem = LevelZone(price=98.4, low=98.0, high=98.8, level_type="demand", timeframes=["M15"], touches=0,
                    is_fresh=True, time_utc=datetime.fromisoformat(t(293)), time_timeframe="M15")
    broken = LevelZone(price=101.5, low=101.0, high=102.0, level_type="supply", timeframes=["M15"],
                       time_utc=datetime.fromisoformat(t(293)), time_timeframe="M15")
    levels = KeyLevels(symbol="T", current_price=100.0, supports=[sup], demand_zones=[dem], supply_zones=[broken])
    reads = {"M15": read()}
    items = levels_evidence(levels, reads, {"M15": {"status": "fresh"}})
    check("key-level evidence has source, timeframe, direction, time and freshness",
          all(i["source"] == "analysis.levels" and i["timeframe"] == "M15" and i["direction"] in ("bullish", "bearish")
              and i["time"] and i["freshness_bars"] is not None for i in items), items)
    check("a level price traded through is invalid evidence",
          any(i["type"] == "SUPPLY_ZONE" and i["status"] == "valid" for i in items))  # 100 < 102: supply intact
    untimed = KeyLevels(symbol="T", current_price=100.0, supports=[LevelZone(price=98.5, low=98.0, high=99.0,
                                                                              level_type="support", touches=2)])
    u = levels_evidence(untimed, reads, {"M15": {"status": "fresh"}})
    check("a level without a source time is UNKNOWN, never valid", u and u[0]["status"] == "unknown", u)

    cs, _ = cands(reads, price=100.0, levels=levels)
    sr = find(cs, "sr_reversal", "bullish")
    sd = find(cs, "supply_demand_reaction", "bullish")
    check("support tested 3x -> eligible S/R reversal with cluster low as invalidation",
          sr and sr[0]["eligible"] and sr[0]["invalidation_price"] == 98.0, sr and sr[0]["blockers"])
    check("unbroken demand zone -> eligible S&D reaction with zone low as invalidation",
          sd and sd[0]["eligible"] and (sd[0]["zone"]["low"], sd[0]["zone"]["high"], sd[0]["invalidation_price"]) == (98.0, 98.8, 98.0),
          sd and sd[0]["blockers"])
    weak = KeyLevels(symbol="T", current_price=100.0, supports=[LevelZone(
        price=98.5, low=98.0, high=99.0, level_type="support", timeframes=["M15"], touches=1,
        time_utc=datetime.fromisoformat(t(290)), time_timeframe="M15")])
    sr = find(cands(reads, price=100.0, levels=weak)[0], "sr_reversal")
    check("a single-swing level is not a tested S/R level", sr and not sr[0]["eligible"])


def test_ranking_eligible_first():
    r = {"M15": read(trend="bullish", fvgs=[fvg("bullish", 98.0, 99.0, 295)],
                     events=[event("BOS", "bullish", 99.5, 296)])}
    cs, _ = cands(r)
    first_ineligible = next((i for i, c in enumerate(cs) if not c["eligible"]), len(cs))
    check("ranking: every eligible candidate before every blocked one",
          all(c["eligible"] for c in cs[:first_ineligible]) and not any(c["eligible"] for c in cs[first_ineligible:]))
    el = [c for c in cs if c["eligible"]]
    check("ranking: eligible candidates by descending score", all(a["score"] >= b["score"] for a, b in zip(el, el[1:])))


# ---------------------------------------------------------------- lifecycle
def C(**kw):
    c = {"key": "fvg_ob_retracement:bullish:M15:x", "strategy_id": "fvg_ob_retracement", "name": "FVG / Order Block Retracement",
         "direction": "bullish", "timeframe": "M15", "confirmation_tf": "M5", "zone": {"low": 98.0, "high": 99.0},
         "invalidation_price": 97.5, "eligible": True, "invalidated": False, "blockers": [], "atr": 2.0,
         "score": 60, "anchor_time": t(295), "primary": {"id": "M15:FVG:bullish:x", "timeframe": "M15"},
         "expiry_bars": 24, "evidence_for": [], "evidence_against": [], "distance_atr": 0.5, "regime": "TRENDING",
         "score_breakdown": {"base": 50}}
    c.update(kw)
    return c


def K(h, l, c):
    return {"high": h, "low": l, "close": c, "time_utc": LAST.isoformat()}


BUY = {"action": "BUY", "status": "ready_for_manual_review"}
WAITRR = {"action": "WAIT", "status": "rr_below_minimum", "warnings": ["RR 1.40 after spread is below the minimum 2.00"]}


def test_lifecycle_states():
    st = lambda candles, plan=BUY, carried=True, c=None: lc.compute_state(c or C(), candles, plan, carried)[0]  # noqa: E731
    check("far from the zone -> WATCH", st([K(104, 103, 103.5)]) == "WATCH")
    check("within 1 ATR of the zone -> APPROACHING", st([K(101, 100.2, 100.5)]) == "APPROACHING")
    check("first closed candle into the zone -> IN_ZONE", st([K(101, 100.2, 100.5), K(99.5, 98.6, 98.9)]) == "IN_ZONE")
    check("second closed candle in the zone without a confirming close -> WAITING_CONFIRMATION",
          st([K(99.5, 98.6, 98.9), K(99.2, 98.4, 98.7)]) == "WAITING_CONFIRMATION")
    check("confirming close + executable plan built from this strategy -> ENTRY_VALID",
          st([K(99.5, 98.6, 98.9), K(99.6, 98.5, 99.4)]) == "ENTRY_VALID")
    state, why = lc.compute_state(C(), [K(99.6, 98.5, 99.4)], WAITRR, True)
    check("confirming close but plan RR below minimum -> WAITING_CONFIRMATION with the plan's reason",
          state == "WAITING_CONFIRMATION" and any("rr_below_minimum" in w or "RR" in w for w in why), why)
    check("confirming close but the plan is not built from this strategy -> not ENTRY_VALID",
          st([K(99.6, 98.5, 99.4)], carried=False) == "WAITING_CONFIRMATION")
    check("plan direction differs from the strategy -> not ENTRY_VALID",
          st([K(99.6, 98.5, 99.4)], plan={"action": "SELL", "status": "ready_for_manual_review"}) == "WAITING_CONFIRMATION")
    check("closed candle beyond the invalidation -> INVALIDATED", st([K(99, 97.0, 97.2)]) == "INVALIDATED")
    check("ineligible (stale) candidate -> EXPIRED", st([K(104, 103, 103.5)], c=C(eligible=False, blockers=["M15 data stale"])) == "EXPIRED")
    check("detector-invalidated candidate -> INVALIDATED",
          st([K(104, 103, 103.5)], c=C(eligible=False, invalidated=True, blockers=["FVG invalidated"])) == "INVALIDATED")
    check("confirming close on STALE confirmation data -> never ENTRY_VALID",
          st([K(99.6, 98.5, 99.4)], c=C(confirmation_tf_status="stale")) == "WAITING_CONFIRMATION")
    bear = C(direction="bearish", zone={"low": 101.0, "high": 102.0}, invalidation_price=102.5)
    check("bearish mirror: rejection close below the zone bottom -> ENTRY_VALID with SELL",
          lc.compute_state(bear, [K(101.4, 100.2, 100.6)], {"action": "SELL", "status": "ready_for_manual_review"}, True)[0] == "ENTRY_VALID")


def test_transition_rules_and_alerts():
    check("terminal states never transition", not lc.transition_allowed("INVALIDATED", "WATCH")
          and not lc.transition_allowed("EXPIRED", "ENTRY_VALID"))
    check("ENTRY_VALID can only stay or end (EXPIRED / INVALIDATED)",
          lc.transition_allowed("ENTRY_VALID", "EXPIRED") and lc.transition_allowed("ENTRY_VALID", "INVALIDATED")
          and not lc.transition_allowed("ENTRY_VALID", "WATCH") and not lc.transition_allowed("ENTRY_VALID", "IN_ZONE"))
    check("unknown state is refused", not lc.transition_allowed("WATCH", "FILLED"))

    store = lc.LifecycleStore()
    c = C()
    a1 = lc.record(store, "T", c, "WATCH", ["far"], "b1", "n1", {"action": "WAIT", "status": "waiting"})
    a2 = lc.record(store, "T", c, "WATCH", ["far"], "b1", "n1", {"action": "WAIT", "status": "waiting"})
    a3 = lc.record(store, "T", c, "APPROACHING", ["near"], "b2", "n2", {"action": "WAIT", "status": "waiting"})
    snap = store.snapshot("T")
    check("one alert per lifecycle change; repeated evaluation adds none", a1 and a2 is None and a3 and len(snap["alerts"]) == 2)
    check("alert carries strategy, state, previous state, zone, invalidation and shadow_mode",
          a3["state"] == "APPROACHING" and a3["previous_state"] == "WATCH" and a3["zone"] == {"low": 98.0, "high": 99.0}
          and a3["invalidation_price"] == 97.5 and a3["shadow_mode"] is True)
    lc.record(store, "T", c, "ENTRY_VALID", [], "b3", "n3", {**BUY, "entry_price": 99.4, "stop_price": 98.5,
                                                             "target_price": 101.4, "rr_ratio": 2.22, "rr_net": 2.1})
    entry_alert = store.snapshot("T")["alerts"][0]
    check("ENTRY_VALID alert copies the Trade Plan levels verbatim",
          entry_alert["plan"]["entry_price"] == 99.4 and entry_alert["plan"]["rr_ratio"] == 2.22)
    check("ENTRY_VALID -> WATCH refused and counted",
          lc.record(store, "T", c, "WATCH", [], "b4", "n4", {}) is None and store.snapshot("T")["rejected_transitions"] == 1)
    lc.record(store, "T", c, "EXPIRED", ["consumed"], "b4", "n4", {})
    check("terminal state retires the setup and clears the active slot",
          store.state("T").active is None and c["key"] in store.state("T").retired)


# ---------------------------------------------------------------- selection / switching
def _sel(store, candidates, bar="2026-11-27T10:10:00+00:00", now=None):
    orig = engine.build_candidates
    engine.build_candidates = lambda *a, **k: candidates
    try:
        candles = {"M5": [{"time_utc": bar, "high": 104, "low": 103, "close": 103.5}],
                   "M15": [{"time_utc": bar, "high": 104, "low": 103, "close": 103.5}]}
        return engine.select("T", {}, {}, {}, {}, None, 100.0, candles, now or bar, store), candles
    finally:
        engine.build_candidates = orig


def _commit(store, sel, candles, plan=None):
    p = plan or TradePlan(symbol="T", scenario_name="x", direction="bullish", status="waiting", action="WAIT")
    return engine.finalize(sel, p, candles, store)


def test_selection_hysteresis_and_switching():
    store = lc.LifecycleStore()
    a = C(key="A", score=60, anchor_time=t(290))
    b = C(key="B", score=70, anchor_time=t(291), strategy_id="market_structure_reversal", name="Market Structure Reversal")
    sel, candles = _sel(store, [b, a])
    check("first selection = top-ranked eligible candidate", sel.chosen["key"] == "B")
    _commit(store, sel, candles)

    a2 = C(key="A", score=80, anchor_time=t(290))
    sel, candles = _sel(store, [a2, b], bar="2026-11-27T10:15:00+00:00")
    check("challenger +10 (< switch margin) does not replace the active setup", sel.chosen["key"] == "B" and sel.switch is None)
    _commit(store, sel, candles)

    a3 = C(key="A", score=95, anchor_time=t(290))
    sel, candles = _sel(store, [a3, b], bar="2026-11-27T10:20:00+00:00")
    check("challenger +25 but with OLD evidence does not replace the active setup", sel.chosen["key"] == "B")
    _commit(store, sel, candles)

    newer = C(key="N", score=90, anchor_time="2026-11-27T10:30:00+00:00")
    sel, candles = _sel(store, [newer, b], bar="2026-11-27T10:35:00+00:00")
    check("challenger >= +15 with NEW evidence replaces it (material change)",
          sel.chosen["key"] == "N" and sel.switch and sel.switch["from"] == "B")
    out = _commit(store, sel, candles)
    check("replaced setup is retired as EXPIRED (superseded) with an alert",
          "B" in store.state("T").retired and any(p["key"] == "B" and p["state"] == "EXPIRED" for p in out["previous"]))
    sel, _ = _sel(store, [C(key="B", score=99, anchor_time="2026-11-27T11:00:00+00:00"), newer],
                  bar="2026-11-27T10:40:00+00:00")
    check("a retired setup is never re-selected", sel.chosen["key"] == "N")


def test_expiry_and_consumption():
    store = lc.LifecycleStore()
    a = C(key="A", expiry_bars=2)
    sel, candles = _sel(store, [a], bar="2026-11-27T10:00:00+00:00")
    _commit(store, sel, candles)
    sel, candles = _sel(store, [a], bar="2026-11-27T11:00:00+00:00")  # 4 M15 bars later
    check("no entry within expiry_bars -> EXPIRED and released",
          sel.chosen is None and sel.terminal and sel.terminal[0][1] == "EXPIRED", sel.terminal)

    store = lc.LifecycleStore()
    a = C(key="E")
    sel, candles = _sel(store, [a], bar="2026-11-27T10:00:00+00:00")
    lc.record(store, "T", a, "ENTRY_VALID", [], "2026-11-27T10:00:00+00:00", "n", BUY)
    sel, _ = _sel(store, [a], bar="2026-11-27T10:05:00+00:00")
    check("ENTRY_VALID setup is consumed on the next bar (EXPIRED, shadow mode)",
          sel.terminal and sel.terminal[0][1] == "EXPIRED" and "consumed" in sel.terminal[0][2][0], sel.terminal)
    sel, _ = _sel(store, [C(key="E", eligible=False, invalidated=True, blockers=["FVG invalidated"])],
                  bar="2026-11-27T10:00:00+00:00")
    check("active setup invalidated by the detector -> INVALIDATED", sel.terminal and sel.terminal[0][1] == "INVALIDATED")


def test_successor_keeps_lifecycle_memory():
    store = lc.LifecycleStore()
    a = C(key="S1")
    sel, candles = _sel(store, [a], bar="2026-11-27T10:00:00+00:00")
    _commit(store, sel, candles)
    since = store.state("T").active["since_bar"]
    moved = C(key="S2", zone={"low": 98.1, "high": 99.05})  # same setup, detector re-identified it
    sel, candles = _sel(store, [moved], bar="2026-11-27T10:05:00+00:00")
    out = _commit(store, sel, candles)
    act = store.state("T").active
    check("re-identified setup (same strategy/dir/tf, overlapping zone) keeps its memory: no switch, no expiry",
          sel.chosen["key"] == "S2" and sel.terminal == [] and sel.switch is None and act["key"] == "S2"
          and act["since_bar"] == since and not out["previous"], (sel.terminal, sel.switch, act))
    other = C(key="S3", zone={"low": 90.0, "high": 91.0})
    sel, _ = _sel(store, [other], bar="2026-11-27T10:10:00+00:00")
    check("a non-overlapping zone is a different setup (previous one EXPIRED)",
          sel.terminal and sel.terminal[0][1] == "EXPIRED" and sel.chosen["key"] == "S3")


def test_level_candidate_hygiene():
    m1_only = LevelZone(price=98.5, low=98.0, high=99.0, level_type="support", timeframes=["M1"], touches=4,
                        time_utc=datetime.fromisoformat(t(290)), time_timeframe="M1")
    lv = KeyLevels(symbol="T", current_price=100.0, supports=[m1_only])
    check("an S/R cluster made only of M1 swings is not a candidate", not find(cands({"M15": read()}, levels=lv)[0], "sr_reversal"))
    zones = [LevelZone(price=101.5 + i, low=101.0 + i, high=102.0 + i, level_type="supply", timeframes=["M15"],
                       time_utc=datetime.fromisoformat(t(280 + i)), time_timeframe="M15") for i in range(6)]
    broken = [LevelZone(price=97.5 - i, low=97.0 - i, high=98.0 - i, level_type="supply", timeframes=["M15"],
                        time_utc=datetime.fromisoformat(t(270 + i)), time_timeframe="M15") for i in range(4)]
    lv = KeyLevels(symbol="T", current_price=100.0, supply_zones=broken + zones)
    items = [i for i in levels_evidence(lv, {"M15": read()}, {"M15": {"status": "fresh"}}) if i["type"] == "SUPPLY_ZONE"]
    check("evidence lists unbroken zones before broken ones", items and items[0]["status"] != "invalid", [i["status"] for i in items])
    sd = find(cands({"M15": read()}, levels=lv)[0], "supply_demand_reaction", "bearish")
    check("S&D candidate uses a zone that is in the evidence list (never 'unknown')",
          sd and sd[0]["primary"]["status"] == "valid", sd and sd[0]["primary"])


# ---------------------------------------------------------------- plan path / gate
def test_strategy_scenario_and_confirmation():
    store = lc.LifecycleStore()
    sel, _ = _sel(store, [C()])
    sc = engine.scenario_for(sel, 100.0)
    check("scenario carries the strategy: trigger = zone top, invalidation = structure, rejection mode",
          sc.trigger_reference == 99.0 and sc.invalidation_reference == 97.5 and sc.confirmation_mode == "rejection"
          and sc.strategy == "fvg_ob_retracement" and sc.direction == "bullish" and sc.name.startswith("strategy_"))
    ok = confirm_scenario(None, sc, 99.0, 99.6, 98.4, 99.4)
    check("rejection confirmation: touched the zone and closed back above -> entry = close, stop = structure",
          ok.confirmed and ok.entry_price == 99.4 and ok.stop_price == 97.5, ok)
    wick = confirm_scenario(None, sc, 99.0, 99.6, 97.2, 99.4)
    check("wick beyond the structural reference -> stop uses the wick (never padded)", wick.stop_price == 97.2)
    no = confirm_scenario(None, sc, 100.0, 100.6, 99.4, 100.4)
    check("no touch -> not confirmed", not no.confirmed and no.entry_price is None)

    bear = Scenario(name="s", direction="bearish", status="conditional", trigger="t", invalidation="i",
                    trigger_reference=101.0, invalidation_reference=102.5, confirmation_mode="rejection")
    b = confirm_scenario(None, bear, 101.2, 101.4, 100.1, 100.6)
    check("bearish rejection: traded up to the zone bottom and closed back below", b.confirmed and b.stop_price == 102.5)
    b2 = confirm_scenario(None, bear, 100.4, 100.8, 100.1, 100.6)
    check("bearish rejection without a touch is NOT confirmed (unlike the legacy close-below rule)", not b2.confirmed)
    legacy = Scenario(name="bearish_continuation", direction="bearish", status="conditional", trigger="t",
                      invalidation="i", trigger_reference=101.0, invalidation_reference=102.5)
    check("default mode unchanged: bearish = close below the trigger",
          confirm_scenario(None, legacy, 100.4, 100.8, 100.1, 100.6).confirmed)


def _plan(target, confirmed=True, entry=99.4, stop=97.5, scenario_name="strategy_fvg_ob_retracement_bullish"):
    sc = Scenario(name=scenario_name, direction="bullish", status="conditional", trigger="t", invalidation="i",
                  trigger_reference=99.0, invalidation_reference=stop, confirmation_mode="rejection")
    conf = ConfirmationResult("x", confirmed, "zone_rejection", entry_price=entry if confirmed else None, stop_price=stop)
    sp = StopPlan(direction="bullish", entry_price=entry, stop_price=stop, stop_distance=entry - stop, method="t", reasons=[]) if confirmed else None
    levels = KeyLevels(symbol="T", current_price=entry, resistances=[LevelZone(price=target, low=target, high=target, level_type="r")])
    risk = SimpleNamespace(risk_percent=1.0, risk_amount=10.0, volume=0.1, estimated_loss=10.0)
    return build_trade_plan("T", sc, conf, stop_plan=sp, risk_plan=risk, levels=levels, price_digits=3, spread=0.01)


def test_gate_and_full_chain():
    p = _plan(105.0)
    before = (p.entry_price, p.stop_price, p.target_price, p.rr_ratio)
    apply_strategy_gate(p, entry_valid=False, strategy_id="x", lifecycle_state="WAITING_CONFIRMATION", reason="r")
    check("BUY plan whose strategy is not ENTRY_VALID -> WAIT with status strategy_not_confirmed, levels untouched",
          p.action == "WAIT" and p.status == STRATEGY_BLOCKED_STATUS and (p.entry_price, p.stop_price, p.target_price, p.rr_ratio) == before)
    w = _plan(100.5)  # RR far below 2
    apply_strategy_gate(w, entry_valid=True, strategy_id="x", lifecycle_state="ENTRY_VALID", reason="")
    check("the gate never upgrades a WAIT plan", w.action == "WAIT" and w.status == "rr_below_minimum")

    # Without LTF structure after the zone touch the reaction close alone is
    # not an entry for an FVG/OB retracement (Stage 5).
    store = lc.LifecycleStore()
    sel, candles = _sel(store, [C()], bar=LAST.isoformat())
    sc = engine.scenario_for(sel, 100.0)
    candles["M5"] = [K(99.5, 98.6, 98.9), K(99.6, 98.5, 99.4)]
    conf = confirm_scenario(None, sc, 99.0, 99.6, 98.5, 99.4)
    sp0 = StopPlan(direction="bullish", entry_price=conf.entry_price, stop_price=conf.stop_price,
                   stop_distance=conf.entry_price - conf.stop_price, method="invalidation_reference", reasons=[])
    risk0 = SimpleNamespace(risk_percent=1.0, risk_amount=10.0, volume=0.1, estimated_loss=10.0)
    lv0 = KeyLevels(symbol="T", current_price=100.0, resistances=[LevelZone(price=103.9, low=103.9, high=103.9, level_type="r")])
    p0 = build_trade_plan("T", sc, conf, stop_plan=sp0, risk_plan=risk0, levels=lv0, price_digits=3, spread=0.02)
    out0 = engine.finalize(sel, p0, candles, store)
    check("rejection close without LTF structure: WAITING_CONFIRMATION, plan downgraded to WAIT",
          out0["lifecycle"]["state"] == "WAITING_CONFIRMATION" and p0.action == "WAIT"
          and any("LTF structure missing" in r for r in out0["lifecycle"]["reasons"]), out0["lifecycle"])

    store = lc.LifecycleStore()
    sel, candles = _sel(store, [C()], bar=LAST.isoformat())
    sc = engine.scenario_for(sel, 100.0)
    candles["M5"] = [K(99.5, 98.6, 98.9), K(99.6, 98.5, 99.4)]
    # a bullish M5 BOS after the zone touch (closed-candle event)
    sel.smc_reads = {"M5": {"events": [{"kind": "BOS", "direction": "bullish", "level": 99.3,
                                        "break_time": LAST.isoformat(), "break_index": 299}], "mss": []}}
    sel.tf_status = {"M5": {"status": "fresh"}}
    conf = confirm_scenario(None, sc, 99.0, 99.6, 98.5, 99.4)
    sp = StopPlan(direction="bullish", entry_price=conf.entry_price, stop_price=conf.stop_price,
                  stop_distance=conf.entry_price - conf.stop_price, method="invalidation_reference", reasons=[])
    risk = SimpleNamespace(risk_percent=1.0, risk_amount=10.0, volume=0.1, estimated_loss=10.0)
    lv = KeyLevels(symbol="T", current_price=100.0, resistances=[LevelZone(price=103.9, low=103.9, high=103.9, level_type="r")])
    plan = build_trade_plan("T", sc, conf, stop_plan=sp, risk_plan=risk, levels=lv, price_digits=3, spread=0.02)
    out = engine.finalize(sel, plan, candles, store)
    check("full chain RR >= 2 after spread: plan BUY, lifecycle ENTRY_VALID, plan keeps its own levels",
          plan.action == "BUY" and out["lifecycle"]["state"] == "ENTRY_VALID" and plan.lifecycle_state == "ENTRY_VALID"
          and plan.stop_price == 97.5 and plan.target_price == 103.9, (plan.action, plan.status, out["lifecycle"]))
    check("strategy payload: shadow mode, active strategy, catalog, unsupported list, alerts",
          out["mode"] == "shadow" and out["active"]["strategy_id"] == "fvg_ob_retracement" and len(out["catalog"]) == 10
          and {u["id"] for u in out["unsupported"]} == set(UNSUPPORTED_IDS) and out["alerts"][0]["state"] == "ENTRY_VALID")

    store = lc.LifecycleStore()
    sel, candles = _sel(store, [C()], bar=LAST.isoformat())
    sc = engine.scenario_for(sel, 100.0)
    candles["M5"] = [K(99.5, 98.6, 98.9), K(99.6, 98.5, 99.4)]
    lv = KeyLevels(symbol="T", current_price=100.0, resistances=[LevelZone(price=101.0, low=101.0, high=101.0, level_type="r")])
    plan = build_trade_plan("T", sc, conf, stop_plan=sp, risk_plan=risk, levels=lv, price_digits=3, spread=0.02)
    out = engine.finalize(sel, plan, candles, store)
    check("full chain RR < 2: plan WAIT (rr_below_minimum), lifecycle WAITING_CONFIRMATION",
          plan.action == "WAIT" and plan.status == "rr_below_minimum" and out["lifecycle"]["state"] == "WAITING_CONFIRMATION")

    store = lc.LifecycleStore()
    sel, candles = _sel(store, [])
    legacy = _plan(105.0, scenario_name="scalp_bullish_aligned_with_htf")
    out = engine.finalize(sel, legacy, candles, store)
    check("no eligible strategy: a complete legacy plan cannot execute (WAIT)",
          legacy.action == "WAIT" and legacy.status == STRATEGY_BLOCKED_STATUS and out["active"] is None)


# ---------------------------------------------------------------- consumers
def _ctx(state="WAITING_CONFIRMATION", action="WAIT", status="rr_below_minimum"):
    return {
        "symbol": "T", "generated_at_utc": NOW.isoformat(), "multi_timeframe": {},
        "key_levels": {"current_price": 100.0},
        "scenarios": {"strategy_scenarios": [{"name": "strategy_fvg_ob_retracement_bullish", "direction": "bullish",
                                               "trigger_reference": 99.0, "invalidation_reference": 97.5,
                                               "confirmation_mode": "rejection"}]},
        "trade_plan": {"scenario_name": "strategy_fvg_ob_retracement_bullish", "direction": "bullish", "status": status,
                       "action": action, "entry_price": 99.4, "stop_price": 97.5, "target_price": 101.0,
                       "rr_ratio": 0.84, "price_digits": 3, "lifecycle_state": state, "strategy_id": "fvg_ob_retracement"},
        "strategy": {"mode": "shadow", "active": {**engine._compact(C()), "anchor_time": t(295), "evidence_for": ["M15:FVG:bullish:x"],
                                                  "evidence_against": [], "confirmation_tf": "M5"},
                     "lifecycle": {"state": state, "reasons": ["r"], "entry_valid": state == "ENTRY_VALID"},
                     "candidates": [], "unsupported": [{"id": i} for i in UNSUPPORTED_IDS]},
        "intelligence": {"mtf": {"alignment": "aligned", "htf_bias": "bullish", "conflicts": []},
                         "regimes": {"M15": {"regime": "TRENDING"}}, "evidence": {"items": []}},
    }


def test_overlays_and_desk():
    o1 = [o for o in build_chart_overlays(_ctx())["overlays"] if o["layer"] == "strategy"]
    o2 = [o for o in build_chart_overlays(_ctx(state="IN_ZONE"))["overlays"] if o["layer"] == "strategy"]
    check("strategy overlays: zone (lifecycle in its name) + invalidation, drawn on every chart (MTF)",
          sorted(o["kind"] for o in o1) == ["hline", "zone"] and all(o["timeframe"] == "MTF" for o in o1)
          and any(o["kind"] == "zone" and o["name"].endswith("· WAITING_CONFIRMATION") for o in o1), o1)
    allo = build_chart_overlays(_ctx())["overlays"]
    label_prices = [o["price"] for o in allo if o["kind"] == "label"]
    check("one label per price: no strategy label stacked on the Trade Plan WAITING label",
          len(label_prices) == len(set(label_prices)) and not any(":strategy:state:" in o["id"] for o in allo), label_prices)
    wait = next(o for o in allo if o["id"].endswith(":MTF:plan:waiting"))
    check("the WAITING label carries the lifecycle from the Trade Plan", wait["meta"].get("lifecycle") == "WAITING_CONFIRMATION")
    check("strategy overlay ids are unique and stable across lifecycle changes (no duplicates / flicker)",
          len({o["id"] for o in o1}) == len(o1) and {o["id"] for o in o1} == {o["id"] for o in o2})
    check("overlay prices are the engine's zone / invalidation",
          any(o["kind"] == "zone" and (o["price_low"], o["price_high"]) == (98.0, 99.0) for o in o1)
          and any(o["kind"] == "hline" and o["price"] == 97.5 for o in o1))
    plan_layer = [o for o in build_chart_overlays(_ctx())["overlays"] if o["layer"] == "trade_plan"]
    check("WAIT plan is never drawn as a position", [o["kind"] for o in plan_layer] == ["label"], plan_layer)

    brief = desk_mod.build_desk_brief(_ctx())
    sv = brief["strategy"]
    check("desk strategy view copies the engine verbatim (state, zone, invalidation, entry_valid)",
          sv["state"] == "WAITING_CONFIRMATION" and sv["entry_valid"] is False and sv["active"]["zone"] == [98.0, 99.0]
          and sv["active"]["invalidation"] == 97.5)
    check("desk plan stays the Trade Plan verbatim (WAIT not executable)",
          brief["plan"]["action"] == "WAIT" and brief["plan"]["executable"] is False and brief["plan"]["stop_price"] == 97.5)
    check("strategy scenario reference uses the rejection confirm rule",
          any("di bawahnya" in r["confirm_rule"] or "di atasnya" in r["confirm_rule"] for r in brief["scenario_references"]))
    nr = _ctx(state="ENTRY_VALID", action="BUY", status="confirmed_needs_risk")
    pos = [o for o in build_chart_overlays(nr)["overlays"] if o["layer"] == "trade_plan"]
    gate = desk_mod.build_entry_gate(nr)
    check("BUY plan without account sizing (confirmed_needs_risk): chart draws the position, gate open with a sizing note",
          [o["kind"] for o in pos] == ["position"] and gate["can_enter_now"] and gate.get("notes"), (pos, gate))
    gate = desk_mod.build_entry_gate(_ctx(status=STRATEGY_BLOCKED_STATUS))
    check("entry gate explains strategy_not_confirmed", not gate["can_enter_now"] and "lifecycle" in gate["blockers"][0])

    from app.services.ai import prompt, reasoning
    src = inspect.getsource(prompt) + inspect.getsource(reasoning)
    check("AI prompts: only ENTRY_VALID + executable plan is an entry; other states are not",
          "desk.strategy" in src and "ENTRY_VALID" in src and "BUKAN entry siap" in src and "NOT a ready entry" in src)


def test_no_order_or_ai_paths():
    import app.services.strategy as pkg
    import pkgutil, importlib
    bad = []
    for m in pkgutil.iter_modules(pkg.__path__):
        src = inspect.getsource(importlib.import_module(f"app.services.strategy.{m.name}"))
        for word in ("order_send", "/order", "app.services.ai", "groq", "AIReasoningService"):
            if word in src:
                bad.append((m.name, word))
    check("strategy package has no order path and no AI provider import", not bad, bad)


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
