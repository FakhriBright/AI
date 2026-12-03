"""Strategy candidates (Stage 3): which supported strategies the current
evidence actually sets up, per timeframe and direction.

Inputs are engine outputs only: the per-timeframe SMC reads (technical/smc.py),
the typed evidence (evidence.py), regimes (regime.py), the multi-timeframe
context (mtf_context.py) and the key levels (analysis/levels.py). Every zone
and invalidation price is a detector price; nothing is estimated, padded or
rounded here. A candidate is NOT a trade: it only says "this strategy is set
up here". Entry / stop / target / RR exist only in the Trade Plan.

Rules (documented constants):
  SCAN_TIMEFRAMES ..... setup (H1, M30) + confirmation (M15, M5) roles
  CONFIRMATION_TF ..... closed-candle timeframe that confirms a zone reaction
  WATCH_MAX_ATR = 6 ... zones farther than 6 ATR (zone timeframe) from price
                        are not candidates
  RECENT_BARS = 10 .... a displacement is "fresh" for Volatility Expansion
  RETEST_BARS = 10 .... a mitigated order block stays a retest zone this long
  SWEEP_BREAK_BARS = 20 a reversal break must follow the sweep within 20 bars
  MIN_SR_TOUCHES = 2 .. an S/R cluster must be formed by >= 2 swings and include
                        a swing above M1 (M1-only clusters are not candidates)

Eligibility: the zone timeframe's data is fresh, the primary evidence is valid
(a mitigated order block inside RETEST_BARS counts as a live retest), every
required evidence / regime is present, the geometry is valid (finite prices,
invalidation beyond the zone, price not beyond the zone or the invalidation).
Ineligible candidates are kept with their blockers (explainability) but never
selected.

Score (0-100, a ranking aid, NOT a probability): base 50; regime preferred
+20 / avoided -20 / opposite trend direction -10; HTF bias aligned +15 /
opposed -15 / conflicted -5; setup role aligned +10 / opposed -10; each other
valid same-direction item overlapping the zone +5 (max +15); each valid
opposite item overlapping the zone -10 and a newer opposite structure break on
the zone timeframe -10 (together max -20); primary evidence <= 10 bars old +10,
<= 25 bars +5; verified kill zone active +5.
"""

from __future__ import annotations

import math
from typing import Any

from app.services.analysis.candles import TIMEFRAME_MINUTES
from app.services.analysis.levels import price_tolerance, zones_overlap
from app.services.strategy.catalog import BY_ID, StrategySpec
from app.services.strategy.evidence import age_in_bars, level_evidence_id
from app.services.strategy.htf_context import diagnose, poi_inventory

SCAN_TIMEFRAMES = ("H1", "M30", "M15", "M5")
CONFIRMATION_TF = {"H1": "M15", "M30": "M15", "M15": "M5", "M5": "M5"}
WATCH_MAX_ATR = 6.0
RECENT_BARS = 10
RETEST_BARS = 10
SWEEP_BREAK_BARS = 20
MIN_SR_TOUCHES = 2

SCORE_BASE = 50
DIRECTIONAL_TYPES = {
    "FVG", "ORDER_BLOCK", "DEMAND_ZONE", "SUPPLY_ZONE", "SUPPORT", "RESISTANCE",
    "LIQUIDITY_SWEEP", "DISPLACEMENT",
}
STRUCTURE_TYPES = {"BOS", "CHoCH", "MSS"}


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _opposite(direction: str) -> str:
    return "bearish" if direction == "bullish" else "bullish"


def _clamp_tf(tf: str | None) -> str | None:
    """Zone timeframe used for ATR / expiry: the source timeframe clamped into
    the setup/confirmation range (M1 -> M5, H4/D1 -> H1)."""
    if tf in SCAN_TIMEFRAMES:
        return tf
    if tf == "M1":
        return "M5"
    if tf in ("H4", "D1"):
        return "H1"
    return None


