"""Outcome evaluator: what would have happened to each replay signal.

Pure and deterministic (stdlib only). It never generates signals: it takes
the Trade Plan levels the replay produced (entry / stop / target at signal
time t, built from candles CLOSED at t) and walks the M1 bars that open at or
after t, in time order.

Price model (see ASSUMPTIONS, stored with every result):
  * candle OHLC are Bid; Ask = Bid + spread, spread = bar.spread (points) x
    point, applied to the whole bar. Missing bar spread -> 0, the trade is
    flagged `spread_missing` (net R then equals gross R for that bar).
  * BUY: fills at Ask, closes at Bid (SL hit: Bid low <= SL; TP hit: Bid
    high >= TP). SELL: fills at Bid, closes at Ask (SL hit: Ask high >= SL;
    TP hit: Ask low <= TP).
  * 1R = |plan entry - plan stop| (the plan's own risk, as the RR gate uses).
  * Net R uses the spread; gross R is the SAME simulation with spread 0
    (the outcome itself may differ: the spread can trigger a stop).

Fill modes:
  * next_bar_open (default): market order at the open of the first M1 bar
    opening at/after the signal time.
  * limit_at_plan_entry: limit at the plan entry price, alive for
    `limit_expiry_minutes`; filled at the limit price (no price improvement).

Status per signal:
  rejected_at_fill ...... market fill price already beyond SL or TP
  expired_without_fill .. limit not filled in time (or target reached first
                          when cancel_if_target_before_fill)
  sl_hit / tp_hit ....... resolved
  ambiguous ............. SL and TP both reachable inside one M1 bar (no
                          intrabar order available) - never resolved in
                          anyone's favour; reported with best/worst bounds
  unresolved ............ no fill data, or filled but neither level reached
                          before the data ends / max_hold_minutes

Gaps: a bar OPENING beyond the stop exits at that open (worse than the stop);
a bar opening beyond the target exits at the target (no positive slippage).
"""

from __future__ import annotations

import bisect
import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

EVALUATOR_VERSION = "1"

ASSUMPTIONS = [
    "OHLC are Bid prices; Ask = Bid + bar spread (points x point) for the whole bar",
    "missing bar spread = 0 (trade flagged spread_missing)",
    "market fill at the open of the first M1 bar opening at/after the signal (next_bar_open)",
    "a market fill already beyond SL or TP is not taken (rejected_at_fill)",
    "SL and TP both reachable in one M1 bar = ambiguous (intrabar order unknown)",
    "gap through SL exits at the bar open; gap through TP exits at TP (no positive slippage)",
    "limit orders fill at the limit price (no improvement); SL beyond the limit cannot be reached before the fill",
    "no commission, no swap, no slippage beyond the gap rule (data unavailable)",
    "each signal is evaluated independently (no position limits, netting or overlap rules)",
    "R = |plan entry - plan stop|; money P&L not computed (no position sizing)",
]

DEFAULT_SESSIONS = (("asia", 0, 7), ("london", 7, 12), ("new_york", 12, 21), ("off_hours", 21, 24))


@dataclass(frozen=True)
class EvaluatorConfig:
    fill_mode: str = "next_bar_open"          # or "limit_at_plan_entry"
    limit_expiry_minutes: int = 60
    cancel_if_target_before_fill: bool = True  # limit mode only
    max_hold_minutes: int | None = None        # None = until the data ends
    sessions_utc: tuple = DEFAULT_SESSIONS      # (name, start_hour, end_hour) by fill / signal time

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["sessions_utc"] = [list(s) for s in self.sessions_utc]
        return d


@dataclass
class Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    spread_points: int | None


@dataclass
class Signal:
    id: str
    symbol: str
    time: datetime          # signal time: close of the bar the decision used
    direction: str          # bullish (BUY) / bearish (SELL)
    entry: float
    stop: float
    target: float
    strategy: str | None = None
    timeframe: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def parse_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _r6(x: float | None) -> float | None:
    return None if x is None else round(x, 6)


class _Path:
    """Bid/Ask view of the bars for one direction and spread setting."""

    def __init__(self, bars: list[Bar], point: float, digits: int | None, use_spread: bool):
        self.bars, self.point, self.digits, self.use_spread = bars, point, digits, use_spread

    def spread(self, bar: Bar) -> tuple[float, bool]:
        if not self.use_spread:
            return 0.0, False
        if bar.spread_points is None:
            return 0.0, True
        return bar.spread_points * self.point, False

    def px(self, value: float) -> float:
        return round(value, self.digits) if self.digits is not None else value


def session_of(t: datetime, sessions) -> str:
    h = t.hour
    for name, start, end in sessions:
        if start <= h < end:
            return name
    return "unknown"


