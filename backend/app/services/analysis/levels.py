from dataclasses import dataclass, field

from app.services.analysis.context import MultiTimeframeContext


@dataclass
class PriceLevel:
    price: float
    timeframe: str
    level_type: str
    source: str
    time_utc: object = None  # time of the swing that formed the level


@dataclass
class LevelZone:
    price: float
    low: float
    high: float
    level_type: str
    timeframes: list[str] = field(default_factory=list)
    touches: int = 0
    is_fresh: bool = False
    # Newest source time: latest swing of an S/R cluster, or the base candle of
    # a supply/demand zone; with its timeframe (evidence freshness). Optional.
    time_utc: object = None
    time_timeframe: str | None = None
    # Supply/demand only (see zone_invalidation): a later CLOSED candle of the
    # zone's timeframe closed beyond the far edge; the time of that close.
    invalidated: bool = False
    invalidated_time: object = None


@dataclass
class KeyLevels:
    symbol: str
    current_price: float
    supports: list[LevelZone] = field(default_factory=list)
    resistances: list[LevelZone] = field(default_factory=list)
    demand_zones: list[LevelZone] = field(default_factory=list)
    supply_zones: list[LevelZone] = field(default_factory=list)


# Price-scale-aware tolerance for clustering / matching price levels:
# 2 basis points of price. This reproduces the previous FX constant (0.0002
# at EURUSD ~1.0-1.1) and scales with the instrument, instead of the old step
# at price 10 (0.20 was ~0.6 bp for gold at ~3500 but ~13 bp for USDJPY at
# ~150). Not tied to any symbol.
LEVEL_TOLERANCE_BPS = 2.0


def price_tolerance(price: float) -> float:
    return abs(price) * LEVEL_TOLERANCE_BPS / 10_000


def zones_overlap(
    a_low: float,
    a_high: float,
    b_low: float,
    b_high: float,
    tolerance: float = 0.0,
) -> bool:
    """True when two price ranges overlap (or are within `tolerance`)."""
    return a_low <= b_high + tolerance and b_low <= a_high + tolerance


def _collect_levels(context: MultiTimeframeContext) -> list[PriceLevel]:
    levels = []

    for timeframe, data in context.timeframes.items():
        for swing in data.swings:
            levels.append(
                PriceLevel(
                    price=swing.price,
                    timeframe=timeframe,
                    level_type=(
                        "support"
                        if swing.type == "swing_low"
                        else "resistance"
                    ),
                    source=swing.type,
                    time_utc=swing.time_utc,
                )
            )

    return levels


def _cluster_levels(
    levels: list[PriceLevel],
    tolerance: float,
) -> list[LevelZone]:
    if not levels:
        return []

    sorted_levels = sorted(levels, key=lambda level: level.price)

    clusters: list[list[PriceLevel]] = []
    current_cluster = [sorted_levels[0]]

    for level in sorted_levels[1:]:
        cluster_prices = [item.price for item in current_cluster]

        if abs(level.price - max(cluster_prices)) <= tolerance:
            current_cluster.append(level)
        else:
            clusters.append(current_cluster)
            current_cluster = [level]

    clusters.append(current_cluster)

    zones = []

    for cluster in clusters:
        prices = [level.price for level in cluster]

        # Average price becomes the representative level.
        representative_price = sum(prices) / len(prices)

        timeframes = sorted(
            set(level.timeframe for level in cluster)
        )
        timed = [level for level in cluster if level.time_utc is not None]
        newest = max(timed, key=lambda level: level.time_utc) if timed else None

        zones.append(
            LevelZone(
                price=representative_price,
                low=min(prices),
                high=max(prices),
                level_type=cluster[0].level_type,
                timeframes=timeframes,
                touches=len(cluster),
                time_utc=newest.time_utc if newest else None,
                time_timeframe=newest.timeframe if newest else None,
            )
        )

    return zones


def zone_invalidation(closed_after: list, direction: str, low: float, high: float):
    """The single supply/demand invalidation rule (same as SMC FVG / order
    blocks): the first CLOSED candle after the zone formed whose close is
    beyond the far edge - demand (bullish) below `low`, supply (bearish) above
    `high`. A touch, a partial entry or a wick beyond does not invalidate.
    `closed_after` must hold closed candles only (a forming bar's close is not
    final). Returns that candle, or None."""
    for c in closed_after:
        if (c.close < low) if direction == "bullish" else (c.close > high):
            return c
    return None


def zone_state(zone) -> str:
    """Supply/demand lifecycle: fresh (untouched) -> mitigated (traded into,
    still holding) -> invalidated (closed through). Never reverts."""
    get = zone.get if isinstance(zone, dict) else (lambda k: getattr(zone, k, None))
    return "invalidated" if get("invalidated") else "fresh" if get("is_fresh") else "mitigated"


