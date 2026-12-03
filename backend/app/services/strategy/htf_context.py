"""Higher-timeframe context for strategy candidates (Stage 1 diagnostics,
Stage 4 gating).

POI inventory: the H4 / D1 objects the evidence engine already reports
(evidence.py), unchanged: id, type, timeframe, time, price bounds, direction,
status, source. Nothing is synthesized. Kinds:
  zone ...... FVG, ORDER_BLOCK, DEMAND_ZONE, SUPPLY_ZONE (directional)
  level ..... SUPPORT, RESISTANCE (directional, a cluster price band)
  liquidity . LIQUIDITY_POOL (BSL/SSL), EQUAL_LEVELS (EQH/EQL) - context only
  range ..... DEALING_RANGE (premium / discount / equilibrium)

Per candidate (zone = candidate zone, near = within NEAR_ATR (0.5) x H4 ATR):
  same_inside / same_near ... valid same-direction zone/level overlapping / near
  opposing_inside ........... valid opposite-direction zone overlapping
  pd ........................ H4 and D1 dealing-range position vs direction
  htf_bias .................. unified external HTF bias (mtf_context), with the
                              EMA MarketBias shown alongside, never merged
Gating state (strategy-aware, see RULES):
  INVALIDATED ............... the candidate itself is invalidated
  WAITING_FOR_HTF_CONTEXT ... H4 and D1 data both unusable (stale / missing)
  HTF_CONFLICT .............. inside both a same-direction and an opposing POI
  OPPOSING_HTF_POI .......... inside a valid opposing H4/D1 zone
  OUTSIDE_HTF_POI ........... the strategy needs HTF location evidence and has
                              none (no same-direction POI inside/near, PD not
                              supportive)
  COUNTERTREND_UNSUPPORTED .. against the HTF bias without reversal evidence
  QUALIFIED_COUNTERTREND .... against the HTF bias, reversal strategy with its
                              own reversal evidence and HTF location evidence
  QUALIFIED ................. otherwise
Only QUALIFIED / QUALIFIED_COUNTERTREND pass the gate.
"""

from __future__ import annotations

import math
from typing import Any

from app.services.analysis.levels import price_tolerance, zones_overlap

HTF = ("H4", "D1")
NEAR_ATR = 0.5
ZONE_TYPES = {"FVG", "ORDER_BLOCK", "DEMAND_ZONE", "SUPPLY_ZONE"}
LEVEL_TYPES = {"SUPPORT", "RESISTANCE"}
LIQUIDITY_TYPES = {"LIQUIDITY_POOL", "EQUAL_LEVELS"}
PASS_STATES = {"QUALIFIED", "QUALIFIED_COUNTERTREND"}

# Strategy rules: needs_location = requires same-direction HTF POI or PD support;
# reversal = may trade against the HTF bias (its own detector is the reversal
# evidence); continuation = must not trade against a known HTF bias.
RULES = {
    "fvg_ob_retracement": {"needs_location": True, "reversal": False},
    "supply_demand_reaction": {"needs_location": True, "reversal": False},
    "sr_reversal": {"needs_location": True, "reversal": True},
    "liquidity_sweep_reversal": {"needs_location": True, "reversal": True},
    "market_structure_reversal": {"needs_location": True, "reversal": True},
    "breakout_continuation": {"needs_location": False, "reversal": False},
    "volatility_expansion": {"needs_location": False, "reversal": False},
    "range_trading": {"needs_location": False, "reversal": True},  # its own range is the location
}


def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _bounds(item: dict[str, Any]) -> tuple[float, float] | None:
    lo, hi = _num(item.get("low")), _num(item.get("high"))
    if lo is not None and hi is not None:
        return (lo, hi) if lo <= hi else (hi, lo)
    p = _num(item.get("price"))
    return (p, p) if p is not None else None