def simulate(sig: Signal, bars: list[Bar], times: list[datetime], point: float, digits: int | None,
             cfg: EvaluatorConfig, use_spread: bool = True) -> dict[str, Any]:
    p = _Path(bars, point, digits, use_spread)
    buy = sig.direction == "bullish"
    risk = abs(sig.entry - sig.stop)
    out: dict[str, Any] = {"status": None, "fill_time": None, "fill_price": None, "exit_time": None,
                           "exit_price": None, "r": None, "spread_missing": False, "reason": None,
                           "r_if_sl": None, "r_if_tp": None}
    if risk <= 0 or not ((buy and sig.stop < sig.entry < sig.target) or (not buy and sig.target < sig.entry < sig.stop)):
        out.update(status="unresolved", reason="invalid plan geometry")
        return out

    i = bisect.bisect_left(times, sig.time)
    if i >= len(bars):
        out.update(status="unresolved", reason="no bar after the signal")
        return out

    def r_of(fill: float, exit_: float) -> float:
        return (exit_ - fill) / risk if buy else (fill - exit_) / risk

    # ------------------------------------------------------------ fill
    fill_i = None
    if cfg.fill_mode == "next_bar_open":
        b = bars[i]
        sp, miss = p.spread(b)
        out["spread_missing"] |= miss
        bid_open, ask_open = b.open, b.open + sp
        mark = bid_open if buy else ask_open          # the price the position closes at
        if (buy and (mark <= sig.stop or mark >= sig.target)) or (not buy and (mark >= sig.stop or mark <= sig.target)):
            out.update(status="rejected_at_fill", reason="price already beyond SL/TP at the fill",
                       fill_time=b.time.isoformat())
            return out
        fill = p.px(ask_open if buy else bid_open)
        fill_i = i
        same_bar_fill_at_open = True
    elif cfg.fill_mode == "limit_at_plan_entry":
        expiry = sig.time + timedelta(minutes=cfg.limit_expiry_minutes)
        j = i
        while j < len(bars) and bars[j].time < expiry:
            b = bars[j]
            sp, miss = p.spread(b)
            if buy:
                touched = b.low + sp <= sig.entry
                target_first = b.high >= sig.target and not touched
            else:
                touched = b.high + sp >= sig.entry
                target_first = b.low + sp <= sig.target and not touched
            if touched:
                out["spread_missing"] |= miss
                # The bar opened beyond the stop as well: the fill would already
                # be on the wrong side of the SL (same rule as a market fill).
                mark_open = b.open if buy else b.open + sp
                if (buy and mark_open <= sig.stop) or (not buy and mark_open >= sig.stop):
                    out.update(status="rejected_at_fill", reason="bar opened beyond the SL at the limit fill",
                               fill_time=b.time.isoformat())
                    return out
                fill_i = j
                break
            if target_first and cfg.cancel_if_target_before_fill:
                out.update(status="expired_without_fill", reason="target reached before the limit filled")
                return out
            j += 1
        if fill_i is None:
            out.update(status="expired_without_fill" if j < len(bars) else "unresolved",
                       reason="limit not filled before expiry" if j < len(bars) else "data ended before the limit filled")
            return out
        fill = p.px(sig.entry)
        same_bar_fill_at_open = False
    else:
        raise ValueError(f"unknown fill_mode {cfg.fill_mode!r}")

    out["fill_time"], out["fill_price"] = bars[fill_i].time.isoformat(), fill
    out["r_if_sl"] = _r6(r_of(fill, sig.stop))
    out["r_if_tp"] = _r6(r_of(fill, sig.target))

    # ------------------------------------------------------------ exit
    hold_end = None
    if cfg.max_hold_minutes is not None:
        hold_end = bars[fill_i].time + timedelta(minutes=cfg.max_hold_minutes)
    for j in range(fill_i, len(bars)):
        b = bars[j]
        if hold_end is not None and b.time >= hold_end:
            out.update(status="unresolved", reason="max hold reached")
            return out
        sp, miss = p.spread(b)
        out["spread_missing"] |= miss
        # The position closes at Bid (BUY) / Ask (SELL).
        o, hi, lo = (b.open, b.high, b.low) if buy else (b.open + sp, b.high + sp, b.low + sp)
        first_bar = j == fill_i
        # Gap at the open (the open is the first price of the bar). Not on the
        # fill bar: a market fill IS that open (checked above); a limit fill
        # happens after it (checked in the limit branch).
        if not first_bar:
            if (buy and o <= sig.stop) or (not buy and o >= sig.stop):
                out.update(status="sl_hit", exit_time=b.time.isoformat(), exit_price=p.px(o),
                           reason="gap through the stop: exit at the open")
                out["r"] = _r6(r_of(fill, p.px(o)))
                return out
            if (buy and o >= sig.target) or (not buy and o <= sig.target):
                out.update(status="tp_hit", exit_time=b.time.isoformat(), exit_price=p.px(sig.target),
                           reason="gap through the target: exit at the target")
                out["r"] = _r6(r_of(fill, sig.target))
                return out
        sl = lo <= sig.stop if buy else hi >= sig.stop
        tp = hi >= sig.target if buy else lo <= sig.target
        if sl and tp:
            out.update(status="ambiguous", exit_time=b.time.isoformat(),
                       reason="SL and TP both reachable in this M1 bar (intrabar order unknown)")
            return out
        if tp and first_bar and not same_bar_fill_at_open:
            # Limit filled inside this bar: the target may have traded before the fill.
            out.update(status="ambiguous", exit_time=b.time.isoformat(),
                       reason="limit fill and target in the same M1 bar (order unknown)")
            return out
        if sl:
            out.update(status="sl_hit", exit_time=b.time.isoformat(), exit_price=p.px(sig.stop))
            out["r"] = _r6(r_of(fill, sig.stop))
            return out
        if tp:
            out.update(status="tp_hit", exit_time=b.time.isoformat(), exit_price=p.px(sig.target))
            out["r"] = _r6(r_of(fill, sig.target))
            return out
    out.update(status="unresolved", reason="data ended before SL or TP")
    last = bars[-1]
    sp, _ = p.spread(last)
    mark = last.close if buy else last.close + sp
    out["open_r_at_data_end"] = _r6(r_of(fill, mark))
    return out


