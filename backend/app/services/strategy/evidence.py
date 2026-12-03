"""Evidence Engine: one typed, deterministic list of ICT/SMC evidence.

Adapts the per-timeframe SMC reads (technical/smc.py) and the verified kill
zone (technical/sessions.py) into uniform evidence items. It detects nothing
itself and never treats missing data as positive evidence.

Item fields (when available): id, type, direction, timeframe, time (source
candle), price | low/high, status, reason, freshness_bars, source,
strength (only measured ratios, never a probability), invalidation.

Status rules:
- valid ........ supported detector, data fresh, event not older than
                 STALE_AFTER_BARS bars of its own timeframe, zone still live
- stale ........ older than STALE_AFTER_BARS, or its timeframe's data is
                 stale (newest closed bar closed more than DATA_STALE_BARS bars
                 before the analysis time)
- invalid ...... the detector says it no longer holds (filled / mitigated /
                 invalidated zone, taken liquidity, price outside the range)
- unsupported .. no validated detector (IFVG, BPR, breaker, OTE, channel,
                 flag) or unverifiable inputs (kill zone without verified UTC)

Key levels (optional `levels`, analysis/levels.py): per side the nearest
LEVEL_ITEMS_PER_SIDE support / resistance clusters and demand / supply zones
(unbroken ones first), timestamped
with their newest source swing / base candle. A support / resistance cluster
whose price has been broken through is invalid. A demand / supply zone is
invalid only once a CLOSED candle of its timeframe closed beyond its far edge
(levels.zone_invalidation, the same rule the target selector uses); a touch or
an unconfirmed move beyond it does not invalidate, and an invalidated zone
stays invalid when price returns. Age rules as above on the source timeframe.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.analysis.candles import TIMEFRAME_MINUTES
from app.services.analysis.levels import zone_state
from app.services.technical.sessions import kill_zone

STALE_AFTER_BARS = 50
DATA_STALE_BARS = 3
MIN_CANDLES = 50
UNSUPPORTED_TYPES = ("IFVG", "BPR", "BREAKER_BLOCK", "OTE", "CHANNEL", "FLAG")
SOURCE = "technical.smc"
LEVEL_SOURCE = "analysis.levels"
LEVEL_ITEMS_PER_SIDE = 4


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def timeframe_status(read: dict[str, Any] | None, timeframe: str, now: Any) -> dict[str, Any]:
    """Data availability / freshness of one timeframe's closed-candle series."""
    if not read or not read.get("candles_used"):
        return {"status": "missing", "candles": 0, "reason": "no closed candles"}
    n = read["candles_used"]
    if n < MIN_CANDLES:
        return {"status": "insufficient", "candles": n, "reason": f"fewer than {MIN_CANDLES} closed candles"}
    minutes = TIMEFRAME_MINUTES.get(timeframe)
    last, at = _utc(read.get("last_closed_time")), _utc(now)
    if minutes is None or last is None or at is None:
        return {"status": "unknown", "candles": n, "reason": "no timestamps to check freshness"}
    age = at - (last + timedelta(minutes=minutes))
    age_bars = round(age.total_seconds() / 60 / minutes, 2)
    fresh = age <= timedelta(minutes=minutes * DATA_STALE_BARS)
    return {
        "status": "fresh" if fresh else "stale",
        "candles": n,
        "last_closed_time": read.get("last_closed_time"),
        "age_bars": age_bars,
        "reason": None if fresh else f"newest closed bar closed {age_bars} bars before the analysis time",
    }


def _status(live: bool, freshness: int | None, tf_fresh: bool, reason_if_dead: str | None = None) -> tuple[str, str | None]:
    if not live:
        return "invalid", reason_if_dead
    if not tf_fresh:
        return "stale", "timeframe data is stale"
    if freshness is not None and freshness > STALE_AFTER_BARS:
        return "stale", f"{freshness} bars old (> {STALE_AFTER_BARS})"
    return "valid", None


def _ratio(value: float | None, atr: float | None) -> float | None:
    return round(value / atr, 2) if value is not None and atr else None


