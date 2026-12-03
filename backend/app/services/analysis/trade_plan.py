import math
from dataclasses import dataclass, field

from app.services.analysis.bias import MarketBias
from app.services.analysis.confirmation import ConfirmationResult
from app.services.analysis.context import MultiTimeframeContext
from app.services.analysis.levels import KeyLevels
from app.services.analysis.risk import RiskPlan
from app.services.analysis.scenario import Scenario
from app.services.analysis.stop import StopPlan


def calculate_rr(
    direction: str,
    entry_price: float,
    stop_price: float,
    target_price: float,
) -> float:
    """
    Calculate Risk-to-Reward ratio for LONG and SHORT setups.

    LONG:  (target_price - entry_price) / (entry_price - stop_price)
    SHORT: (entry_price - target_price) / (stop_price - entry_price)
    """
    if direction in ("bullish", "long"):
        risk = entry_price - stop_price
        reward = target_price - entry_price
    elif direction in ("bearish", "short"):
        risk = stop_price - entry_price
        reward = entry_price - target_price
    else:
        raise ValueError(f"Invalid direction for R:R calculation: {direction!r}")

    if risk <= 0:
        raise ValueError("Invalid stop price: risk distance must be greater than zero")

    if reward <= 0:
        raise ValueError("Invalid target price: reward distance must be greater than zero")

    return reward / risk


@dataclass
class TradePlan:
    symbol: str
    scenario_name: str
    direction: str
    status: str

    entry_price: float | None = None
    stop_price: float | None = None
    stop_distance: float | None = None
    target_price: float | None = None
    rr_ratio: float | None = None

    risk_percent: float | None = None
    risk_amount: float | None = None
    volume: float | None = None
    estimated_loss: float | None = None

    confirmation_type: str | None = None
    stop_method: str | None = None

    market_bias: str | None = None
    htf_bias: str | None = None
    intraday_bias: str | None = None
    entry_bias: str | None = None

    conflicts: list[str] = field(default_factory=list)

    technical_context: dict = field(default_factory=dict)
    levels_context: dict = field(default_factory=dict)

    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # BUY / SELL only when confirmation, a valid stop, a valid target, correct
    # geometry and effective RR >= minimum_rr all hold; otherwise WAIT.
    # Position sizing does not change the action. See build_trade_plan.
    action: str = "WAIT"
    # Reward/risk after available transaction costs (broker spread), the value
    # the minimum-RR gate uses; None when no spread data is available (the gate
    # then uses rr_ratio). Both are rounded DOWN to 2 decimals for display.
    rr_net: float | None = None
    spread_cost: float | None = None
    minimum_rr: float | None = None
    # Scenario references the plan is built from (engine values, not estimates).
    trigger_price: float | None = None
    invalidation_price: float | None = None
    # Broker precision (MT5 symbol digits) applied to every price above.
    price_digits: int | None = None
    # Strategy that the plan's scenario carries and its lifecycle state
    # (services/strategy); see apply_strategy_gate.
    strategy_id: str | None = None
    lifecycle_state: str | None = None
    # Stop integrity (Stage 2): the structural invalidation the stop is built
    # from, the protective buffer added to it, and the integrity verdict.
    stop_structural: float | None = None
    stop_buffer: float | None = None
    stop_integrity: dict | None = None
    # Liquidity-aware target (Stage 3): source object of target_price, ranked
    # alternatives and the reason the primary was chosen.
    target_source: dict | None = None
    target_alternatives: list = field(default_factory=list)
    target_reason: str | None = None


RR_EPSILON = 1e-9
STOP_INTEGRITY_FAILED = "stop_integrity_failed"
# Plan statuses whose levels are complete enough to be executed (position
# sizing may still be missing); every other status keeps action WAIT.
EXECUTABLE_STATUSES = {"ready_for_manual_review", "confirmed_needs_risk"}


def minimum_rr(explicit: float | None = None) -> float:
    """The configured minimum reward/risk (core/config.py `minimum_rr`)."""
    if explicit is not None:
        return float(explicit)
    from app.core.config import settings  # lazy: only the gate needs settings

    return float(settings.minimum_rr)


def _floor_2dp(value: float) -> float:
    """Display rounding that never overstates RR (1.996 -> 1.99, not 2.00)."""
    return math.floor((value + RR_EPSILON) * 100) / 100


