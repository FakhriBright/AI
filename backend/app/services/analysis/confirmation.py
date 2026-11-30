from dataclasses import dataclass, field

from app.services.analysis.context import MultiTimeframeContext
from app.services.analysis.scenario import Scenario


@dataclass
class ConfirmationResult:
    scenario_name: str
    confirmed: bool
    confirmation_type: str
    entry_price: float | None = None
    stop_price: float | None = None
    reasons: list[str] = field(default_factory=list)


def confirm_scenario(
    context: MultiTimeframeContext,
    scenario: Scenario,
    latest_open: float,
    latest_high: float,
    latest_low: float,
    latest_close: float,
) -> ConfirmationResult:

    reasons: list[str] = []

    if getattr(scenario, "confirmation_mode", "default") == "rejection":
        return _confirm_rejection(scenario, latest_high, latest_low, latest_close)

    if scenario.direction == "bearish":
        trigger = scenario.trigger_reference

        if trigger is None:
            return ConfirmationResult(
                scenario_name=scenario.name,
                confirmed=False,
                confirmation_type="no_trigger_reference",
                reasons=["No bearish trigger reference available"],
            )

        # Bearish continuation:
        # candle must close below the trigger level.
        if latest_close < trigger:
            reasons.append(
                f"Candle close {latest_close} is below trigger {trigger}"
            )

            return ConfirmationResult(
                scenario_name=scenario.name,
                confirmed=True,
                confirmation_type="break_and_close_below",
                entry_price=latest_close,
                stop_price=scenario.invalidation_reference,
                reasons=reasons,
            )

        reasons.append(
            f"Candle close {latest_close} has not closed below trigger {trigger}"
        )

        return ConfirmationResult(
            scenario_name=scenario.name,
            confirmed=False,
            confirmation_type="waiting_for_break",
            reasons=reasons,
        )

    if scenario.direction == "bullish":
        trigger = scenario.trigger_reference

        if trigger is None:
            return ConfirmationResult(
                scenario_name=scenario.name,
                confirmed=False,
                confirmation_type="no_trigger_reference",
                reasons=["No bullish trigger reference available"],
            )

        # Bullish reversal:
        # price must touch/break support and then close back above it.
        touched_support = latest_low <= trigger
        closed_above_support = latest_close > trigger

        if touched_support and closed_above_support:
            reasons.append(
                f"Candle low {latest_low} touched/broke support {trigger}"
            )
            reasons.append(
                f"Candle close {latest_close} reclaimed support {trigger}"
            )

            # Structural stop for the bounce: the scenario's structural low, or
            # this rejection candle's low when it traded below it (that wick
            # is now the lowest structure). Only with a structural reference
            # below the entry close; otherwise no stop is derived here.
            ref = scenario.invalidation_reference
            stop = (
                min(ref, latest_low)
                if ref is not None and ref < latest_close
                else None
            )
            if stop is not None and stop < ref:
                reasons.append(
                    f"Rejection low {latest_low} is below structural reference {ref}; "
                    "stop uses the rejection low"
                )

            return ConfirmationResult(
                scenario_name=scenario.name,
                confirmed=True,
                confirmation_type="support_rejection",
                entry_price=latest_close,
                stop_price=stop,
                reasons=reasons,
            )

        if not touched_support:
            reasons.append(
                f"Candle low {latest_low} did not reach support {trigger}"
            )

        if not closed_above_support:
            reasons.append(
                f"Candle close {latest_close} did not reclaim support {trigger}"
            )

        return ConfirmationResult(
            scenario_name=scenario.name,
            confirmed=False,
            confirmation_type="waiting_for_rejection",
            reasons=reasons,
        )

    return ConfirmationResult(
        scenario_name=scenario.name,
        confirmed=False,
        confirmation_type="not_applicable",
        reasons=[
            "Range/mixed scenario does not have directional confirmation"
        ],
    )


def _confirm_rejection(
    scenario: Scenario,
    latest_high: float,
    latest_low: float,
    latest_close: float,
) -> ConfirmationResult:
    """Zone rejection on one CLOSED candle (strategy scenarios).

    Bullish: the candle traded down to the trigger (zone top) and closed back
    above it. Bearish (mirror): traded up to the trigger (zone bottom) and
    closed back below it. Stop = the structural invalidation reference, or the
    rejection wick when it went beyond that reference; never estimated.
    """
    trigger = scenario.trigger_reference
    ref = scenario.invalidation_reference
    if scenario.direction not in ("bullish", "bearish") or trigger is None:
        return ConfirmationResult(
            scenario_name=scenario.name,
            confirmed=False,
            confirmation_type="no_trigger_reference",
            reasons=["No zone reference available for a rejection"],
        )

    bullish = scenario.direction == "bullish"
    touched = latest_low <= trigger if bullish else latest_high >= trigger
    closed_back = latest_close > trigger if bullish else latest_close < trigger
    side = "above" if bullish else "below"

    if not (touched and closed_back):
        reasons = []
        if not touched:
            reasons.append(
                f"Candle {'low' if bullish else 'high'} {latest_low if bullish else latest_high} "
                f"did not reach the zone at {trigger}"
            )
        if not closed_back:
            reasons.append(f"Candle close {latest_close} did not close back {side} {trigger}")
        return ConfirmationResult(
            scenario_name=scenario.name,
            confirmed=False,
            confirmation_type="waiting_for_rejection",
            reasons=reasons,
        )

    reasons = [
        f"Candle traded into the zone at {trigger}",
        f"Candle close {latest_close} closed back {side} {trigger}",
    ]
    if bullish:
        stop = min(ref, latest_low) if ref is not None and ref < latest_close else None
    else:
        stop = max(ref, latest_high) if ref is not None and ref > latest_close else None
    if stop is not None and stop != ref:
        reasons.append(
            f"Rejection wick {latest_low if bullish else latest_high} is beyond the structural "
            f"reference {ref}; stop uses the wick"
        )
    return ConfirmationResult(
        scenario_name=scenario.name,
        confirmed=True,
        confirmation_type="zone_rejection",
        entry_price=latest_close,
        stop_price=stop,
        reasons=reasons,
    )
