"""Stage 2 intelligence tests: evidence, displacement, MSS, kill zone, regime, MTF.

Fixed OHLC fixtures only (no market data, no network, no LLM).
Run inside the backend container:  python test_intelligence.py
"""

import json
from datetime import datetime, timedelta, timezone

from app.services.ai.desk import killzone as desk_killzone
from app.services.strategy.evidence import STALE_AFTER_BARS, build_evidence, timeframe_status
from app.services.strategy.mtf_context import build_mtf_context
from app.services.strategy.regime import (
    EXPANSION_ATR_RATIO,
    MIN_CANDLES,
    RECENT_EVENT_BARS,
    classify_regime,
)
from app.services.technical.sessions import kill_zone, timestamps_verified
from app.services.technical.smc import SMCConfig, analyze

T0 = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def t(i, minutes=5):
    return (T0 + timedelta(minutes=minutes * i)).isoformat()


def bars(rows, minutes=5, start=0):
    return [{"time_utc": t(start + i, minutes), "open": o, "high": h, "low": lo, "close": c}
            for i, (o, h, lo, c) in enumerate(rows)]


def zigzag(anchors, steps=4, d=0.2, wick=0.05, minutes=5):
    rows, prev = [], anchors[0]
    for i in range(1, len(anchors)):
        last = i == len(anchors) - 1
        peak = not last and anchors[i] > anchors[i - 1]
        target = anchors[i] if last else (anchors[i] - d if peak else anchors[i] + d)
        start = prev
        for k in range(1, steps + 1):
            c = start + (target - start) * k / steps
            o = prev
            h, lo = max(o, c) + wick, min(o, c) - wick
            if k == steps and not last:
                h, lo = (anchors[i], lo) if peak else (h, anchors[i])
            rows.append((round(o, 6), round(h, 6), round(lo, 6), round(c, 6)))
            prev = c
    return bars(rows, minutes)


# Long downtrend (bearish BOS chain, >= 50 candles), last LH 104, LL 98.5,
# rally to 101.5; then
#   bar N:   SSL sweep (wick 98.2 below the 98.5 low, close back above),
#   bar N+1: bullish displacement closing 105.0 above the LH 104 -> CHoCH.
DOWN = [122, 116, 119, 113, 116, 110, 113, 107, 110, 104, 107, 101, 104, 98.5, 101.5]
SWEEP = (101.3, 101.6, 98.2, 100.8)
DISP = (100.9, 105.2, 100.8, 105.0)
N = len(zigzag(DOWN))  # index of the sweep bar


def mss_series(sweep=SWEEP, disp=DISP):
    rows = zigzag(DOWN)
    n = len(rows)
    rows += bars([sweep, disp], start=n)
    return rows


# ---------------------------------------------------------------- displacement
def test_displacement_measurable_criteria():
    quiet = [(100 + i * 0.01, 100.31 + i * 0.01, 99.99 + i * 0.01, 100.3 + i * 0.01) for i in range(20)]  # body 0.3, range 0.32
    good = (100.5, 102.65, 100.45, 102.5)     # body 2.0 (6.7x avg), range 2.2 -> body ratio 0.91
    wicky = (100.5, 104.0, 99.0, 102.5)       # body 2.0 but range 5.0 -> ratio 0.4
    small = (100.5, 100.95, 100.45, 100.9)    # body 0.4 (1.3x avg)
    for name, candle, expect in (("body-dominant 6.7x average body", good, True),
                                 ("big body but long wicks (body/range 0.4 < 0.6)", wicky, False),
                                 ("body only 1.3x average (< 1.5x)", small, False)):
        r = analyze(bars(quiet + [candle]), "M5")
        hit = [d for d in r["displacements"] if d["time"] == t(20)]
        check(f"displacement: {name} -> {'detected' if expect else 'not detected'}", bool(hit) == expect, r["displacements"])
    r = analyze(bars(quiet + [good]), "M5")
    d = r["displacements"][-1]
    check("displacement strength is measured (body vs average, body ratio, body/ATR)",
          d["body_vs_avg"] >= 1.5 and d["body_ratio"] >= 0.6 and d["body_atr"] is not None, d)
    check("fewer than 14 prior candles -> no displacement judgement", analyze(bars(quiet[:10] + [good]), "M5")["displacements"] == [])
    gap = quiet + [good, (102.9, 103.4, 102.8, 103.2)]  # c3 low 102.8 > c1 high 100.45 -> FVG with the displacement as middle
    d = next(x for x in analyze(bars(gap), "M5")["displacements"] if x["time"] == t(20))
    check("displacement flags that it formed an FVG", d["created_fvg"] is True, d)


