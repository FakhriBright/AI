"""Trade lifecycle (Stage 4): state of the active strategy, kept in memory.

States
  WATCH ................ eligible setup, price more than APPROACH_ATR away
  APPROACHING .......... latest closed candle within APPROACH_ATR of the zone
  IN_ZONE .............. latest closed candle traded into the zone (first bar)
  WAITING_CONFIRMATION . price has been in the zone for more than one closed
                         bar without a confirming close, OR the confirming
                         close happened but the Trade Plan is not executable
                         (stop / target / net RR / evidence) - blockers listed
  ENTRY_VALID .......... confirming close on FRESH confirmation-timeframe data
                         + Trade Plan built from THIS strategy
                         is BUY/SELL (structural stop, target, net RR >=
                         minimum_rr) + evidence valid and fresh + no close
                         beyond the invalidation
  INVALIDATED .......... a closed candle beyond the invalidation price, or the
                         detector invalidated the primary evidence
  EXPIRED .............. evidence stale / used up / out of range, no
                         confirmation within the strategy's expiry_bars, or
                         the entry bar has passed (setup consumed)

Every positional state is computed from CLOSED candles of the candidate's
confirmation timeframe, never from the live tick, so it changes only when a
bar closes (no flicker). INVALIDATED and EXPIRED are terminal for a setup
(candidate key); ENTRY_VALID may only stay ENTRY_VALID during its bar or end
in EXPIRED / INVALIDATED. Shadow mode: nothing here sends an order.

State is in-process memory only (no database); a restart starts empty.
"""

from __future__ import annotations

import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from app.services.strategy.candidates import bars_between
from app.services.strategy.ltf_confirmation import _utc, zone_formed_time

STATES = (
    "WATCH", "APPROACHING", "IN_ZONE", "WAITING_CONFIRMATION",
    "ENTRY_VALID", "INVALIDATED", "EXPIRED",
)
TERMINAL = {"INVALIDATED", "EXPIRED"}
PRE_ENTRY = {"WATCH", "APPROACHING", "IN_ZONE", "WAITING_CONFIRMATION"}
APPROACH_ATR = 1.0
MAX_ALERTS = 50
MAX_TRANSITIONS = 100
MAX_SWITCHES = 20
MAX_RETIRED = 300

SEVERITY = {
    "WATCH": "info", "APPROACHING": "info", "IN_ZONE": "notice",
    "WAITING_CONFIRMATION": "notice", "ENTRY_VALID": "success",
    "INVALIDATED": "warning", "EXPIRED": "muted",
}


def transition_allowed(previous: str | None, new: str) -> bool:
    """Validity of a lifecycle transition for the SAME setup (candidate key)."""
    if new not in STATES:
        return False
    if previous is None:
        return True
    if previous in TERMINAL:
        return False
    if previous == "ENTRY_VALID":
        return new in ("ENTRY_VALID", "EXPIRED", "INVALIDATED")
    return True


def _p(value: Any) -> str:
    """Price for reason text: float noise removed (10 significant digits)."""
    return f"{value:.10g}" if isinstance(value, float) else str(value)


def _candle(c: Any) -> tuple[float, float, float] | None:
    get = (lambda k: c.get(k)) if isinstance(c, dict) else (lambda k: getattr(c, k, None))
    try:
        return float(get("high")), float(get("low")), float(get("close"))
    except (TypeError, ValueError):
        return None


def _touches(candle: tuple[float, float, float] | None, low: float, high: float) -> bool:
    return candle is not None and candle[1] <= high and candle[0] >= low


def _opened_before(candle: Any, moment: Any) -> bool:
    """True when the candle's open time is before `moment` (unknown time: True,
    an undated candle is never accepted as a post-formation interaction)."""
    raw = candle.get("time_utc") if isinstance(candle, dict) else getattr(candle, "time_utc", None)
    opened = _utc(raw)
    return opened is None or opened < moment


def rejection_confirmed(direction: str, low: float, high: float, candle: Any) -> bool:
    """The strategy confirmation rule (same rule as confirmation.py
    `_confirm_rejection` with trigger = zone top / bottom)."""
    k = _candle(candle)
    if k is None:
        return False
    if direction == "bullish":
        return k[1] <= high and k[2] > high
    return k[0] >= low and k[2] < low