def effective_rr(
    direction: str,
    entry: float | None,
    stop: float | None,
    target: float | None,
    cost: float | None = None,
) -> float | None:
    """Reward/risk from actual prices, net of a round-trip cost when known.

    The spread is paid once per position: a BUY fills at ask (bid + spread), a
    SELL exits at ask. Either way risk grows and reward shrinks by `cost`.
    None when a price is missing / non-finite or the geometry is wrong.
    """
    values = (entry, stop, target)
    if any(v is None or not math.isfinite(v) for v in values):
        return None
    if direction == "bullish" and stop < entry < target:
        risk, reward = entry - stop, target - entry
    elif direction == "bearish" and target < entry < stop:
        risk, reward = stop - entry, entry - target
    else:
        return None
    c = cost if cost is not None and math.isfinite(cost) and cost > 0 else 0.0
    net_risk, net_reward = risk + c, reward - c
    if net_risk <= 0:
        return None
    rr = max(net_reward, 0.0) / net_risk
    return rr if math.isfinite(rr) else None


def _round_price(value: float | None, digits: int | None) -> float | None:
    if value is None or digits is None:
        return value
    return round(value, digits)


def _round_stop(value: float, digits: int | None, direction: str) -> float:
    """Broker precision for a stop, rounded AWAY from entry (a BUY stop down,
    a SELL stop up) so rounding never tightens the risk."""
    if digits is None:
        return value
    scale = 10 ** digits
    x = value * scale
    x = math.floor(x + 1e-7) if direction == "bullish" else math.ceil(x - 1e-7)
    return round(x / scale, digits)


def _setting(name: str, default: float | bool):
    try:
        from app.core.config import settings

        return getattr(settings, name, default)
    except Exception:  # noqa: BLE001 - settings unavailable: documented default
        return default


def stop_integrity(
    direction: str,
    entry: float,
    stop: float,
    cost: float | None,
    atr: float | None,
    min_spread_multiple: float | None = None,
    min_atr_fraction: float | None = None,
) -> dict:
    """Is the final stop executable? Every failing rule is listed; a rule
    whose input is unavailable is reported as skipped, never invented."""
    k_spread = _setting("min_stop_spread_multiple", 2.0) if min_spread_multiple is None else min_spread_multiple
    k_atr = _setting("min_stop_atr_fraction", 0.10) if min_atr_fraction is None else min_atr_fraction
    reasons: list[str] = []
    skipped: list[str] = []
    finite = all(v is not None and math.isfinite(v) for v in (entry, stop))
    dist = abs(entry - stop) if finite else None
    if not finite:
        reasons.append("stop or entry is missing / not finite")
    elif (direction == "bullish" and not stop < entry) or (direction == "bearish" and not stop > entry):
        reasons.append("stop is on the wrong side of entry")
    elif dist <= 0:
        reasons.append("stop distance is zero")
    if dist and k_spread:
        if cost is None:
            skipped.append("spread unavailable: stop-vs-execution-cost rule skipped")
        elif dist < k_spread * cost - 1e-12:
            reasons.append(f"stop distance {dist:.10g} < {k_spread:g} x spread {cost:.10g}")
    if dist and k_atr:
        if not atr:
            skipped.append("ATR unavailable: minimum structural distance rule skipped")
        elif dist < k_atr * atr - 1e-12:
            reasons.append(f"stop distance {dist:.10g} < {k_atr:g} x ATR {atr:.10g}")
    return {"ok": not reasons, "distance": dist, "reasons": reasons, "skipped": skipped,
            "rules": {"min_stop_spread_multiple": k_spread, "min_stop_atr_fraction": k_atr}}


def _select_target(
    direction: str,
    entry_price: float,
    levels: KeyLevels | None,
) -> float | None:
    """Nearest key level beyond entry in the trade direction (engine levels only)."""
    if levels is None:
        return None
    # Targets must lie beyond entry in the trade direction. The old code
    # always picked index 0 (the nearest level to current price), which can
    # be the very trigger level or even the wrong side of an already-moved
    # entry, yielding misleading/undefined reward geometry.
    if direction == "bullish":
        valid = [zone.price for zone in levels.resistances if zone.price > entry_price]
        return min(valid) if valid else None
    if direction == "bearish":
        valid = [zone.price for zone in levels.supports if zone.price < entry_price]
        return max(valid) if valid else None
    return None