class _Ctx:
    def __init__(self, smc, evidence, regimes, mtf, levels, price):
        self.smc = smc or {}
        self.evidence = evidence or {}
        self.items = {it["id"]: it for it in self.evidence.get("items") or []}
        self.tf_status = self.evidence.get("timeframes") or {}
        self.regimes = regimes or {}
        self.mtf = mtf or {}
        self.levels = levels
        self.price = _num(price)
        kz = self.items.get("MTF:KILL_ZONE") or {}
        self.kill_zone_active = kz.get("status") == "valid" and bool((kz.get("detail") or {}).get("in_killzone"))

    def atr(self, tf: str) -> float | None:
        atr = _num((self.smc.get(tf) or {}).get("atr"))
        return atr if atr and atr > 0 else None

    def regime(self, tf: str) -> dict[str, Any]:
        return self.regimes.get(tf) or {"regime": "UNKNOWN", "direction": None}


def _unique(ids: list[str]) -> list[str]:
    """Drop repeated evidence ids (same timeframe, type, direction and event
    time = the same evidence); different events are all kept, order kept."""
    return list(dict.fromkeys(ids))


def _primary(ctx: _Ctx, eid: str, kind: str, tf: str, time: Any, detector_state: str | None = None) -> dict[str, Any]:
    item = ctx.items.get(eid)
    if item is not None:
        return {k: item.get(k) for k in ("id", "type", "timeframe", "time", "status", "reason", "freshness_bars")}
    # Detector output exists but the evidence list does not carry it (e.g. the
    # timeframe was skipped as insufficient): never treated as valid.
    return {"id": eid, "type": kind, "timeframe": tf, "time": time, "status": "unknown",
            "reason": f"not in the evidence list (detector state {detector_state})", "freshness_bars": None}


def _gap_atr(price: float | None, low: float, high: float, atr: float | None) -> float | None:
    if price is None or not atr:
        return None
    return round(max(low - price, price - high, 0.0) / atr, 2)


# Closed bars of the source timeframe after the evidence's own time before the
# zone is fully known (chronology: zone exists -> touch -> confirmation):
#   S&D zone ... base candle + impulse candle (levels.py) -> 2
#   S/R level .. newest swing + 3-bar fractal confirmation (builder) -> 4
#   others ..... the evidence bar itself (FVG c3, break, sweep, MSS) -> 1
FORMATION_BARS = {"DEMAND_ZONE": 2, "SUPPLY_ZONE": 2, "SUPPORT": 4, "RESISTANCE": 4}


def zone_formed_time(item: dict[str, Any] | None, primary: dict[str, Any]) -> str | None:
    """When the candidate's zone exists (UTC ISO): the close of the last bar
    the detector needed. An order block exists once its validating break
    closed (detail.break_time). None when the source time is unknown."""
    from datetime import datetime, timedelta, timezone

    def parse(v: Any) -> datetime | None:
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    kind = primary.get("type")
    minutes = TIMEFRAME_MINUTES.get(primary.get("timeframe") or "")
    start = parse(((item or {}).get("detail") or {}).get("break_time")) if kind == "ORDER_BLOCK" else None
    start = start or parse(primary.get("time"))
    if start is None or not minutes:
        return None
    return (start + timedelta(minutes=minutes * FORMATION_BARS.get(kind, 1))).isoformat()


def _item_range(item: dict[str, Any]) -> tuple[float, float] | None:
    low, high = _num(item.get("low")), _num(item.get("high"))
    if low is not None and high is not None:
        return low, high
    price = _num(item.get("price"))
    return (price, price) if price is not None else None


