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


RR_EPSILON = 1e-9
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
) -> TradePlan:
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
    stop_price = _round_price(stop_plan.stop_price, digits)
    stop_distance = _round_price(stop_plan.stop_distance, digits)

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
        market_bias=market_bias,
        htf_bias=htf_bias,
        intraday_bias=intraday_bias,
        entry_bias=entry_bias,
        conflicts=conflicts,
        technical_context=technical_context,
        levels_context=levels_context,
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
    # Stop exists but risk calculation unavailable
    # --------------------------------------------------------

    if risk_plan is None:
        warnings.append("Stop exists but risk calculation is unavailable")

        if risk_error:
            warnings.append(f"Risk calculation error: {risk_error}")
        if target_price is None:
            warnings.append("No valid target beyond entry")

        return TradePlan(
            **common,
            status="confirmed_needs_risk",
            reasons=reasons + stop_plan.reasons,
            warnings=warnings,
        )

    # --------------------------------------------------------
    # Complete trade plan
    # --------------------------------------------------------

    if target_price is None or rr_ratio is None:
        warnings.append("No valid target beyond entry; trade plan is not actionable")
        return TradePlan(
            **common,
            status="confirmed_needs_target",
            reasons=reasons + stop_plan.reasons,
            warnings=warnings,
        )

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