def _build_technical_context(
    context: MultiTimeframeContext,
) -> dict:
    result = {}

    for timeframe, data in context.timeframes.items():
        result[timeframe] = {
            "price": data.price,
            "trend": data.trend,
            "structure": data.structure,
            "ema_alignment": data.ema_alignment,
            "ema20": data.ema20,
            "ema50": data.ema50,
            "ema200": data.ema200,
            "rsi14": data.rsi14,
            "macd": data.macd,
            "macd_signal": data.macd_signal,
            "macd_hist": data.macd_hist,
            "atr14": data.atr14,
            "reasons": list(data.reasons),
            "swings": [
                {
                    "time_utc": swing.time_utc,
                    "type": swing.type,
                    "label": swing.label,
                    "price": swing.price,
                }
                for swing in data.swings
            ],
        }

    return result


def _build_levels_context(
    levels: KeyLevels,
) -> dict:
    return {
        "current_price": levels.current_price,
        "supports": [
            {
                "price": zone.price,
                "low": zone.low,
                "high": zone.high,
                "level_type": zone.level_type,
                "timeframes": list(zone.timeframes),
                "touches": zone.touches,
            }
            for zone in levels.supports
        ],
        "resistances": [
            {
                "price": zone.price,
                "low": zone.low,
                "high": zone.high,
                "level_type": zone.level_type,
                "timeframes": list(zone.timeframes),
                "touches": zone.touches,
            }
            for zone in levels.resistances
        ],
    }


def build_trade_plan(
    symbol: str,
    scenario: Scenario,
    confirmation: ConfirmationResult,
    stop_plan: StopPlan | None = None,
    risk_plan: RiskPlan | None = None,
    bias: MarketBias | None = None,
    context: MultiTimeframeContext | None = None,
    levels: KeyLevels | None = None,
    risk_error: str | None = None,
    stop_error: str | None = None,
    price_digits: int | None = None,
    spread: float | None = None,
    min_rr: float | None = None,
    target_candidates: list | None = None,
) -> TradePlan:
    """`target_candidates` (analysis/targets.collect_target_candidates):
    liquidity-aware target selection; None keeps the nearest key-level target."""
    threshold = minimum_rr(min_rr)
    cost = spread if spread is not None and math.isfinite(spread) and spread > 0 else None
    plan = _build_trade_plan(
        symbol=symbol,
        scenario=scenario,
        confirmation=confirmation,
        stop_plan=stop_plan,
        risk_plan=risk_plan,
        bias=bias,
        context=context,
        levels=levels,
        risk_error=risk_error,
        stop_error=stop_error,
        digits=price_digits,
        cost=cost,
        threshold=threshold,
        target_candidates=target_candidates,
    )
    plan.trigger_price = _round_price(scenario.trigger_reference, price_digits)
    plan.invalidation_price = _round_price(scenario.invalidation_reference, price_digits)
    plan.price_digits = price_digits
    plan.spread_cost = cost
    plan.minimum_rr = threshold

    # The ONLY place the executable action is decided (single source of truth;
    # API, chart, entry gate and AI read this field, none recompute it).
    rr = effective_rr(plan.direction, plan.entry_price, plan.stop_price, plan.target_price, cost)
    executable = (
        plan.status in EXECUTABLE_STATUSES
        and rr is not None
        and rr >= threshold - RR_EPSILON
    )
    if executable and plan.direction == "bullish":
        plan.action = "BUY"
    elif executable and plan.direction == "bearish":
        plan.action = "SELL"
    else:
        plan.action = "WAIT"
    return plan


STRATEGY_BLOCKED_STATUS = "strategy_not_confirmed"


def apply_strategy_gate(
    plan: TradePlan,
    entry_valid: bool,
    strategy_id: str | None,
    lifecycle_state: str | None,
    reason: str,
) -> TradePlan:
    """Final, DOWNGRADE-ONLY step after build_trade_plan.

    A BUY/SELL plan is executable only when the active strategy's lifecycle is
    ENTRY_VALID (evidence valid and fresh, confirming close, no invalidation;
    services/strategy/lifecycle.py). Otherwise the action becomes WAIT with
    status STRATEGY_BLOCKED_STATUS. Levels are never changed, and a WAIT plan
    can never become BUY/SELL here.
    """
    plan.strategy_id = strategy_id
    plan.lifecycle_state = lifecycle_state
    if plan.action in ("BUY", "SELL") and not entry_valid:
        plan.action = "WAIT"
        plan.status = STRATEGY_BLOCKED_STATUS
        plan.warnings.append(f"Strategy lifecycle is not ENTRY_VALID ({lifecycle_state or 'no active strategy'}): {reason}")
    return plan