def _score(ctx: _Ctx, spec: StrategySpec, c: dict[str, Any]) -> tuple[int, dict[str, int]]:
    d, tf = c["direction"], c["timeframe"]
    low, high = c["zone"]["low"], c["zone"]["high"]
    parts: dict[str, int] = {"base": SCORE_BASE}

    reg = ctx.regime(tf)
    if reg["regime"] in spec.preferred_regimes:
        parts["regime_preferred"] = 20
    elif reg["regime"] in spec.avoid_regimes:
        parts["regime_avoided"] = -20
    if reg["regime"] in ("TRENDING", "VOLATILE") and reg.get("direction") == _opposite(d):
        parts["regime_direction_opposed"] = -10

    # Unified external HTF bias (Stage 6); legacy internal htf_bias otherwise.
    htf = ((ctx.mtf.get("unified") or {}).get("htf_bias")
           if "unified" in (ctx.mtf or {}) else ctx.mtf.get("htf_bias"))
    if htf == d:
        parts["htf_aligned"] = 15
    elif htf == _opposite(d):
        parts["htf_opposed"] = -15
    elif htf == "conflicted":
        parts["htf_conflicted"] = -5
    setup = ((ctx.mtf.get("roles") or {}).get("setup") or {}).get("direction")
    if setup == d:
        parts["setup_aligned"] = 10
    elif setup == _opposite(d):
        parts["setup_opposed"] = -10

    same, against = [], []
    tol = price_tolerance(low) if low is not None and high is not None else None
    for item in ctx.items.values() if tol is not None else ():
        if item["id"] == c["primary"]["id"] or item.get("status") != "valid":
            continue
        if item.get("type") not in DIRECTIONAL_TYPES or item.get("direction") not in ("bullish", "bearish"):
            continue
        rng = _item_range(item)
        if rng is None or not zones_overlap(low, high, rng[0], rng[1], tol):
            continue
        (same if item["direction"] == d else against).append(item["id"])
    c["evidence_for"] = _unique(c["evidence_for"] + same[:5])
    c["evidence_against"] = _unique(c["evidence_against"] + against[:5])
    if same:
        parts["confluence"] = min(15, 5 * len(same))

    anchor_bars = c["primary"].get("freshness_bars")
    newer_opposite = [
        it["id"] for it in ctx.items.values()
        if it.get("timeframe") == tf and it.get("type") in STRUCTURE_TYPES
        and it.get("direction") == _opposite(d) and it.get("status") == "valid"
        and anchor_bars is not None and it.get("freshness_bars") is not None
        and it["freshness_bars"] < anchor_bars
    ]
    c["evidence_against"] = _unique(c["evidence_against"] + newer_opposite[:2])
    penalty = 10 * len(against) + (10 if newer_opposite else 0)
    if penalty:
        parts["opposition"] = -min(20, penalty)

    if anchor_bars is not None and anchor_bars <= 10:
        parts["fresh_primary"] = 10
    elif anchor_bars is not None and anchor_bars <= 25:
        parts["recent_primary"] = 5
    if ctx.kill_zone_active:
        parts["kill_zone"] = 5
    return max(0, min(100, sum(parts.values()))), parts