# ---------------------------------------------------------------- MSS
def test_mss_is_a_strict_subset_of_choch():
    r = analyze(mss_series(), "M5")
    choch = [e for e in r["events"] if e["kind"] == "CHoCH"]
    check("fixture: the displacement candle closes a bullish CHoCH above the LH 104",
          choch and choch[-1]["direction"] == "bullish" and choch[-1]["level"] == 104 and choch[-1]["break_time"] == t(N + 1), r["events"])
    m = r["mss"]
    check("CHoCH + prior SSL sweep + displacement -> bullish MSS",
          len(m) == 1 and m[0]["direction"] == "bullish" and m[0]["sweep_side"] == "SSL" and m[0]["sweep_level"] == 98.5
          and m[0]["sweep_time"] == t(N) and m[0]["displacement_time"] == t(N + 1), m)

    no_sweep = analyze(mss_series(sweep=(101.3, 101.6, 98.8, 100.8)), "M5")  # low 98.8 stays above 98.5
    check("same CHoCH without a liquidity sweep -> NOT an MSS",
          any(e["kind"] == "CHoCH" for e in no_sweep["events"]) and no_sweep["mss"] == [], no_sweep["mss"])

    slow = mss_series()[:-1] + bars([(100.8, 101.6, 100.7, 101.5), (101.5, 102.4, 101.4, 102.3),
                                     (102.3, 103.4, 102.2, 103.3), (103.3, 104.4, 103.2, 104.3)], start=N + 1)
    s = analyze(slow, "M5")
    check("gradual break without a displacement candle -> CHoCH but NOT an MSS",
          any(e["kind"] == "CHoCH" and e["direction"] == "bullish" for e in s["events"]) and s["mss"] == [], (s["events"], s["mss"]))

    tight = analyze(mss_series(), "M5", config=SMCConfig(mss_sweep_lookback=0))
    check("sweep outside the lookback window -> NOT an MSS", tight["mss"] == [])
    kinds = {e["break_time"]: e["kind"] for e in r["events"]}
    check("every MSS sits on a CHoCH break (a BOS continuation is never an MSS)",
          r["mss"] and all(kinds.get(mm["break_time"]) == "CHoCH" for mm in r["mss"]), (kinds, r["mss"]))


# ---------------------------------------------------------------- kill zone (verified tz)
def test_kill_zone_dst_and_verification():
    def kz(at):
        at = datetime.fromisoformat(at)
        return kill_zone(at, at - timedelta(minutes=2))  # fresh M1 bar -> verified
    w = kz("2026-01-15T14:00:00+00:00")
    check("winter: 14:00 UTC = 09:00 New York (UTC-5) -> NY AM, valid", w["active"] == "NY AM" and w["ny_time"] == "09:00" and w["ny_utc_offset"] == "-0500" and w["status"] == "valid", w)
    check("winter: 13:00 UTC = 08:00 NY -> outside kill zones", kz("2026-01-15T13:00:00+00:00")["active"] is None)
    s = kz("2026-07-15T13:00:00+00:00")
    check("summer: 13:00 UTC = 09:00 New York (UTC-4) -> NY AM", s["active"] == "NY AM" and s["ny_utc_offset"] == "-0400", s)
    check("DST switch day+1 (2026-03-09): 12:45 UTC = 08:45 EDT -> NY AM", kz("2026-03-09T12:45:00+00:00")["active"] == "NY AM")
    check("London Open 02:00-05:00 NY (07:30 UTC winter)", kz("2026-01-15T07:30:00+00:00")["active"] == "London Open")
    at = datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc)
    stale = kill_zone(at, at - timedelta(hours=3))
    check("M1 candle 3 h old (market closed / lagging) -> unsupported, not used as evidence", stale["status"] == "unsupported", stale)
    ahead = kill_zone(at, at + timedelta(hours=2))
    check("candle time ahead of analysis time (broker server time) -> unsupported", ahead["status"] == "unsupported" and "not UTC" in ahead["reason"], ahead)
    check("no M1 time -> unsupported", kill_zone(at, None)["status"] == "unsupported")
    check("verification helper: fresh bar verified", timestamps_verified(at, at - timedelta(minutes=1))[0] is True)
    mismatch = []
    cur = datetime(2026, 1, 1, tzinfo=timezone.utc)
    while cur < datetime(2027, 1, 1, tzinfo=timezone.utc):
        a = kill_zone(cur, cur - timedelta(minutes=1))["active"]
        b = desk_killzone(cur.isoformat())["active"]
        if a != b:
            mismatch.append((cur.isoformat(), a, b))
        cur += timedelta(minutes=97)  # irregular step walks every hour of day across the year
    check("verified IANA kill zone == existing desk kill zone across all of 2026 (incl. DST switches)", not mismatch, mismatch[:3])