def evidence_for_timeframe(tf: str, read: dict[str, Any], tf_fresh: bool) -> list[dict[str, Any]]:
    last = read.get("candles_used", 0) - 1
    atr = read.get("atr")
    age = lambda idx: (last - idx) if isinstance(idx, int) else None  # noqa: E731
    items: list[dict[str, Any]] = []

    def add(kind: str, key: str, **fields: Any) -> None:
        items.append({"id": f"{tf}:{kind}:{key}", "type": kind, "timeframe": tf, "source": SOURCE, **fields})

    for ev in read.get("events") or []:
        fr = age(ev.get("break_index"))
        st, why = _status(True, fr, tf_fresh)
        add(ev["kind"], f"{ev['direction']}:{ev['break_time']}", direction=ev["direction"], time=ev["break_time"],
            price=ev["level"], status=st, reason=why, freshness_bars=fr,
            strength=None, detail={"swing_time": ev["swing_time"], "swing_label": ev.get("swing_label"),
                                   "prior_trend": ev.get("prior_trend")},
            invalidation={"condition": f"close back {'below' if ev['direction'] == 'bullish' else 'above'} the broken level",
                          "price": ev["level"]})
    for m in read.get("mss") or []:
        fr = age(m.get("break_index"))
        st, why = _status(True, fr, tf_fresh)
        add("MSS", f"{m['direction']}:{m['break_time']}", direction=m["direction"], time=m["break_time"],
            price=m["level"], status=st, reason=why, freshness_bars=fr,
            strength={"displacement_body_atr": m.get("displacement_body_atr")},
            detail={"sweep_side": m["sweep_side"], "sweep_level": m["sweep_level"], "sweep_time": m["sweep_time"],
                    "displacement_time": m["displacement_time"]},
            invalidation={"condition": f"close back {'below' if m['direction'] == 'bullish' else 'above'} the broken level",
                          "price": m["level"]})
    for d in read.get("displacements") or []:
        fr = age(d.get("index"))
        st, why = _status(True, fr, tf_fresh)
        add("DISPLACEMENT", f"{d['direction']}:{d['time']}", direction=d["direction"], time=d["time"],
            low=d["low"], high=d["high"], status=st, reason=why, freshness_bars=fr,
            strength={"body_atr": d.get("body_atr"), "body_vs_avg": d.get("body_vs_avg"), "body_ratio": d.get("body_ratio")},
            detail={"created_fvg": d.get("created_fvg"), "broke_structure": d.get("broke_structure")},
            invalidation=None)
    for z in read.get("fvgs") or []:
        live = z["state"] in ("fresh", "partial")
        st, why = _status(live, age(z.get("formed_index")), tf_fresh, f"FVG {z['state']}")
        far = z["low"] if z["direction"] == "bullish" else z["high"]
        add("FVG", f"{z['direction']}:{z['formed_time']}", direction=z["direction"], time=z["formed_time"],
            low=z["low"], high=z["high"], status=st, reason=why, freshness_bars=age(z.get("formed_index")),
            strength={"gap_atr": _ratio(z.get("gap"), atr), "fill_pct": z.get("fill_pct")},
            detail={"state": z["state"]},
            invalidation={"condition": f"close {'below' if z['direction'] == 'bullish' else 'above'} the far edge",
                          "price": far})
    for z in read.get("order_blocks") or []:
        live = z["state"] == "fresh"
        st, why = _status(live, age(z.get("ob_index")), tf_fresh, f"order block {z['state']}")
        far = z["low"] if z["direction"] == "bullish" else z["high"]
        add("ORDER_BLOCK", f"{z['direction']}:{z['ob_time']}", direction=z["direction"], time=z["ob_time"],
            low=z["low"], high=z["high"], status=st, reason=why, freshness_bars=age(z.get("ob_index")),
            strength={"width_atr": _ratio(z["high"] - z["low"], atr)},
            detail={"state": z["state"], "break_kind": z["break_kind"], "break_time": z["break_time"]},
            invalidation={"condition": f"close {'below' if z['direction'] == 'bullish' else 'above'} the zone",
                          "price": far})
    liq = read.get("liquidity") or {}
    for pool in liq.get("pools") or []:
        live = pool["state"] == "resting"
        st, why = _status(live, None, tf_fresh, "liquidity taken")
        add("LIQUIDITY_POOL", f"{pool['side']}:{pool['swing_time']}", direction=None, side=pool["side"],
            time=pool["swing_time"], price=pool["price"], status=st, reason=why, freshness_bars=None, strength=None,
            invalidation={"condition": f"price trades {'above' if pool['side'] == 'BSL' else 'below'} the pool",
                          "price": pool["price"]})
    for eq in liq.get("equal_levels") or []:
        live = eq["state"] == "resting"
        st, why = _status(live, None, tf_fresh, "equal level taken")
        add("EQUAL_LEVELS", f"{eq['kind']}:{eq['points'][1]['time']}", direction=None, side=eq["kind"],
            time=eq["points"][1]["time"], price=eq["price"], status=st, reason=why, freshness_bars=None,
            strength={"tolerance_atr": _ratio(eq.get("tolerance"), atr)},
            invalidation={"condition": "price trades beyond the equal level", "price": eq["price"]})
    for sw in liq.get("sweeps") or []:
        fr = age(sw.get("sweep_index"))
        st, why = _status(True, fr, tf_fresh)
        add("LIQUIDITY_SWEEP", f"{sw['side']}:{sw['sweep_time']}",
            direction="bearish" if sw["side"] == "BSL" else "bullish", time=sw["sweep_time"], price=sw["level"],
            status=st, reason=why, freshness_bars=fr,
            strength={"overshoot_atr": _ratio(abs(sw["extreme"] - sw["level"]), atr)},
            detail={"levels": sw.get("levels"), "close": sw["close"]}, invalidation=None)
    dr = read.get("dealing_range")
    if dr:
        live = dr.get("state") in ("premium", "discount", "equilibrium")
        st, why = _status(live, None, tf_fresh, "price outside the dealing range")
        add("DEALING_RANGE", f"{dr['low_time']}:{dr['high_time']}", direction=None, state=dr.get("state"),
            low=dr["low"], high=dr["high"], price=dr["equilibrium"], status=st, reason=why, freshness_bars=None,
            strength={"position": round(dr["position"], 3) if dr.get("position") is not None else None},
            invalidation={"condition": "close beyond the range high/low", "price": None})
    return items


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def level_evidence_id(kind: str, zone: Any) -> str:
    """Stable id of a key-level item: source timeframe, kind, newest source time."""
    t = _utc(_field(zone, "time_utc"))
    anchor = t.isoformat() if t else f"{_field(zone, 'low')}-{_field(zone, 'high')}"
    return f"{_field(zone, 'time_timeframe') or 'MTF'}:{kind}:{anchor}"