def _make(
    ctx: _Ctx,
    strategy_id: str,
    direction: str,
    tf: str,
    zone: tuple[float, float] | None,
    invalidation: float | None,
    primary: dict[str, Any],
    zone_source: str,
    evidence_for: list[str] | None = None,
    blockers: list[str] | None = None,
    retest: bool = False,
) -> dict[str, Any] | None:
    spec = BY_ID[strategy_id]
    blockers = list(blockers or [])
    atr = ctx.atr(tf)
    low, high = (zone if zone else (None, None))
    low, high, inv = _num(low), _num(high), _num(invalidation)

    if low is None or high is None or low > high:
        blockers.append("no valid zone from the detectors")
    if inv is None:
        blockers.append("no structural invalidation price")
    gap = _gap_atr(ctx.price, low, high, atr) if low is not None and high is not None else None
    if gap is not None and gap > WATCH_MAX_ATR:
        return None  # out of range: not a candidate

    tf_state = (ctx.tf_status.get(tf) or {}).get("status", "missing")
    if tf_state != "fresh":
        blockers.append(f"{tf} data {tf_state}")
    status = primary.get("status")
    if status != "valid" and not retest:
        blockers.append(f"{primary.get('type')} {status}" + (f": {primary['reason']}" if primary.get("reason") else ""))
    if spec.required_regimes and ctx.regime(tf)["regime"] not in spec.required_regimes:
        blockers.append(f"{tf} regime {ctx.regime(tf)['regime']} (needs {'/'.join(spec.required_regimes)})")

    invalidated = False
    if None not in (low, high, inv):
        bullish = direction == "bullish"
        if (bullish and not inv <= low) or (not bullish and not inv >= high):
            blockers.append("invalidation is not beyond the zone")
        if ctx.price is not None:
            if (bullish and ctx.price <= inv) or (not bullish and ctx.price >= inv):
                blockers.append("price is beyond the invalidation")
                invalidated = True
            elif (bullish and ctx.price < low) or (not bullish and ctx.price > high):
                blockers.append("price already traded through the zone")
                invalidated = True
    if status == "invalid" and not retest and "invalidated" in str(primary.get("reason") or ""):
        invalidated = True

    c: dict[str, Any] = {
        "key": f"{strategy_id}:{direction}:{tf}:{primary['id']}",
        "strategy_id": strategy_id,
        "name": spec.name,
        "direction": direction,
        "timeframe": tf,
        "confirmation_tf": CONFIRMATION_TF.get(tf, "M5"),
        "zone": {"low": low, "high": high, "source": zone_source},
        "invalidation_price": inv,
        "invalidation_rule": spec.invalidation,
        "confirmation_rule": spec.confirmation,
        "expiry_bars": spec.expiry_bars,
        "primary": primary,
        "anchor_time": primary.get("time"),
        "zone_formed_time": zone_formed_time(ctx.items.get(primary.get("id")), primary),
        "retest": retest,
        "evidence_for": _unique([primary["id"]] + list(evidence_for or [])),
        "evidence_against": [],
        "regime": ctx.regime(tf)["regime"],
        # Freshness of the confirmation timeframe: a confirming close on stale
        # data never makes an entry valid (lifecycle.compute_state).
        "confirmation_tf_status": (ctx.tf_status.get(CONFIRMATION_TF.get(tf, "M5")) or {}).get("status", "missing"),
        "atr": atr,
        "distance_atr": gap,
        "eligible": not blockers,
        "invalidated": invalidated,
        "blockers": blockers,
    }
    c["score"], c["score_breakdown"] = _score(ctx, spec, c)
    return c


# ---------------------------------------------------------------- strategies
def _last_swing_before(read: dict[str, Any], kind: str, index: int) -> dict[str, Any] | None:
    swings = [s for s in read.get("swings") or [] if s["type"] == kind and s["index"] < index]
    return swings[-1] if swings else None


def _live_fvg(read: dict[str, Any], direction: str, after_index: int, price: float | None) -> dict[str, Any] | None:
    zones = [
        z for z in read.get("fvgs") or []
        if z["direction"] == direction and z["state"] in ("fresh", "partial") and z["formed_index"] > after_index
    ]
    if not zones:
        return None
    return min(zones, key=lambda z: abs((price or z["low"]) - (z["low"] + z["high"]) / 2))


def breakout_continuation(ctx: _Ctx, tf: str, read: dict[str, Any]) -> list[dict[str, Any]]:
    events = read.get("events") or []
    if not events or events[-1]["kind"] != "BOS":
        return []
    ev = events[-1]
    d = ev["direction"]
    eid = f"{tf}:BOS:{d}:{ev['break_time']}"
    primary = _primary(ctx, eid, "BOS", tf, ev["break_time"])
    disp = next((x for x in read.get("displacements") or []
                 if x["direction"] == d and x["broke_structure"] and x["index"] == ev["break_index"]), None)
    blockers = [] if disp else ["the break was not carried by a displacement candle"]
    swing = _last_swing_before(read, "swing_low" if d == "bullish" else "swing_high", ev["break_index"])
    support = [f"{tf}:DISPLACEMENT:{d}:{disp['time']}"] if disp else []
    c = _make(ctx, "breakout_continuation", d, tf, (ev["level"], ev["level"]),
              swing["price"] if swing else None, primary, f"broken {ev.get('swing_label') or 'swing'} level",
              support, blockers)
    return [c] if c else []