def poi_inventory(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for it in evidence.get("items") or []:
        if it.get("timeframe") not in HTF:
            continue
        t = it.get("type")
        kind = ("zone" if t in ZONE_TYPES else "level" if t in LEVEL_TYPES
                else "liquidity" if t in LIQUIDITY_TYPES else "range" if t == "DEALING_RANGE" else None)
        if kind is None:
            continue
        out.append({"id": it["id"], "type": t, "kind": kind, "timeframe": it["timeframe"], "time": it.get("time"),
                    "low": it.get("low"), "high": it.get("high"), "price": it.get("price"),
                    "direction": it.get("direction"), "side": it.get("side"), "state": it.get("state"),
                    "status": it.get("status"), "source": it.get("source")})
    return out


def _pd(smc_reads: dict[str, Any], tf: str, direction: str) -> dict[str, Any]:
    dr = (smc_reads.get(tf) or {}).get("dealing_range") or {}
    state = dr.get("state")
    if state not in ("premium", "discount", "equilibrium"):
        return {"state": state, "supports": None}
    supports = (direction == "bullish" and state == "discount") or (direction == "bearish" and state == "premium")
    opposes = (direction == "bullish" and state == "premium") or (direction == "bearish" and state == "discount")
    return {"state": state, "supports": True if supports else False if opposes else None,
            "position": None if dr.get("position") is None else round(dr["position"], 3)}


def diagnose(candidate: dict[str, Any], inventory: list[dict[str, Any]], smc_reads: dict[str, Any],
             evidence: dict[str, Any], mtf: dict[str, Any], market_bias: Any = None) -> dict[str, Any]:
    d = candidate["direction"]
    opp = "bearish" if d == "bullish" else "bullish"
    zone = candidate.get("zone") or {}
    lo, hi = _num(zone.get("low")), _num(zone.get("high"))
    tf_status = evidence.get("timeframes") or {}
    usable = [tf for tf in HTF if (tf_status.get(tf) or {}).get("status") == "fresh"]
    h4_atr = _num((smc_reads.get("H4") or {}).get("atr"))

    same_inside, same_near, opposing, liquidity_near = [], [], [], []
    if lo is not None and hi is not None:
        tol = price_tolerance(lo)
        for p in inventory:
            if p["status"] != "valid" or p["kind"] == "range":
                continue
            b = _bounds(p)
            if b is None:
                continue
            inside = zones_overlap(lo, hi, b[0], b[1], tol)
            gap = max(b[0] - hi, lo - b[1], 0.0)
            near = not inside and h4_atr and gap <= NEAR_ATR * h4_atr
            if p["kind"] == "liquidity":
                if inside or near:
                    liquidity_near.append(p["id"])
                continue
            if p.get("direction") == d:
                (same_inside if inside else same_near if near else []).append(p["id"])
            elif p.get("direction") == opp and inside and p["kind"] == "zone":
                opposing.append(p["id"])

    pd = {tf: _pd(smc_reads, tf, d) for tf in HTF}
    unified = (mtf or {}).get("unified") or {}
    htf_bias = unified.get("htf_bias") or (mtf or {}).get("htf_bias")
    ema_htf = getattr(getattr(market_bias, "htf", None), "direction", None) if market_bias is not None else None
    countertrend = htf_bias in ("bullish", "bearish") and htf_bias != d
    pd_support = any(v["supports"] is True for v in pd.values())
    location = bool(same_inside or same_near or pd_support)

    rules = RULES.get(candidate["strategy_id"], {"needs_location": True, "reversal": False})
    reasons: list[str] = []
    if candidate.get("invalidated"):
        state = "INVALIDATED"
        reasons.append("candidate invalidated")
    elif not usable:
        state = "WAITING_FOR_HTF_CONTEXT"
        reasons.append("H4 and D1 data both stale or missing")
    elif same_inside and opposing:
        state = "HTF_CONFLICT"
        reasons.append(f"inside same-direction {same_inside[0]} and opposing {opposing[0]}")
    elif opposing:
        state = "OPPOSING_HTF_POI"
        reasons.append(f"inside opposing HTF zone {opposing[0]}")
    elif rules["needs_location"] and not location:
        state = "OUTSIDE_HTF_POI"
        reasons.append("no same-direction H4/D1 POI inside/near the zone and H4/D1 premium-discount not supportive")
    elif countertrend and not rules["reversal"]:
        state = "COUNTERTREND_UNSUPPORTED"
        reasons.append(f"{d} continuation setup against the HTF bias ({htf_bias})")
    elif countertrend:
        state = "QUALIFIED_COUNTERTREND"
        reasons.append(f"reversal setup against the HTF bias ({htf_bias}) with HTF location evidence"
                       if rules["needs_location"] else f"range setup against the HTF bias ({htf_bias})")
    else:
        state = "QUALIFIED"
        if same_inside:
            reasons.append(f"inside same-direction HTF POI {same_inside[0]}")
        elif same_near:
            reasons.append(f"near same-direction HTF POI {same_near[0]}")
        elif pd_support:
            reasons.append("H4/D1 premium-discount supports the direction")
        else:
            reasons.append("strategy does not require an HTF POI; no opposing HTF zone")

    return {
        "state": state,
        "passes": state in PASS_STATES,
        "reasons": reasons,
        "relation": "inside" if same_inside else "near" if same_near else "outside",
        "same_direction_inside": same_inside[:5],
        "same_direction_near": same_near[:5],
        "opposing_inside": opposing[:5],
        "liquidity_near": liquidity_near[:5],
        "pd": pd,
        "htf_bias": htf_bias,
        "ema_market_bias_htf": ema_htf,
        "bias_conflict": ema_htf in ("bullish", "bearish") and htf_bias in ("bullish", "bearish") and ema_htf != htf_bias,
        "countertrend": countertrend,
        "usable_htf": usable,
        "primary_freshness_bars": (candidate.get("primary") or {}).get("freshness_bars"),
    }


def bias_diagnostics(market_bias: Any, context: Any, smc_reads: dict[str, Any], mtf: dict[str, Any]) -> dict[str, Any]:
    """The three directional reads side by side (Stage 1 / 6), never merged:
      ema_market_bias ... analysis/bias.py: EMA 20/50/200 alignment combined
                          with the latest labeled swings (indicator view; the
                          legacy scenario engine and Trade Plan descriptive
                          fields use it)
      smc_internal ...... latest close-break of 3-bar fractal swings (minor)
      smc_external ...... latest close-break of major swings (unified bias,
                          the one strategy selection and HTF gating use)
    """
    rows = {}
    for tf in HTF:
        data = (getattr(context, "timeframes", {}) or {}).get(tf)
        read = smc_reads.get(tf) or {}
        ev = (read.get("events") or [None])[-1]
        xev = ((read.get("external") or {}).get("events") or [None])[-1]
        rows[tf] = {
            "ema_trend": getattr(data, "trend", None), "ema_alignment": getattr(data, "ema_alignment", None),
            "swing_structure": getattr(data, "structure", None),
            "smc_internal": read.get("trend"),
            "internal_last": f"{ev['kind']} {ev['direction']} @ {ev['break_time']}" if ev else None,
            "smc_external": (read.get("external") or {}).get("trend"),
            "external_last": f"{xev['kind']} {xev['direction']} @ {xev['break_time']}" if xev else None,
        }
    unified = (mtf or {}).get("unified") or {}
    ema_htf = getattr(getattr(market_bias, "htf", None), "direction", None)
    decisive = unified.get("htf_bias")
    disagreements = []
    if ema_htf in ("bullish", "bearish") and decisive in ("bullish", "bearish") and ema_htf != decisive:
        disagreements.append(f"EMA MarketBias HTF {ema_htf} vs unified external {decisive}")
    for tf, r in rows.items():
        if r["smc_internal"] and r["smc_external"] and r["smc_internal"] != r["smc_external"]:
            disagreements.append(f"{tf}: internal {r['smc_internal']} vs external {r['smc_external']}")
    return {
        "decision_source": "unified external structure (mtf.unified.htf_bias)",
        "unified_state": unified.get("state"),
        "unified_htf_bias": decisive,
        "ema_market_bias_htf": ema_htf,
        "legacy_smc_htf_bias": (mtf or {}).get("htf_bias"),
        "timeframes": rows,
        "disagreements": disagreements,
        "note": "EMA MarketBias is an indicator-trend view shown for comparison; it is not averaged into the decision",
    }