# ---------------------------------------------------------------- evidence
def test_evidence_items_statuses_and_fields():
    rows = mss_series()
    read = analyze(rows, "M5", current_price=105.0)
    now = datetime.fromisoformat(rows[-1]["time_utc"]) + timedelta(minutes=6)
    ev = build_evidence({"M5": read}, now)
    by_type = {}
    for it in ev["items"]:
        by_type.setdefault(it["type"], []).append(it)
    check("evidence types from detectors present (CHoCH, BOS, MSS, DISPLACEMENT, LIQUIDITY_SWEEP)",
          {"CHoCH", "BOS", "MSS", "DISPLACEMENT", "LIQUIDITY_SWEEP"} <= set(by_type), sorted(by_type))
    mss = by_type["MSS"][0]
    check("MSS evidence carries tf, time, price, status, freshness, source, invalidation",
          mss["timeframe"] == "M5" and mss["time"] == t(N + 1) and mss["price"] == 104 and mss["status"] == "valid"
          and mss["freshness_bars"] == 0 and mss["source"] == "technical.smc" and mss["invalidation"]["price"] == 104, mss)
    check("evidence ids are unique", len({i["id"] for i in ev["items"]}) == len(ev["items"]))
    check("unsupported detectors listed explicitly",
          {i["type"] for i in ev["items"] if i["status"] == "unsupported" and i["source"] is None} == {"IFVG", "BPR", "BREAKER_BLOCK", "OTE", "CHANNEL", "FLAG"})
    text = json.dumps(ev).lower()
    check("no probability / confidence values anywhere", "probab" not in text and "confidence" not in text)
    check("timeframe status fresh for a just-closed series", ev["timeframes"]["M5"]["status"] == "fresh", ev["timeframes"])

    later = now + timedelta(minutes=5 * 10)
    ev_stale = build_evidence({"M5": read}, later)
    check("timeframe data 10 bars behind -> stale, and its events are 'stale' not 'valid'",
          ev_stale["timeframes"]["M5"]["status"] == "stale"
          and all(i["status"] != "valid" for i in ev_stale["items"] if i["timeframe"] == "M5"), ev_stale["timeframes"])

    old = dict(read)
    old["events"] = [dict(e, break_index=e["break_index"] - STALE_AFTER_BARS - 5) for e in read["events"]]
    old_ev = [i for i in build_evidence({"M5": old}, now)["items"] if i["type"] in ("BOS", "CHoCH")]
    check(f"structure event older than {STALE_AFTER_BARS} bars -> stale", old_ev and all(i["status"] == "stale" for i in old_ev), old_ev[:1])


