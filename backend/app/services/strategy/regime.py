"""Market regime per timeframe (deterministic, from measured detector output).

Inputs per timeframe come from technical/smc.py: confirmed swing labels, the
structure events (BOS/CHoCH with bar indexes), current ATR and its median
baseline, and the dealing range. Thresholds (documented, tested at their
boundaries):

  MIN_CANDLES = 50          fewer closed candles -> UNKNOWN
  MIN_LABELED_SWINGS = 4    fewer labeled swings (HH/HL/LH/LL) -> UNKNOWN
  EXPANSION_ATR_RATIO = 1.5 current ATR >= 1.5 x median ATR -> VOLATILE
  TREND_VOTES = 3           >= 3 of the last 4 labeled swings agree (HH/HL up,
                            LH/LL down) AND the latest structure event points
                            the same way -> TRENDING
  RECENT_EVENT_BARS = 30    a structure event within the last 30 bars is
                            "recent"

Order: UNKNOWN (insufficient data) -> VOLATILE -> TRENDING -> TRANSITIONAL
(the latest recent event is a CHoCH, or swings disagree with the latest
event) -> RANGING (no recent event and price inside the dealing range) ->
TRANSITIONAL (anything else: mixed evidence). A regime is a description,
never a trade recommendation.
"""

from __future__ import annotations

from typing import Any

MIN_CANDLES = 50
MIN_LABELED_SWINGS = 4
EXPANSION_ATR_RATIO = 1.5
TREND_VOTES = 3
RECENT_EVENT_BARS = 30

REGIMES = ("TRENDING", "RANGING", "VOLATILE", "TRANSITIONAL", "UNKNOWN")


def classify_regime(read: dict[str, Any] | None) -> dict[str, Any]:
    if not read:
        return {"regime": "UNKNOWN", "direction": None, "reasons": ["no data"], "metrics": {}}
    n = read.get("candles_used") or 0
    labels = [s["label"] for s in read.get("swings") or [] if s.get("label")]
    atr, base = read.get("atr"), read.get("atr_baseline")
    events = read.get("events") or []
    last_event = events[-1] if events else None
    bars_since = (n - 1 - last_event["break_index"]) if last_event else None
    recent = bars_since is not None and bars_since <= RECENT_EVENT_BARS
    last4 = labels[-4:]
    up = sum(1 for lb in last4 if lb in ("HH", "HL"))
    down = sum(1 for lb in last4 if lb in ("LH", "LL"))
    ratio = round(atr / base, 2) if atr and base else None
    dr = read.get("dealing_range") or {}
    metrics = {
        "candles": n, "labeled_swings": len(labels), "atr": atr, "atr_baseline": base, "atr_ratio": ratio,
        "up_votes": up, "down_votes": down,
        "last_event": f"{last_event['kind']} {last_event['direction']}" if last_event else None,
        "bars_since_last_event": bars_since, "range_state": dr.get("state"),
    }

    def out(regime: str, direction: str | None, *reasons: str) -> dict[str, Any]:
        return {"regime": regime, "direction": direction, "reasons": list(reasons), "metrics": metrics}

    if n < MIN_CANDLES:
        return out("UNKNOWN", None, f"only {n} closed candles (< {MIN_CANDLES})")
    if len(labels) < MIN_LABELED_SWINGS:
        return out("UNKNOWN", None, f"only {len(labels)} labeled swings (< {MIN_LABELED_SWINGS})")
    if ratio is None:
        return out("UNKNOWN", None, "no ATR baseline")

    event_dir = last_event["direction"] if last_event else None
    if ratio >= EXPANSION_ATR_RATIO:
        return out("VOLATILE", event_dir if recent else None,
                   f"ATR {ratio}x its median (>= {EXPANSION_ATR_RATIO})")
    if up >= TREND_VOTES and event_dir == "bullish":
        return out("TRENDING", "bullish", f"{up}/4 swings HH/HL", f"latest {metrics['last_event']}")
    if down >= TREND_VOTES and event_dir == "bearish":
        return out("TRENDING", "bearish", f"{down}/4 swings LH/LL", f"latest {metrics['last_event']}")
    if recent and last_event["kind"] == "CHoCH":
        return out("TRANSITIONAL", event_dir, f"recent CHoCH {event_dir} ({bars_since} bars ago)")
    if not recent and dr.get("state") in ("premium", "discount", "equilibrium"):
        return out("RANGING", None,
                   f"no structure break in the last {RECENT_EVENT_BARS} bars",
                   f"price inside the dealing range {dr.get('low')}-{dr.get('high')}")
    return out("TRANSITIONAL", event_dir if recent else None,
               f"mixed evidence (swings up {up}/down {down}, latest {metrics['last_event']})")