def _max_drawdown(rs: list[float]) -> float:
    peak = equity = 0.0
    dd = 0.0
    for r in rs:
        equity += r
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return dd


def summarize(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    """Metrics over the resolved trades of one simulation (`key` = net / gross)."""
    sims = [r[key] for r in rows]
    status = {}
    for s in sims:
        status[s["status"]] = status.get(s["status"], 0) + 1
    resolved = sorted(
        ((r["signal"]["id"], s) for r, s in zip(rows, sims) if s["status"] in ("sl_hit", "tp_hit")),
        key=lambda x: (x[1]["exit_time"], x[0]),
    )
    rs = [s["r"] for _, s in resolved]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x <= 0]
    amb = [s for s in sims if s["status"] == "ambiguous"]
    filled = sum(1 for s in sims if s["fill_price"] is not None)
    out = {
        "signals": len(sims),
        "filled": filled,
        "status_counts": dict(sorted(status.items())),
        "resolved": len(rs),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": _r6(len(wins) / len(rs)) if rs else None,
        "avg_r": _r6(sum(rs) / len(rs)) if rs else None,
        "expectancy_r": _r6(sum(rs) / len(rs)) if rs else None,
        "avg_win_r": _r6(sum(wins) / len(wins)) if wins else None,
        "avg_loss_r": _r6(sum(losses) / len(losses)) if losses else None,
        "profit_factor": _r6(sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else None,
        "total_r": _r6(sum(rs)),
        "max_drawdown_r": _r6(_max_drawdown(rs)),
        "ambiguous": len(amb),
        "unresolved": status.get("unresolved", 0),
        # Sensitivity: every ambiguous trade resolved against / in favour.
        "total_r_if_ambiguous_all_sl": _r6(sum(rs) + sum(s["r_if_sl"] for s in amb)),
        "total_r_if_ambiguous_all_tp": _r6(sum(rs) + sum(s["r_if_tp"] for s in amb)),
        "spread_missing_trades": sum(1 for s in sims if s["spread_missing"]),
    }
    if not rs:
        out["note"] = "no resolved trades: win rate / expectancy not computable"
    return out


GROUPS = ("symbol", "strategy", "timeframe", "session", "direction")


def evaluate(signals: list[Signal], bars: list[Bar], point: float, digits: int | None,
             cfg: EvaluatorConfig | None = None, dataset_id: str | None = None) -> dict[str, Any]:
    cfg = cfg or EvaluatorConfig()
    bars = sorted(bars, key=lambda b: b.time)
    times = [b.time for b in bars]
    rows = []
    for sig in sorted(signals, key=lambda s: (s.time, s.id)):
        net = simulate(sig, bars, times, point, digits, cfg, use_spread=True)
        gross = simulate(sig, bars, times, point, digits, cfg, use_spread=False)
        when = parse_time(net["fill_time"]) if net["fill_time"] else sig.time
        rows.append({
            "signal": {"id": sig.id, "symbol": sig.symbol, "time": sig.time.isoformat(), "direction": sig.direction,
                       "entry": sig.entry, "stop": sig.stop, "target": sig.target, "strategy": sig.strategy,
                       "timeframe": sig.timeframe, **sig.extra},
            "session": session_of(when, cfg.sessions_utc),
            "net": net,
            "gross": gross,
        })
    metrics = {"net": summarize(rows, "net"), "gross": summarize(rows, "gross"), "by": {}}
    for g in GROUPS:
        buckets: dict[str, list] = {}
        for r in rows:
            k = r["session"] if g == "session" else r["signal"].get(g)
            buckets.setdefault(str(k), []).append(r)
        metrics["by"][g] = {k: summarize(v, "net") for k, v in sorted(buckets.items())}
    result = {
        "evaluator_version": EVALUATOR_VERSION,
        "dataset_id": dataset_id,
        "config": cfg.to_dict(),
        "assumptions": list(ASSUMPTIONS),
        "trades": rows,
        "metrics": metrics,
    }
    result["result_id"] = result_hash(result)
    return result


def result_hash(result: dict[str, Any]) -> str:
    """SHA-256 of the canonical result without its own id."""
    body = {k: v for k, v in result.items() if k != "result_id"}
    return "sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