def test_evidence_invalid_zones_and_missing_data():
    rows = bars([(100.0, 101.0, 99.5, 100.8), (100.8, 103.0, 100.7, 102.9), (102.9, 103.5, 102.0, 103.3),
                 (103.3, 103.4, 100.9, 101.4)])  # bullish FVG 101.0-102.0, then filled
    read = analyze(rows, "M5")
    read["candles_used"] = 60  # mark the tiny fixture as sufficient so its items are emitted
    ev = build_evidence({"M5": read}, datetime.fromisoformat(rows[-1]["time_utc"]) + timedelta(minutes=6))
    fvg = next(i for i in ev["items"] if i["type"] == "FVG")
    check("filled FVG -> evidence status invalid with the reason", fvg["status"] == "invalid" and "filled" in fvg["reason"], fvg)
    empty = build_evidence({"H4": {"candles_used": 0}, "H1": {"candles_used": 20, "last_closed_time": t(0)}}, T0)
    check("missing / insufficient timeframes produce NO evidence items (missing is never positive)",
          empty["timeframes"]["H4"]["status"] == "missing" and empty["timeframes"]["H1"]["status"] == "insufficient"
          and not [i for i in empty["items"] if i["timeframe"] in ("H4", "H1")], empty["timeframes"])
    check("timeframe_status: None read -> missing", timeframe_status(None, "M5", T0)["status"] == "missing")


# ---------------------------------------------------------------- regime
def _read(labels, events=None, atr=1.0, base=1.0, n=200, state="equilibrium"):
    return {"candles_used": n, "swings": [{"label": lb} for lb in labels], "atr": atr, "atr_baseline": base,
            "events": events or [], "dealing_range": {"state": state, "low": 1, "high": 2}}


def ev_(kind, direction, bars_ago, n=200):
    return {"kind": kind, "direction": direction, "break_index": n - 1 - bars_ago}


def test_regime_boundaries():
    check("UNKNOWN: no data", classify_regime(None)["regime"] == "UNKNOWN")
    check(f"UNKNOWN: {MIN_CANDLES - 1} candles", classify_regime(_read(["HH", "HL", "HH", "HL"], n=MIN_CANDLES - 1))["regime"] == "UNKNOWN")
    check("UNKNOWN: only 3 labeled swings", classify_regime(_read(["HH", "HL", "HH"]))["regime"] == "UNKNOWN")
    check("UNKNOWN: no ATR baseline", classify_regime(_read(["HH", "HL", "HH", "HL"], base=None))["regime"] == "UNKNOWN")
    trend_ev = [ev_("BOS", "bullish", 5)]
    check(f"ATR ratio {EXPANSION_ATR_RATIO} -> VOLATILE", classify_regime(_read(["HH", "HL", "HH", "HL"], trend_ev, atr=1.5))["regime"] == "VOLATILE")
    check("ATR ratio 1.49 -> not VOLATILE (TRENDING here)", classify_regime(_read(["HH", "HL", "HH", "HL"], trend_ev, atr=1.49))["regime"] == "TRENDING")
    r = classify_regime(_read(["LH", "HL", "HH", "HL"], trend_ev))
    check("3/4 bullish swings + bullish BOS -> TRENDING bullish", r["regime"] == "TRENDING" and r["direction"] == "bullish", r)
    check("2/4 bullish swings -> not TRENDING", classify_regime(_read(["LH", "LL", "HH", "HL"], trend_ev))["regime"] != "TRENDING")
    check("bullish swings but latest event bearish -> not TRENDING",
          classify_regime(_read(["HH", "HL", "HH", "HL"], [ev_("BOS", "bearish", 5)]))["regime"] != "TRENDING")
    r = classify_regime(_read(["LH", "LL", "HL", "HH"], [ev_("CHoCH", "bullish", 3)]))
    check("recent CHoCH with mixed swings -> TRANSITIONAL", r["regime"] == "TRANSITIONAL" and r["direction"] == "bullish", r)
    check(f"no event within {RECENT_EVENT_BARS} bars, inside range -> RANGING",
          classify_regime(_read(["HH", "LL", "LH", "HL"], [ev_("BOS", "bearish", RECENT_EVENT_BARS + 1)]))["regime"] == "RANGING")
    check(f"event exactly {RECENT_EVENT_BARS} bars ago counts as recent (not RANGING)",
          classify_regime(_read(["HH", "LL", "LH", "HL"], [ev_("BOS", "bearish", RECENT_EVENT_BARS)]))["regime"] != "RANGING")
    check("no recent event but price outside the range -> TRANSITIONAL",
          classify_regime(_read(["HH", "LL", "LH", "HL"], [ev_("BOS", "bearish", 60)], state="outside_range"))["regime"] == "TRANSITIONAL")
    real = classify_regime(analyze(zigzag([100, 104, 102, 107, 105, 110, 108, 113, 111, 116, 114], minutes=60) * 1, "H1"))
    check("real candles: regime is one of the documented states with reasons", real["regime"] in ("TRENDING", "RANGING", "VOLATILE", "TRANSITIONAL", "UNKNOWN") and real["reasons"], real)