def _build_supply_demand_zones(context: MultiTimeframeContext) -> tuple[list[LevelZone], list[LevelZone]]:
    supply_zones = []
    demand_zones = []

    for timeframe, data in context.timeframes.items():
        candles = getattr(data, "evidence_candles", [])
        if candles is None or len(candles) < 14:
            continue
            
        bodies = [abs(c.close - c.open) for c in candles[-14:]]
        avg_body = sum(bodies) / len(bodies) if bodies else 0.0001
        
        for i in range(1, len(candles) - 1):
            base_candle = candles[i]
            next_candle = candles[i+1]
            
            base_body = abs(base_candle.close - base_candle.open)
            next_body = abs(next_candle.close - next_candle.open)
            
            if base_body < avg_body * 0.8 and next_body > avg_body * 1.5:
                is_bullish_impulse = next_candle.close > next_candle.open
                is_bearish_impulse = next_candle.close < next_candle.open
                
                if is_bullish_impulse:
                    zone_low = base_candle.low
                    zone_high = max(base_candle.high, next_candle.low)
                    
                    is_fresh = True
                    for j in range(i+2, len(candles)):
                        if candles[j].low <= zone_high:
                            is_fresh = False
                            break
                    invalid = zone_invalidation(candles[i+2:], "bullish", zone_low, zone_high)

                    demand_zones.append(LevelZone(
                        price=(zone_low + zone_high)/2,
                        low=zone_low,
                        high=zone_high,
                        level_type="demand",
                        timeframes=[timeframe],
                        touches=0 if is_fresh else 1,
                        is_fresh=is_fresh,
                        time_utc=getattr(base_candle, "time_utc", None),
                        time_timeframe=timeframe,
                        invalidated=invalid is not None,
                        invalidated_time=getattr(invalid, "time_utc", None),
                    ))
                elif is_bearish_impulse:
                    zone_low = min(base_candle.low, next_candle.high)
                    zone_high = base_candle.high
                    
                    is_fresh = True
                    for j in range(i+2, len(candles)):
                        if candles[j].high >= zone_low:
                            is_fresh = False
                            break
                    invalid = zone_invalidation(candles[i+2:], "bearish", zone_low, zone_high)

                    supply_zones.append(LevelZone(
                        price=(zone_low + zone_high)/2,
                        low=zone_low,
                        high=zone_high,
                        level_type="supply",
                        timeframes=[timeframe],
                        touches=0 if is_fresh else 1,
                        is_fresh=is_fresh,
                        time_utc=getattr(base_candle, "time_utc", None),
                        time_timeframe=timeframe,
                        invalidated=invalid is not None,
                        invalidated_time=getattr(invalid, "time_utc", None),
                    ))
                    
    return supply_zones, demand_zones


def build_key_levels(
    context: MultiTimeframeContext,
) -> KeyLevels:
    current_price = context.timeframes["M1"].price

    levels = _collect_levels(context)
    supply_zones_list, demand_zones_list = _build_supply_demand_zones(context)

    supports = []
    resistances = []

    for level in levels:
        if (
            level.level_type == "support"
            and level.price < current_price
        ):
            supports.append(level)

        elif (
            level.level_type == "resistance"
            and level.price > current_price
        ):
            resistances.append(level)

    tolerance = price_tolerance(current_price)

    support_zones = _cluster_levels(
        supports,
        tolerance,
    )

    resistance_zones = _cluster_levels(
        resistances,
        tolerance,
    )

    support_zones.sort(
        key=lambda zone: current_price - zone.price
    )

    resistance_zones.sort(
        key=lambda zone: zone.price - current_price
    )
    
    demand_zones_list.sort(
        key=lambda zone: current_price - zone.price if zone.price < current_price else zone.price - current_price
    )
    
    supply_zones_list.sort(
        key=lambda zone: zone.price - current_price if zone.price > current_price else current_price - zone.price
    )

    return KeyLevels(
        symbol=context.symbol,
        current_price=current_price,
        supports=support_zones,
        resistances=resistance_zones,
        demand_zones=demand_zones_list,
        supply_zones=supply_zones_list,
    )


def print_key_levels(levels: KeyLevels) -> None:
    print("\n=== KEY LEVEL ZONES ===")
    print(f"SYMBOL : {levels.symbol}")
    print(f"PRICE  : {levels.current_price}")

    print("\nSUPPORT ZONES:")

    if levels.supports:
        for zone in levels.supports[:10]:
            distance = levels.current_price - zone.price

            print(
                f"  {zone.price:.5f}"
                f" | zone={zone.low:.5f}-{zone.high:.5f}"
                f" | TF={','.join(zone.timeframes)}"
                f" | touches={zone.touches}"
                f" | distance={distance:.5f}"
            )
    else:
        print("  none")

    print("\nRESISTANCE ZONES:")

    if levels.resistances:
        for zone in levels.resistances[:10]:
            distance = zone.price - levels.current_price

            print(
                f"  {zone.price:.5f}"
                f" | zone={zone.low:.5f}-{zone.high:.5f}"
                f" | TF={','.join(zone.timeframes)}"
                f" | touches={zone.touches}"
                f" | distance={distance:.5f}"
            )
    else:
        print("  none")