def age_in_bars(time: Any, timeframe: str | None, read: dict[str, Any] | None) -> int | None:
    """Closed bars of `timeframe` between `time` and that timeframe's newest closed bar."""
    minutes = TIMEFRAME_MINUTES.get(timeframe or "")
    start, last = _utc(time), _utc((read or {}).get("last_closed_time"))
    if minutes is None or start is None or last is None:
        return None
    return max(0, int((last - start).total_seconds() // (minutes * 60)))


def levels_evidence(
    levels: Any,
    smc_reads: dict[str, dict[str, Any]],
    timeframes: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    price = _field(levels, "current_price")
    items: list[dict[str, Any]] = []
    groups = (
        ("supports", "SUPPORT", "bullish"),
        ("resistances", "RESISTANCE", "bearish"),
        ("demand_zones", "DEMAND_ZONE", "bullish"),
        ("supply_zones", "SUPPLY_ZONE", "bearish"),
    )
    for attr, kind, direction in groups:
        kept = 0
        zones = list(_field(levels, attr) or [])
        sd_zone = kind.endswith("_ZONE")

        def beyond(z: Any) -> bool:
            lo, hi = _field(z, "low"), _field(z, "high")
            return price is not None and lo is not None and hi is not None and (
                price < lo if direction == "bullish" else price > hi)

        def broken(z: Any) -> bool:
            if sd_zone:  # closed-candle rule (levels.zone_invalidation), never the live price
                return bool(_field(z, "invalidated"))
            return beyond(z)

        # Unbroken levels first (nearest first, the engine's order), then broken
        # ones; zones price currently trades beyond (not yet closed through) rank
        # after the ones still ahead, as before.
        zones.sort(key=lambda z: (broken(z), beyond(z)))
        for zone in zones:
            if kept >= LEVEL_ITEMS_PER_SIDE:
                break
            low, high = _field(zone, "low"), _field(zone, "high")
            if low is None or high is None:
                continue
            kept += 1
            tf = _field(zone, "time_timeframe")
            fresh_tf = (timeframes.get(tf or "") or {}).get("status") == "fresh"
            fr = age_in_bars(_field(zone, "time_utc"), tf, smc_reads.get(tf or ""))
            side = "below" if direction == "bullish" else "above"
            if sd_zone:
                inv_time = _utc(_field(zone, "invalidated_time"))
                dead_why = f"closed {side} the zone" + (f" at {inv_time.isoformat()}" if inv_time else "")
            else:
                dead_why = f"price broke {side} the level"
            if _utc(_field(zone, "time_utc")) is None:
                st, why = "unknown", "no source time"
            else:
                st, why = _status(not broken(zone), fr, fresh_tf, dead_why)
            far = low if direction == "bullish" else high
            items.append({
                "id": level_evidence_id(kind, zone), "type": kind, "timeframe": tf or "MTF",
                "source": LEVEL_SOURCE, "direction": direction,
                "time": _utc(_field(zone, "time_utc")).isoformat() if _utc(_field(zone, "time_utc")) else None,
                "low": low, "high": high, "price": _field(zone, "price"),
                "status": st, "reason": why, "freshness_bars": fr,
                "strength": {"touches": _field(zone, "touches"), "untouched": bool(_field(zone, "is_fresh"))}
                if sd_zone else {"touches": _field(zone, "touches")},
                "detail": {"timeframes": list(_field(zone, "timeframes") or []),
                           **({"state": zone_state(zone)} if sd_zone else {})},
                "invalidation": {"condition": f"close {'below' if direction == 'bullish' else 'above'} the level",
                                 "price": far},
            })
    return items


def build_evidence(
    smc_reads: dict[str, dict[str, Any]],
    now: Any,
    levels: Any = None,
) -> dict[str, Any]:
    timeframes: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    for tf, read in (smc_reads or {}).items():
        status = timeframe_status(read, tf, now)
        timeframes[tf] = status
        if status["status"] in ("missing", "insufficient"):
            continue
        items += evidence_for_timeframe(tf, read, status["status"] == "fresh")
    if levels is not None:
        items += levels_evidence(levels, smc_reads or {}, timeframes)

    m1 = (smc_reads or {}).get("M1") or {}
    kz = kill_zone(now, m1.get("last_closed_time"))
    items.append({"id": "MTF:KILL_ZONE", "type": "KILL_ZONE", "timeframe": "MTF", "source": "technical.sessions",
                  "direction": None, "time": _utc(now).isoformat() if _utc(now) else None,
                  "status": kz["status"], "reason": kz["reason"], "freshness_bars": None, "strength": None,
                  "detail": {k: kz.get(k) for k in ("ny_time", "ny_utc_offset", "active", "in_killzone")},
                  "invalidation": None})
    for kind in UNSUPPORTED_TYPES:
        items.append({"id": f"MTF:{kind}", "type": kind, "timeframe": "MTF", "source": None, "direction": None,
                      "status": "unsupported", "reason": "no validated detector", "freshness_bars": None,
                      "strength": None, "invalidation": None})

    counts: dict[str, int] = {}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    return {
        "items": items,
        "timeframes": timeframes,
        "counts": counts,
        "rules": {"stale_after_bars": STALE_AFTER_BARS, "data_stale_bars": DATA_STALE_BARS, "min_candles": MIN_CANDLES},
    }