# ---------------------------------------------------------------- MTF context
def _st(*fresh, stale=(), missing=()):
    out = {tf: {"status": "fresh"} for tf in fresh}
    out.update({tf: {"status": "stale"} for tf in stale})
    out.update({tf: {"status": "missing"} for tf in missing})
    return out


def _reads(**dirs):
    return {tf: {"trend": d} for tf, d in dirs.items()}


def _reg(*tfs, regime="TRENDING"):
    return {tf: {"regime": regime} for tf in tfs}


def test_mtf_roles_alignment_and_conflicts():
    all_tfs = ("D1", "H4", "H1", "M30", "M15", "M5", "M1")
    c = build_mtf_context(_reads(D1="bullish", H4="bullish", H1="bullish", M15="bullish", M5="bullish", M1="bearish"),
                          _st(*all_tfs), _reg(*all_tfs))
    check("all core roles bullish -> aligned, HTF bias bullish", c["alignment"] == "aligned" and c["htf_bias"] == "bullish", c)
    check("roles: D1+H4 context, H1 setup, M15+M5 confirmation, M1 refinement",
          c["roles"]["htf_context"]["timeframes"] == ["D1", "H4"] and c["roles"]["setup"]["timeframes"] == ["H1"]
          and c["roles"]["confirmation"]["timeframes"] == ["M15", "M5"] and c["roles"]["refinement"]["timeframes"] == ["M1"])
    c = build_mtf_context(_reads(D1="bearish", H4="bearish", H1="bullish", M15="bullish", M5="bullish"), _st(*all_tfs), _reg(*all_tfs))
    check("HTF bearish vs setup bullish -> explicit conflict", c["alignment"] == "conflict" and "htf_context bearish vs setup bullish" in c["conflicts"], c["conflicts"])
    c = build_mtf_context(_reads(D1="bullish", H4="bearish", H1="bullish", M15="bullish", M5="bullish"), _st(*all_tfs), _reg(*all_tfs))
    check("D1 vs H4 disagree -> htf_context 'conflicted', reported", c["roles"]["htf_context"]["direction"] == "conflicted" and c["alignment"] == "conflict", c)
    c = build_mtf_context(_reads(D1="bullish", H4="bullish", M30="bullish", M15="bullish", M5="bullish"),
                          _st("D1", "H4", "M30", "M15", "M5", missing=("H1",)), _reg("D1", "H4", "M30", "M15", "M5"))
    check("H1 missing -> setup role falls back to M30, uncertainty reported",
          c["roles"]["setup"]["timeframes"] == ["M30"] and any("H1 missing" in u for u in c["uncertainty"]), c)
    c = build_mtf_context(_reads(D1="bullish", H4="bullish", H1="bullish", M30="bullish", M15="bullish", M5="bullish"),
                          _st("D1", "H4", "M15", "M5", stale=("H1", "M30")), _reg("D1", "H4", "M15", "M5"))
    check("stale H1 and M30 -> setup unavailable (stale data never used), alignment not 'aligned'",
          c["roles"]["setup"]["direction"] == "unavailable" and c["alignment"] == "partial", (c["roles"]["setup"], c["alignment"]))
    c = build_mtf_context({}, _st(missing=all_tfs), {})
    check("nothing available -> alignment unknown, every role unavailable",
          c["alignment"] == "unknown" and all(r["direction"] == "unavailable" for r in c["roles"].values()), c)
    c = build_mtf_context(_reads(D1="bullish", H4="bullish", H1="bullish", M15="bullish", M5="bullish"), _st(*all_tfs),
                          {**_reg(*all_tfs), "H1": {"regime": "UNKNOWN"}})
    check("UNKNOWN regime in a role is reported as uncertainty", any("H1 regime UNKNOWN" in u for u in c["uncertainty"]))
    check("MTF context never contains BUY / SELL", '"BUY"' not in json.dumps(c) and '"SELL"' not in json.dumps(c))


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