def _build_trade_plan(
    symbol: str,
    scenario: Scenario,
    confirmation: ConfirmationResult,
    stop_plan: StopPlan | None,
    risk_plan: RiskPlan | None,
    bias: MarketBias | None,
    context: MultiTimeframeContext | None,
    levels: KeyLevels | None,
    risk_error: str | None,
    stop_error: str | None,
    digits: int | None,
    cost: float | None,
    threshold: float,
    target_candidates: list | None = None,
) -> TradePlan:

    reasons = list(confirmation.reasons)
    warnings: list[str] = []

    market_bias = None
    htf_bias = None
    intraday_bias = None
    entry_bias = None
    conflicts: list[str] = []

    if bias is not None:
        market_bias = bias.overall
        htf_bias = bias.htf.direction
        intraday_bias = bias.intraday.direction
        entry_bias = bias.entry.direction
        conflicts = list(bias.conflicts)

        if conflicts:
            warnings.extend(conflicts)

    technical_context = (
        _build_technical_context(context)
        if context is not None
        else {}
    )

    levels_context = (
        _build_levels_context(levels)
        if levels is not None
        else {}
    )

    # --------------------------------------------------------
    # Scenario not confirmed
    # --------------------------------------------------------

    if not confirmation.confirmed:
        warnings.append("Scenario is not confirmed")

        return TradePlan(
            symbol=symbol,
            scenario_name=scenario.name,
            direction=scenario.direction,
            status="waiting",
            confirmation_type=confirmation.confirmation_type,
            market_bias=market_bias,
            htf_bias=htf_bias,
            intraday_bias=intraday_bias,
            entry_bias=entry_bias,
            conflicts=conflicts,
            technical_context=technical_context,
            levels_context=levels_context,
            reasons=reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # Confirmation exists but stop is unavailable
    # --------------------------------------------------------

    if stop_plan is None:
        warnings.append("Confirmed scenario has no stop plan")
        if stop_error:
            warnings.append(stop_error)

        return TradePlan(
            symbol=symbol,
            scenario_name=scenario.name,
            direction=scenario.direction,
            status="confirmed_needs_stop",
            entry_price=_round_price(confirmation.entry_price, digits),
            confirmation_type=confirmation.confirmation_type,
            market_bias=market_bias,
            htf_bias=htf_bias,
            intraday_bias=intraday_bias,
            entry_bias=entry_bias,
            conflicts=conflicts,
            technical_context=technical_context,
            levels_context=levels_context,
            reasons=reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # Stop exists: prices at broker precision, target / RR from engine levels
    # --------------------------------------------------------

    entry_price = _round_price(stop_plan.entry_price, digits)
    # Structural invalidation -> optional protective buffer -> broker
    # precision rounded away from entry. The spread is not added here: the RR
    # gate charges it (effective_rr), so it is never counted twice.
    atr = scenario.atr_reference if scenario.atr_reference and scenario.atr_reference > 0 else None
    buffer = (_setting("stop_buffer_spread_multiple", 0.0) * (cost or 0.0)
              + _setting("stop_buffer_atr_fraction", 0.0) * (atr or 0.0))
    structural = stop_plan.stop_price
    raw_stop = structural - buffer if scenario.direction == "bullish" else structural + buffer
    stop_price = _round_stop(raw_stop, digits, scenario.direction)
    stop_distance = _round_price(abs(entry_price - stop_price), digits)
    integrity = stop_integrity(scenario.direction, entry_price, stop_price, cost, atr)

    target_source = None
    target_alternatives: list = []
    target_reason = None
    if target_candidates is not None and _setting("liquidity_targets_enabled", True):
        from app.services.analysis.targets import select_target

        sel = select_target(scenario.direction, entry_price, stop_price, cost, threshold, target_candidates)
        target_reason = sel["reason"]
        target_alternatives = [{k: a.get(k) for k in ("id", "kind", "timeframe", "price", "rr", "meets_min_rr",
                                                       "blocked_by")} for a in sel["alternatives"]]
        if sel["primary"] is not None:
            target_source = {k: sel["primary"].get(k) for k in ("id", "kind", "timeframe", "label", "price", "rr",
                                                                "meets_min_rr", "blocked_by", "source")}
        target_price = _round_price(sel["primary"]["price"], digits) if sel["primary"] else None
    else:
        target_price = _round_price(
            _select_target(scenario.direction, stop_plan.entry_price, levels),
            digits,
        )
    rr_ratio: float | None = None
    rr_net: float | None = None
    rr_gate: float | None = None
    if target_price is not None:
        try:
            gross = calculate_rr(
                direction=scenario.direction,
                entry_price=entry_price,
                stop_price=stop_price,
                target_price=target_price,
            )
        except ValueError:
            target_price = None
        else:
            if math.isfinite(gross):
                rr_ratio = _floor_2dp(gross)
                rr_gate = gross
                if cost is not None:
                    net = effective_rr(scenario.direction, entry_price, stop_price, target_price, cost)
                    if net is not None:
                        rr_net = _floor_2dp(net)
                        rr_gate = net
            else:
                target_price = None

    common = dict(
        symbol=symbol,
        scenario_name=scenario.name,
        direction=scenario.direction,
        entry_price=entry_price,
        stop_price=stop_price,
        stop_distance=stop_distance,
        target_price=target_price,
        rr_ratio=rr_ratio,
        rr_net=rr_net,
        confirmation_type=confirmation.confirmation_type,
        stop_method=stop_plan.method,
        stop_structural=_round_price(structural, digits),
        stop_buffer=buffer or None,
        stop_integrity=integrity,
        target_source=target_source,
        target_alternatives=target_alternatives,
        target_reason=target_reason,
        market_bias=market_bias,
        htf_bias=htf_bias,
        intraday_bias=intraday_bias,
        entry_bias=entry_bias,
        conflicts=conflicts,
        technical_context=technical_context,
        levels_context=levels_context,
    )

    # --------------------------------------------------------
    # Stop integrity (Stage 2): a stop that is on the wrong side, rounds to
    # nothing, or is tighter than the execution cost / structural noise
    # allowance never becomes executable, whatever the nominal RR.
    # --------------------------------------------------------

    if not integrity["ok"]:
        warnings.append("Stop integrity failed: " + "; ".join(integrity["reasons"]))
        return TradePlan(
            **common,
            status=STOP_INTEGRITY_FAILED,
            reasons=reasons + stop_plan.reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # Complete levels but reward/risk below the configured minimum: the plan
    # is shown for information and stays WAIT. Levels are never moved to
    # reach the minimum.
    # --------------------------------------------------------

    if target_price is not None and rr_gate is not None and rr_gate < threshold - RR_EPSILON:
        warnings.append(
            f"RR {_floor_2dp(rr_gate):.2f}"
            + (" after spread" if rr_net is not None else "")
            + f" is below the minimum {threshold:.2f}; no executable setup"
        )
        return TradePlan(
            **common,
            status="rr_below_minimum",
            reasons=reasons + stop_plan.reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # No valid target: the missing component is the target, whether or not
    # risk settings exist (sizing is reported as a warning only).
    # --------------------------------------------------------

    if target_price is None or rr_ratio is None:
        warnings.append("No valid target beyond entry; trade plan is not actionable")
        if risk_plan is None:
            warnings.append("Risk calculation is also unavailable" + (f": {risk_error}" if risk_error else ""))
        return TradePlan(
            **common,
            status="confirmed_needs_target",
            reasons=reasons + stop_plan.reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # Complete levels but risk calculation unavailable
    # --------------------------------------------------------

    if risk_plan is None:
        warnings.append("Stop exists but risk calculation is unavailable")

        if risk_error:
            warnings.append(f"Risk calculation error: {risk_error}")

        return TradePlan(
            **common,
            status="confirmed_needs_risk",
            reasons=reasons + stop_plan.reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # Complete trade plan
    # --------------------------------------------------------

    return TradePlan(
        **common,
        status="ready_for_manual_review",
        risk_percent=risk_plan.risk_percent,
        risk_amount=risk_plan.risk_amount,
        volume=risk_plan.volume,
        estimated_loss=risk_plan.estimated_loss,
        reasons=reasons,
        warnings=warnings,
    )