def compute_state(
    candidate: dict[str, Any],
    candles: list[Any],
    plan: dict[str, Any],
    plan_carried: bool,
    structure: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Lifecycle state of one candidate from its confirmation-timeframe CLOSED
    candles and the Trade Plan (pure function). `structure` = the strategy's
    LTF structural confirmation (ltf_confirmation.evaluate); when given and
    not satisfied, a reaction close alone stays WAITING_CONFIRMATION."""
    if not candidate.get("eligible"):
        state = "INVALIDATED" if candidate.get("invalidated") else "EXPIRED"
        return state, list(candidate.get("blockers") or [])
    zone = candidate["zone"]
    low, high, inv = zone["low"], zone["high"], candidate["invalidation_price"]
    d = candidate["direction"]
    last = _candle(candles[-1]) if candles else None
    prev = _candle(candles[-2]) if len(candles) > 1 else None
    if last is None:
        return "WATCH", ["no closed confirmation candle"]

    if (d == "bullish" and last[2] < inv) or (d == "bearish" and last[2] > inv):
        return "INVALIDATED", [f"closed candle {_p(last[2])} beyond the invalidation {_p(inv)}"]

    # Chronology: the zone must exist before a candle can touch or react to it
    # (a S&D zone's own impulse candle opens inside it and closes beyond it -
    # that is its formation, not a reaction).
    formed = zone_formed_time(candidate)
    if formed is not None:
        if _opened_before(candles[-1], formed):
            return "WATCH", [f"zone formed at {formed.isoformat()}; waiting for the first interaction after it"]
        if prev is not None and _opened_before(candles[-2], formed):
            prev = None

    if rejection_confirmed(d, low, high, candles[-1]):
        blockers = []
        conf_status = candidate.get("confirmation_tf_status", "fresh")
        if conf_status != "fresh":
            blockers.append(f"{candidate.get('confirmation_tf')} confirmation data {conf_status}")
        if structure is not None and not structure.get("satisfied"):
            blockers += [f"LTF structure missing: {m}" for m in structure.get("missing") or ["not confirmed"]]
        action = plan.get("action")
        if not plan_carried:
            blockers.append("the Trade Plan is not built from this strategy")
        elif action not in ("BUY", "SELL"):
            blockers.append(f"Trade Plan {plan.get('status')}: action {action}")
            blockers += [w for w in (plan.get("warnings") or [])[-2:]]
        elif (action == "BUY") != (d == "bullish"):
            blockers.append("Trade Plan direction differs from the strategy")
        if not blockers:
            return "ENTRY_VALID", []
        return "WAITING_CONFIRMATION", blockers

    if _touches(last, low, high):
        if _touches(prev, low, high):
            return "WAITING_CONFIRMATION", ["no confirming close yet (needs a close back "
                                            + ("above " + _p(high) if d == "bullish" else "below " + _p(low)) + ")"]
        return "IN_ZONE", ["price entered the zone; waiting for a confirming close"]

    atr = candidate.get("atr")
    gap = max(low - last[2], last[2] - high, 0.0)
    if atr and gap / atr <= APPROACH_ATR:
        return "APPROACHING", [f"closed {round(gap / atr, 2)} ATR from the zone"]
    return "WATCH", [f"closed {round(gap / atr, 2)} ATR from the zone" if atr else "waiting for price to reach the zone"]


@dataclass
class SymbolState:
    active: dict[str, Any] | None = None
    retired: "OrderedDict[str, dict[str, Any]]" = field(default_factory=OrderedDict)
    alerts: deque = field(default_factory=lambda: deque(maxlen=MAX_ALERTS))
    transitions: deque = field(default_factory=lambda: deque(maxlen=MAX_TRANSITIONS))
    switches: deque = field(default_factory=lambda: deque(maxlen=MAX_SWITCHES))
    alert_ids: set = field(default_factory=set)
    rejected_transitions: int = 0


class LifecycleStore:
    """In-memory lifecycle state per symbol (thread-safe; no persistence)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._symbols: dict[str, SymbolState] = {}

    def state(self, symbol: str) -> SymbolState:
        with self._lock:
            return self._symbols.setdefault(symbol, SymbolState())

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def snapshot(self, symbol: str) -> dict[str, Any]:
        with self._lock:
            st = self.state(symbol)
            return {
                "active": dict(st.active) if st.active else None,
                "alerts": list(st.alerts)[::-1],
                "transitions": list(st.transitions)[::-1],
                "switches": list(st.switches)[::-1],
                "rejected_transitions": st.rejected_transitions,
            }

    def reset(self, symbol: str | None = None) -> None:
        with self._lock:
            if symbol is None:
                self._symbols.clear()
            else:
                self._symbols.pop(symbol, None)


DEFAULT_STORE = LifecycleStore()


def _alert(symbol: str, cand: dict[str, Any], state: str, previous: str | None, bar_time: Any,
           now: Any, reasons: list[str], plan: dict[str, Any]) -> dict[str, Any]:
    zone = cand.get("zone") or {}
    entry = state == "ENTRY_VALID"
    return {
        "id": f"{symbol}:{cand['key']}:{state}:{bar_time}",
        "symbol": symbol,
        "time_utc": now,
        "bar_time": bar_time,
        "strategy_id": cand["strategy_id"],
        "strategy": cand["name"],
        "direction": cand["direction"],
        "timeframe": cand["timeframe"],
        "state": state,
        "previous_state": previous,
        "severity": SEVERITY.get(state, "info"),
        "zone": {"low": zone.get("low"), "high": zone.get("high")},
        "invalidation_price": cand.get("invalidation_price"),
        # Plan values are copied from the Trade Plan, never computed here.
        "plan": {k: plan.get(k) for k in ("action", "status", "entry_price", "stop_price", "target_price",
                                          "rr_ratio", "rr_net")} if entry else {"action": plan.get("action"),
                                                                                  "status": plan.get("status")},
        "reasons": reasons[:3],
        "shadow_mode": True,
    }


def record(
    store: LifecycleStore,
    symbol: str,
    cand: dict[str, Any],
    state: str,
    reasons: list[str],
    bar_time: Any,
    now: Any,
    plan: dict[str, Any],
) -> dict[str, Any] | None:
    """Store the active setup's state; on a change, log the transition and
    raise one alert (deduplicated by setup, state and bar). Invalid
    transitions are refused and counted, never applied."""
    with store.lock:
        st = store.state(symbol)
        active = st.active if st.active and st.active.get("key") == cand["key"] else None
        previous = active.get("state") if active else None
        if not transition_allowed(previous, state):
            st.rejected_transitions += 1
            return None
        if active is None:
            st.active = {
                "key": cand["key"], "strategy_id": cand["strategy_id"], "name": cand["name"],
                "direction": cand["direction"], "timeframe": cand["timeframe"],
                "since_bar": bar_time, "since_time": now, "anchor_time": cand.get("anchor_time"),
                "score": cand.get("score"), "state": state, "state_since_bar": bar_time, "entry_bar": None,
            }
            active = st.active
        active["score"] = cand.get("score")
        active["zone"] = dict(cand.get("zone") or {})
        if state == "ENTRY_VALID" and active.get("entry_bar") is None:
            active["entry_bar"] = bar_time
        alert = None
        if previous != state:
            active["state"], active["state_since_bar"] = state, bar_time
            st.transitions.append({"key": cand["key"], "strategy_id": cand["strategy_id"],
                                   "direction": cand["direction"], "from": previous, "to": state,
                                   "bar_time": bar_time, "time_utc": now, "reasons": reasons[:2]})
            alert = _alert(symbol, cand, state, previous, bar_time, now, reasons, plan)
            if alert["id"] not in st.alert_ids:
                st.alerts.append(alert)
                st.alert_ids.add(alert["id"])
                if len(st.alert_ids) > MAX_ALERTS * 4:
                    st.alert_ids = {a["id"] for a in st.alerts}
            else:
                alert = None
        if state in TERMINAL:
            retire(store, symbol, cand["key"], state, bar_time)
        return alert


def rekey(store: LifecycleStore, symbol: str, old: str, new: str) -> None:
    """The detectors re-identified the active setup (e.g. a new swing joined
    its S/R cluster): keep its lifecycle memory under the new key."""
    with store.lock:
        st = store.state(symbol)
        if st.active and st.active.get("key") == old:
            st.active["key"] = new


def retire(store: LifecycleStore, symbol: str, key: str, state: str, bar_time: Any) -> None:
    with store.lock:
        st = store.state(symbol)
        st.retired[key] = {"state": state, "bar_time": bar_time}
        while len(st.retired) > MAX_RETIRED:
            st.retired.popitem(last=False)
        if st.active and st.active.get("key") == key:
            st.active = None


def bars_since(start: Any, end: Any, timeframe: str) -> int | None:
    return bars_between(start, end, timeframe)