def liquidity_sweep_reversal(ctx: _Ctx, tf: str, read: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    sweeps = (read.get("liquidity") or {}).get("sweeps") or []
    for side, d in (("SSL", "bullish"), ("BSL", "bearish")):
        sw = next((s for s in reversed(sweeps) if s["side"] == side), None)
        if sw is None:
            continue
        eid = f"{tf}:LIQUIDITY_SWEEP:{side}:{sw['sweep_time']}"
        primary = _primary(ctx, eid, "LIQUIDITY_SWEEP", tf, sw["sweep_time"])
        brk = next((e for e in read.get("events") or []
                    if e["direction"] == d and sw["sweep_index"] < e["break_index"] <= sw["sweep_index"] + SWEEP_BREAK_BARS),
                   None)
        blockers = [] if brk else [f"no {d} structure break within {SWEEP_BREAK_BARS} bars after the sweep"]
        fvg = _live_fvg(read, d, sw["sweep_index"], ctx.price)
        if fvg:
            zone, source = (fvg["low"], fvg["high"]), f"FVG formed after the sweep ({fvg['formed_time']})"
        else:
            zone = (sw["extreme"], sw["level"]) if d == "bullish" else (sw["level"], sw["extreme"])
            source = "swept level to sweep wick"
        support = [f"{tf}:{brk['kind']}:{d}:{brk['break_time']}"] if brk else []
        if fvg:
            support.append(f"{tf}:FVG:{d}:{fvg['formed_time']}")
        c = _make(ctx, "liquidity_sweep_reversal", d, tf, zone, sw["extreme"], primary, source, support, blockers)
        if c:
            out.append(c)
    return out


def fvg_ob_retracement(ctx: _Ctx, tf: str, read: dict[str, Any]) -> list[dict[str, Any]]:
    d = read.get("trend")
    if d not in ("bullish", "bearish"):
        return []
    bullish = d == "bullish"
    options: list[tuple[str, dict[str, Any], bool]] = []
    for z in read.get("fvgs") or []:
        if z["direction"] == d and z["state"] in ("fresh", "partial"):
            options.append(("FVG", z, False))
    for z in read.get("order_blocks") or []:
        if z["direction"] != d:
            continue
        if z["state"] == "fresh":
            options.append(("ORDER_BLOCK", z, False))
        elif z["state"] == "mitigated":
            bars = age_in_bars(z.get("end_time"), tf, read)
            if bars is not None and bars <= RETEST_BARS:
                options.append(("ORDER_BLOCK", z, True))
    price = ctx.price
    # Zones on the reaction side of price (or containing it), nearest first.
    options = [o for o in options if price is None or (price >= o[1]["low"] if bullish else price <= o[1]["high"])]
    if not options:
        return []
    kind, z, retest = min(options, key=lambda o: max(o[1]["low"] - (price or 0), (price or 0) - o[1]["high"], 0))
    time = z["formed_time"] if kind == "FVG" else z["ob_time"]
    primary = _primary(ctx, f"{tf}:{kind}:{d}:{time}", kind, tf, time, z["state"])
    if retest:
        primary = {**primary, "retest": f"mitigated {age_in_bars(z.get('end_time'), tf, read)} bars ago (live retest)"}
    inv = z["low"] if bullish else z["high"]
    c = _make(ctx, "fvg_ob_retracement", d, tf, (z["low"], z["high"]), inv, primary,
              f"{'FVG' if kind == 'FVG' else 'order block'} {z['state']}", retest=retest)
    return [c] if c else []


def range_trading(ctx: _Ctx, tf: str, read: dict[str, Any]) -> list[dict[str, Any]]:
    dr = read.get("dealing_range")
    if not dr or dr.get("state") not in ("discount", "premium"):
        return []
    d = "bullish" if dr["state"] == "discount" else "bearish"
    eid = f"{tf}:DEALING_RANGE:{dr['low_time']}:{dr['high_time']}"
    primary = _primary(ctx, eid, "DEALING_RANGE", tf, max(dr["low_time"], dr["high_time"]))
    # The dealing-range item carries no age; use its newest swing's age.
    primary = {**primary, "freshness_bars": age_in_bars(max(dr["low_time"], dr["high_time"]), tf, read)}
    zone = (dr["low"], dr["discount_to"]) if d == "bullish" else (dr["premium_from"], dr["high"])
    inv = dr["low"] if d == "bullish" else dr["high"]
    c = _make(ctx, "range_trading", d, tf, zone, inv, primary, f"{dr['state']} half of the dealing range")
    return [c] if c else []


def volatility_expansion(ctx: _Ctx, tf: str, read: dict[str, Any]) -> list[dict[str, Any]]:
    disps = [x for x in read.get("displacements") or [] if x.get("created_fvg")]
    if not disps:
        return []
    disp = disps[-1]
    last = (read.get("candles_used") or 0) - 1
    if last - disp["index"] > RECENT_BARS:
        return []
    d = disp["direction"]
    primary = _primary(ctx, f"{tf}:DISPLACEMENT:{d}:{disp['time']}", "DISPLACEMENT", tf, disp["time"])
    fvg = next((z for z in read.get("fvgs") or [] if z["direction"] == d and z["start_index"] + 1 == disp["index"]), None)
    blockers = []
    if fvg is None or fvg["state"] not in ("fresh", "partial"):
        blockers.append("the displacement FVG is " + (fvg["state"] if fvg else "not available"))
    zone = (fvg["low"], fvg["high"]) if fvg else None
    inv = disp["low"] if d == "bullish" else disp["high"]
    support = [f"{tf}:FVG:{d}:{fvg['formed_time']}"] if fvg else []
    c = _make(ctx, "volatility_expansion", d, tf, zone, inv, primary, "displacement FVG", support, blockers)
    return [c] if c else []


def market_structure_reversal(ctx: _Ctx, tf: str, read: dict[str, Any]) -> list[dict[str, Any]]:
    mss = read.get("mss") or []
    if not mss:
        return []
    m = mss[-1]
    d = m["direction"]
    primary = _primary(ctx, f"{tf}:MSS:{d}:{m['break_time']}", "MSS", tf, m["break_time"])
    sweeps = (read.get("liquidity") or {}).get("sweeps") or []
    sw = next((s for s in sweeps if s["sweep_time"] == m["sweep_time"]), None)
    blockers = [] if sw else ["the swept wick extreme is no longer in the detector output"]
    fvg = _live_fvg(read, d, sw["sweep_index"], ctx.price) if sw else None
    ob = next((z for z in read.get("order_blocks") or []
               if z["direction"] == d and z["break_time"] == m["break_time"] and z["state"] == "fresh"), None)
    support = []
    if fvg:
        zone, source = (fvg["low"], fvg["high"]), "FVG in the MSS leg"
        support.append(f"{tf}:FVG:{d}:{fvg['formed_time']}")
    elif ob:
        zone, source = (ob["low"], ob["high"]), "order block of the MSS leg"
        support.append(f"{tf}:ORDER_BLOCK:{d}:{ob['ob_time']}")
    else:
        zone, source = (m["level"], m["level"]), "broken level"
    c = _make(ctx, "market_structure_reversal", d, tf, zone, sw["extreme"] if sw else None, primary, source,
              support, blockers)
    return [c] if c else []


def _level_strategy(ctx: _Ctx, strategy_id: str, kind: str, zone: Any, direction: str,
                    extra_blockers: list[str]) -> dict[str, Any] | None:
    tf = _clamp_tf(getattr(zone, "time_timeframe", None))
    if tf is None:
        return None
    eid = level_evidence_id(kind, zone)
    time = ctx.items.get(eid, {}).get("time")
    primary = _primary(ctx, eid, kind, tf, time)
    inv = zone.low if direction == "bullish" else zone.high
    return _make(ctx, strategy_id, direction, tf, (zone.low, zone.high), inv, primary,
                 f"{kind.lower().replace('_', ' ')} {zone.low}-{zone.high} ({','.join(zone.timeframes)})",
                 blockers=extra_blockers)


def sr_reversal(ctx: _Ctx) -> list[dict[str, Any]]:
    out = []
    if ctx.levels is None:
        return out
    for attr, kind, d in (("supports", "SUPPORT", "bullish"), ("resistances", "RESISTANCE", "bearish")):
        zones = getattr(ctx.levels, attr, None) or []
        if not zones:
            continue
        zone = zones[0]
        if not set(zone.timeframes or []) - {"M1"}:
            continue  # M1-only cluster: not a level on the setup/confirmation scale
        blockers = [] if (zone.touches or 0) >= MIN_SR_TOUCHES else [f"level formed by {zone.touches} swing (< {MIN_SR_TOUCHES})"]
        c = _level_strategy(ctx, "sr_reversal", kind, zone, d, blockers)
        if c:
            out.append(c)
    return out


def supply_demand_reaction(ctx: _Ctx) -> list[dict[str, Any]]:
    out = []
    if ctx.levels is None or ctx.price is None:
        return out
    for attr, kind, d in (("demand_zones", "DEMAND_ZONE", "bullish"), ("supply_zones", "SUPPLY_ZONE", "bearish")):
        for zone in getattr(ctx.levels, attr, None) or []:
            if getattr(zone, "time_timeframe", None) not in SCAN_TIMEFRAMES or zone.low >= zone.high:
                continue
            if getattr(zone, "invalidated", False):
                continue  # closed through (levels.zone_invalidation): never a reaction zone again
            if (d == "bullish" and ctx.price < zone.low) or (d == "bearish" and ctx.price > zone.high):
                continue  # price beyond the zone: not a reaction zone
            if level_evidence_id(kind, zone) not in ctx.items:
                continue  # only zones the evidence engine actually reports
            c = _level_strategy(ctx, "supply_demand_reaction", kind, zone, d, [])
            if c:
                out.append(c)
            break  # nearest unbroken zone per side
    return out


PER_TIMEFRAME = (
    breakout_continuation,
    liquidity_sweep_reversal,
    fvg_ob_retracement,
    range_trading,
    volatility_expansion,
    market_structure_reversal,
)


def build_candidates(
    smc_reads: dict[str, dict[str, Any]],
    evidence: dict[str, Any],
    regimes: dict[str, dict[str, Any]],
    mtf: dict[str, Any],
    levels: Any,
    current_price: float | None,
    market_bias: Any = None,
    htf_gating: bool | None = None,
) -> list[dict[str, Any]]:
    """Every supported strategy's candidates, ranked (eligible first, then
    HTF-qualified before countertrend, score, freshness, proximity).
    Deterministic for identical inputs.

    Every candidate carries `htf` diagnostics (htf_context.diagnose). With
    HTF gating on (default: settings.htf_gating_enabled) a candidate whose
    HTF state does not pass becomes ineligible with that reason as blocker."""
    ctx = _Ctx(smc_reads, evidence, regimes, mtf, levels, current_price)
    out: list[dict[str, Any]] = []
    for tf in SCAN_TIMEFRAMES:
        read = ctx.smc.get(tf)
        if not read or not read.get("candles_used"):
            continue
        for fn in PER_TIMEFRAME:
            out += fn(ctx, tf, read)
    out += sr_reversal(ctx)
    out += supply_demand_reaction(ctx)

    seen: set[str] = set()
    unique = []
    for c in out:
        if c["key"] not in seen:
            seen.add(c["key"])
            unique.append(c)

    if htf_gating is None:
        try:
            from app.core.config import settings

            htf_gating = bool(settings.htf_gating_enabled)
        except Exception:  # noqa: BLE001
            htf_gating = True
    inventory = poi_inventory(ctx.evidence)
    for c in unique:
        c["htf"] = diagnose(c, inventory, ctx.smc, ctx.evidence, ctx.mtf, market_bias)
        if htf_gating and c["eligible"] and not c["htf"]["passes"]:
            c["blockers"].append(f"HTF {c['htf']['state']}: {c['htf']['reasons'][0]}")
            c["eligible"] = False
    unique.sort(key=rank_key)
    return unique


def rank_key(c: dict[str, Any]) -> tuple:
    fresh = c["primary"].get("freshness_bars")
    return (
        not c["eligible"],
        (c.get("htf") or {}).get("state") == "QUALIFIED_COUNTERTREND",
        -c["score"],
        fresh if fresh is not None else 10**6,
        c["distance_atr"] if c["distance_atr"] is not None else 10**6,
        c["key"],
    )


def bars_between(start: Any, end: Any, timeframe: str) -> int | None:
    minutes = TIMEFRAME_MINUTES.get(timeframe)
    return age_in_bars(start, timeframe, {"last_closed_time": end}) if minutes else None
