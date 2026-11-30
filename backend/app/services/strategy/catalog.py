"""Strategy catalog (Stage 3): the 10 strategies and what each one needs.

A strategy is SUPPORTED only when every input it needs comes from a validated
detector of this engine (technical/smc.py, analysis/levels.py, regime.py).
Two catalog entries have no such detector and stay UNSUPPORTED: they are never
evaluated, ranked or shown as a candidate.

ICT and SMC are analysis frameworks (the detectors), not strategies.

Field meaning (all rules are implemented in candidates.py / lifecycle.py):
  activation ....... market condition that makes the strategy a candidate
  required_evidence  evidence types that must be present and valid
  required_regimes . regime(s) of the zone timeframe the strategy needs
                     (empty = any regime; preferred/avoid only change rank)
  invalidation ..... structural price beyond which the setup is void
  confirmation ..... the CLOSED-candle rule that confirms the reaction
  entry_criteria ... what must hold for ENTRY_VALID
  expiry ........... when an un-triggered setup is dropped
  expiry_bars ...... bars of the zone timeframe after selection
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

REJECTION_CONFIRMATION = (
    "a CLOSED candle of the confirmation timeframe trades into the zone and closes back "
    "outside it in the trade direction (bullish: close above the zone top; bearish: close "
    "below the zone bottom)"
)
ENTRY_CRITERIA = (
    "confirmation candle closed; required evidence valid and fresh; Trade Plan built from this "
    "strategy has a structural stop, a structure target and net RR (after spread) >= minimum_rr; "
    "no close beyond the invalidation"
)


@dataclass(frozen=True)
class StrategySpec:
    id: str
    name: str
    supported: bool
    activation: str
    required_evidence: tuple[str, ...]
    invalidation: str
    confirmation: str
    entry_criteria: str
    expiry: str
    expiry_bars: int = 0
    required_regimes: tuple[str, ...] = ()
    preferred_regimes: tuple[str, ...] = ()
    avoid_regimes: tuple[str, ...] = ()
    unsupported_reason: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


STRATEGIES: tuple[StrategySpec, ...] = (
    StrategySpec(
        id="trendline_pullback",
        name="Trendline Pullback",
        supported=False,
        activation="price pulls back to a validated trendline in a trending market",
        required_evidence=("TRENDLINE",),
        invalidation="close beyond the trendline and the last swing",
        confirmation=REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="n/a",
        unsupported_reason=(
            "no validated trendline detector: the chart trendline is a drawing through the last "
            "two swings, without touch count, slope or break validation"
        ),
    ),
    StrategySpec(
        id="breakout_continuation",
        name="Breakout Continuation",
        supported=True,
        activation="a fresh BOS in the trend direction carried by a displacement candle",
        required_evidence=("BOS", "DISPLACEMENT"),
        preferred_regimes=("TRENDING", "VOLATILE"),
        avoid_regimes=("RANGING",),
        invalidation="close beyond the last opposite swing before the break (the leg's structure)",
        confirmation="retest of the broken level: " + REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="the retest does not confirm within expiry_bars, or the break evidence goes stale",
        expiry_bars=12,
    ),
    StrategySpec(
        id="flag_channel_continuation",
        name="Flag & Channel Continuation",
        supported=False,
        activation="consolidation flag / channel after an impulse",
        required_evidence=("FLAG", "CHANNEL"),
        invalidation="close beyond the opposite channel boundary",
        confirmation="close beyond the flag / channel boundary",
        entry_criteria=ENTRY_CRITERIA,
        expiry="n/a",
        unsupported_reason="no validated flag or channel detector (evidence types FLAG / CHANNEL are unsupported)",
    ),
    StrategySpec(
        id="sr_reversal",
        name="Support & Resistance Reversal",
        supported=True,
        activation="price at a support (bullish) / resistance (bearish) cluster tested at least twice",
        required_evidence=("SUPPORT|RESISTANCE",),
        preferred_regimes=("RANGING", "TRANSITIONAL"),
        avoid_regimes=("VOLATILE",),
        invalidation="close beyond the cluster's outer edge (lowest swing low / highest swing high)",
        confirmation=REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="no confirmation within expiry_bars or the level is broken",
        expiry_bars=30,
    ),
    StrategySpec(
        id="supply_demand_reaction",
        name="Supply & Demand Reaction",
        supported=True,
        activation="price returns to an unbroken demand (bullish) / supply (bearish) zone",
        required_evidence=("DEMAND_ZONE|SUPPLY_ZONE",),
        preferred_regimes=("TRENDING", "TRANSITIONAL", "RANGING"),
        invalidation="close beyond the zone's far edge",
        confirmation=REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="no confirmation within expiry_bars or the zone is broken",
        expiry_bars=30,
    ),
    StrategySpec(
        id="liquidity_sweep_reversal",
        name="Liquidity Sweep Reversal",
        supported=True,
        activation="a sell-side (bullish) / buy-side (bearish) sweep followed by a structure break the other way",
        required_evidence=("LIQUIDITY_SWEEP", "BOS|CHoCH"),
        preferred_regimes=("TRANSITIONAL", "RANGING"),
        invalidation="close beyond the sweep wick extreme",
        confirmation="retrace into the reversal zone: " + REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="no confirmation within expiry_bars or the sweep goes stale",
        expiry_bars=20,
    ),
    StrategySpec(
        id="fvg_ob_retracement",
        name="FVG / Order Block Retracement",
        supported=True,
        activation="retracement into a live FVG / order block in the timeframe's structure direction",
        required_evidence=("FVG|ORDER_BLOCK",),
        preferred_regimes=("TRENDING",),
        avoid_regimes=("RANGING",),
        invalidation="close beyond the zone's far edge",
        confirmation=REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="zone filled / invalidated, or no confirmation within expiry_bars",
        expiry_bars=24,
    ),
    StrategySpec(
        id="range_trading",
        name="Range Trading",
        supported=True,
        activation="RANGING regime; price in the discount (bullish) / premium (bearish) part of the dealing range",
        required_evidence=("DEALING_RANGE",),
        required_regimes=("RANGING",),
        invalidation="close beyond the range low (bullish) / range high (bearish)",
        confirmation=REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="the regime stops being RANGING, price leaves the range, or expiry_bars pass",
        expiry_bars=36,
    ),
    StrategySpec(
        id="volatility_expansion",
        name="Volatility Expansion",
        supported=True,
        activation="VOLATILE regime with a fresh displacement candle that left an FVG",
        required_evidence=("DISPLACEMENT", "FVG"),
        required_regimes=("VOLATILE",),
        invalidation="close beyond the displacement candle's origin extreme",
        confirmation="retrace into the displacement FVG: " + REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="the FVG fills / invalidates or expiry_bars pass",
        expiry_bars=10,
    ),
    StrategySpec(
        id="market_structure_reversal",
        name="Market Structure Reversal",
        supported=True,
        activation="a fresh MSS (CHoCH + prior opposite sweep + displacement)",
        required_evidence=("MSS",),
        preferred_regimes=("TRANSITIONAL", "VOLATILE"),
        invalidation="close beyond the swept liquidity extreme",
        confirmation="retrace into the MSS leg (FVG / order block / broken level): " + REJECTION_CONFIRMATION,
        entry_criteria=ENTRY_CRITERIA,
        expiry="no confirmation within expiry_bars or the MSS goes stale",
        expiry_bars=20,
    ),
)

BY_ID = {spec.id: spec for spec in STRATEGIES}
SUPPORTED_IDS = tuple(spec.id for spec in STRATEGIES if spec.supported)
UNSUPPORTED_IDS = tuple(spec.id for spec in STRATEGIES if not spec.supported)


def catalog_summary() -> list[dict]:
    return [
        {
            "id": s.id,
            "name": s.name,
            "supported": s.supported,
            "unsupported_reason": s.unsupported_reason,
            "required_evidence": list(s.required_evidence),
            "required_regimes": list(s.required_regimes),
            "expiry_bars": s.expiry_bars,
        }
        for s in STRATEGIES
    ]
