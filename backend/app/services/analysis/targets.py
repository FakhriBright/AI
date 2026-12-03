"""Liquidity-aware target candidates and selection (Trade Plan, Stage 3).

Candidates are EXISTING detector objects only (nothing is estimated):
  liquidity_pool .. nearest resting BSL (upside) / SSL (downside) per timeframe
                    (technical/smc.py liquidity pools; id = evidence id)
  equal_levels .... resting EQH (upside, at the higher of the two highs) /
                    EQL (downside, at the lower of the two lows)
  sr_cluster ...... key-level clusters (analysis/levels.py; the previous target)
  zone_boundary ... the near edge of an opposing supply (upside) / demand
                    (downside) zone; zones price already closed through
                    (levels.py `invalidated`) are excluded
M1 objects are excluded (microstructure noise). Taken (swept) liquidity is
never a target.

Selection for one plan (entry, final stop, spread cost, minimum RR):
  1. only candidates beyond entry in the trade direction;
  2. meaningful objectives: resting liquidity (pool / EQH / EQL), an S/R
     cluster formed by >= 2 swings, or an opposing zone edge. Single-swing
     clusters are weak and only used when nothing meaningful exists;
  3. the PRIMARY target is the NEAREST meaningful objective: price has to
     deal with it first, so anything beyond it is not the plan's target.
     The RR is NEVER used to choose the target (choosing a farther level
     until the RR passes would be target shopping / a fake RR); the RR of the
     chosen target is computed and the Trade Plan's minimum-RR gate decides.
  4. alternatives beyond it are listed for information, flagged blocked_by
     the nearer objectives in between;
  5. no candidate beyond entry -> no target (the plan stays WAIT).
"""

from __future__ import annotations

import math
from typing import Any

from app.services.strategy.evidence import level_evidence_id

TF_RANK = {"M5": 1, "M15": 2, "M30": 3, "H1": 4, "H4": 5, "D1": 6}
KIND_PRIORITY = {"liquidity_pool": 0, "equal_levels": 0, "sr_cluster": 1, "zone_boundary": 2}
OBSTACLE_KINDS = {"sr_cluster", "zone_boundary"}
MIN_OBSTACLE_TOUCHES = 2


def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def collect_target_candidates(smc_reads: dict[str, dict[str, Any]], levels: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tf, read in (smc_reads or {}).items():
        if tf not in TF_RANK:
            continue
        liq = (read or {}).get("liquidity") or {}
        for p in liq.get("pools") or []:
            if p.get("state") != "resting" or _num(p.get("price")) is None:
                continue
            out.append({"id": f"{tf}:LIQUIDITY_POOL:{p['side']}:{p['swing_time']}", "kind": "liquidity_pool",
                        "side": "upside" if p["side"] == "BSL" else "downside", "price": p["price"],
                        "timeframe": tf, "label": p["side"], "touches": 1, "source": "technical.smc liquidity"})
        for e in liq.get("equal_levels") or []:
            if e.get("state") != "resting":
                continue
            pts = [_num(x.get("price")) for x in e.get("points") or []]
            if not pts or any(x is None for x in pts):
                continue
            high = e["kind"] == "EQH"
            out.append({"id": f"{tf}:EQUAL_LEVELS:{e['kind']}:{e['points'][1]['time']}", "kind": "equal_levels",
                        "side": "upside" if high else "downside", "price": max(pts) if high else min(pts),
                        "timeframe": tf, "label": e["kind"], "touches": 2, "source": "technical.smc equal levels"})
    if levels is not None:
        for attr, kind, side in (("resistances", "RESISTANCE", "upside"), ("supports", "SUPPORT", "downside")):
            for z in _field(levels, attr) or []:
                tf = _field(z, "time_timeframe")
                tfs = [t for t in (_field(z, "timeframes") or []) if t in TF_RANK]
                if not tfs or _num(_field(z, "price")) is None:
                    continue  # M1-only cluster or no price
                out.append({"id": level_evidence_id(kind, z), "kind": "sr_cluster", "side": side,
                            "price": _field(z, "price"), "timeframe": max(tfs, key=TF_RANK.get),
                            "label": kind, "touches": _field(z, "touches") or 0, "source": "analysis.levels"})
        price = _num(_field(levels, "current_price"))
        for attr, kind, side, edge in (("supply_zones", "SUPPLY_ZONE", "upside", "low"),
                                       ("demand_zones", "DEMAND_ZONE", "downside", "high")):
            for z in _field(levels, attr) or []:
                tf = _field(z, "time_timeframe")
                lo, hi = _num(_field(z, "low")), _num(_field(z, "high"))
                if tf not in TF_RANK or lo is None or hi is None or price is None:
                    continue
                if (side == "upside" and lo <= price) or (side == "downside" and hi >= price):
                    continue  # price already inside / beyond the zone: not an objective ahead
                if _field(z, "invalidated"):
                    continue  # price already closed through the zone: no longer an obstacle
                out.append({"id": level_evidence_id(kind, z), "kind": "zone_boundary", "side": side,
                            "price": _field(z, edge), "timeframe": tf, "label": kind, "touches": 2,
                            "source": "analysis.levels zones"})
    return out


def select_target(
    direction: str,
    entry: float,
    stop: float,
    cost: float | None,
    threshold: float,
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """{"primary": candidate|None, "alternatives": [...], "reason": str}."""
    from app.services.analysis.trade_plan import RR_EPSILON, effective_rr

    bullish = direction == "bullish"
    side = "upside" if bullish else "downside"
    ahead = [c for c in candidates if c["side"] == side and _num(c["price"]) is not None
             and ((c["price"] > entry) if bullish else (c["price"] < entry))]
    if not ahead:
        return {"primary": None, "alternatives": [], "reason": "no liquidity / structure objective beyond entry"}

    def meaningful(c: dict[str, Any]) -> bool:
        return c["kind"] != "sr_cluster" or (c.get("touches") or 0) >= MIN_OBSTACLE_TOUCHES

    rows = []
    for c in ahead:
        dist = abs(c["price"] - entry)
        rr = effective_rr(direction, entry, stop, c["price"], cost)
        rows.append({**c, "distance": round(dist, 10), "rr": None if rr is None else round(rr, 4),
                     "meets_min_rr": rr is not None and rr >= threshold - RR_EPSILON, "meaningful": meaningful(c)})
    # Nearest first; at equal distance liquidity before structure, higher TF first.
    rows.sort(key=lambda r: (r["distance"], KIND_PRIORITY[r["kind"]], -TF_RANK.get(r["timeframe"], 0), r["id"]))
    pool = [r for r in rows if r["meaningful"]] or rows
    primary = pool[0]
    for r in rows:
        r["blocked_by"] = [o["id"] for o in pool if o["distance"] < r["distance"]][:3]
    kind = primary["kind"].replace("_", " ")
    weak = "" if primary["meaningful"] else " (only weak single-swing levels ahead)"
    reason = (f"nearest meaningful objective: {primary['timeframe']} {primary['label']} {kind}{weak}; "
              f"RR {primary['rr']} {'>=' if primary['meets_min_rr'] else '<'} minimum {threshold:.2f} "
              "(RR is not used to pick the target)")
    return {"primary": primary, "alternatives": [r for r in rows if r is not primary][:3], "reason": reason}
