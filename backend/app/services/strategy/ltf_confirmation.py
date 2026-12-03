"""Lower-timeframe structural confirmation (Stage 5).

The zone reaction (one CLOSED candle trading into the zone and closing back
out, confirmation.py `_confirm_rejection`) stays the entry trigger. On top of
it each strategy declares what STRUCTURE must have happened after price
interacted with the zone:

  reaction .. the rejection close is the confirmation (range trading: a
              reaction inside a range; breakout continuation: a retest hold
              of the broken level - its breakout + displacement is already
              required to activate the candidate)
  structure . a BOS or CHoCH in the trade direction after the zone touch
              (retracement / reaction-to-zone strategies)
  choch ..... a CHoCH (or MSS, which is a CHoCH by definition) in the trade
              direction after the zone touch (reversal strategies)

Timeframes: the candidate's confirmation timeframe; for M5 confirmations the
M1 structure is checked first when M1 data is FRESH (refinement), otherwise
M5 is used and the fallback is reported (never silent). Only events from
closed candles exist in the SMC reads, so live and replay use the same rule.

Order: the zone touch is the first candle of the current continuous
interaction that opened AFTER the zone existed (its anchor bar closed); the
structure event must break at/after that touch. Structure that happened while
price traded in the range before the zone formed never confirms it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.analysis.candles import TIMEFRAME_MINUTES

REQUIREMENT = {
    "range_trading": "reaction",
    "breakout_continuation": "reaction",
    "fvg_ob_retracement": "structure",
    "supply_demand_reaction": "structure",
    "volatility_expansion": "structure",
    "sr_reversal": "choch",
    "liquidity_sweep_reversal": "choch",
    "market_structure_reversal": "choch",
}
TOUCH_LOOKBACK_BARS = 12


def _utc(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _get(c: Any, k: str) -> Any:
    return c.get(k) if isinstance(c, dict) else getattr(c, k, None)


def zone_formed_time(candidate: dict[str, Any]) -> datetime | None:
    """When the candidate's zone exists: candidates.zone_formed_time (close of
    the last bar its detector needed, e.g. a S&D zone's impulse candle);
    fallback the CLOSE of its anchor bar (engine._formed_after convention).
    None when unknown."""
    explicit = _utc(candidate.get("zone_formed_time"))
    if explicit is not None:
        return explicit
    start = _utc(candidate.get("anchor_time"))
    tf = (candidate.get("primary") or {}).get("timeframe") or candidate.get("timeframe")
    minutes = TIMEFRAME_MINUTES.get(tf or "")
    return start + timedelta(minutes=minutes) if start is not None and minutes else None


def zone_touch_time(candidate: dict[str, Any], candles: list[Any]) -> datetime | None:
    """Open time of the first of the last TOUCH_LOOKBACK_BARS closed candles
    that traded into the candidate zone (start of the current interaction).
    Candles that opened before the zone existed (zone_formed_time) are not an
    interaction with it: price trading in that range earlier must not let
    older structure count as confirmation."""
    zone = candidate.get("zone") or {}
    lo, hi = zone.get("low"), zone.get("high")
    if lo is None or hi is None:
        return None
    formed = zone_formed_time(candidate)
    first = None
    for c in candles[-TOUCH_LOOKBACK_BARS:]:
        try:
            h, l = float(_get(c, "high")), float(_get(c, "low"))
        except (TypeError, ValueError):
            continue
        opened = _utc(_get(c, "time_utc"))
        if formed is not None and (opened is None or opened < formed):
            first = None  # before the zone existed
            continue
        if l <= hi and h >= lo:
            first = first or opened
        else:
            first = None  # interaction must be continuous up to now
    return first


def evaluate(candidate: dict[str, Any], smc_reads: dict[str, Any], tf_status: dict[str, Any],
             candles_by_tf: dict[str, list[Any]]) -> dict[str, Any]:
    req = REQUIREMENT.get(candidate["strategy_id"], "structure")
    d = candidate["direction"]
    conf_tf = candidate.get("confirmation_tf") or "M5"
    out: dict[str, Any] = {"required": req, "satisfied": req == "reaction", "timeframe": None, "event_id": None,
                           "touch_time": None, "m1_refinement": None, "missing": []}
    if req == "reaction":
        out["note"] = "reaction close is the strategy's confirmation"
        return out
    touch = zone_touch_time(candidate, candles_by_tf.get(conf_tf) or [])
    formed = zone_formed_time(candidate)
    out["zone_formed_time"] = formed.isoformat() if formed else None
    out["touch_time"] = touch.isoformat() if touch else None
    if touch is None:
        out["missing"].append(f"no continuous {conf_tf} interaction with the zone in the last {TOUCH_LOOKBACK_BARS} bars"
                              + (f" since it formed ({formed.isoformat()})" if formed else ""))
        return out

    order = [conf_tf]
    if conf_tf == "M5":
        m1 = (tf_status.get("M1") or {}).get("status")
        if m1 == "fresh":
            order = ["M1", "M5"]
            out["m1_refinement"] = "used"
        else:
            out["m1_refinement"] = f"unavailable (M1 {m1 or 'missing'}); M5 structure used"
    kinds = {"CHoCH"} if req == "choch" else {"BOS", "CHoCH"}
    for tf in order:
        read = smc_reads.get(tf) or {}
        if (tf_status.get(tf) or {}).get("status") != "fresh":
            continue
        events = [e for e in read.get("events") or [] if e["direction"] == d and e["kind"] in kinds]
        events += [{**m, "kind": "MSS"} for m in read.get("mss") or [] if m["direction"] == d and req == "choch"]
        hits = [e for e in events if _utc(e.get("break_time")) is not None and _utc(e["break_time"]) >= touch]
        if hits:
            e = max(hits, key=lambda x: _utc(x["break_time"]))
            out.update(satisfied=True, timeframe=tf, event_id=f"{tf}:{e['kind']}:{d}:{e['break_time']}",
                       event_time=e["break_time"], event_level=e.get("level"))
            return out
    want = "CHoCH/MSS" if req == "choch" else "BOS/CHoCH"
    out["missing"].append(f"no {d} {want} on {'/'.join(order)} after the zone touch at {touch.isoformat()}")
    return out
