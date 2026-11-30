import asyncio
from datetime import datetime, timezone
from app.core.config import settings

from app.services.market_data.mt5_bridge import MT5BridgeProvider
from app.services.technical.indicators import ema, rsi, macd, atr
from app.services.technical.structure import find_swings, classify_structure
from app.services.technical.trend import analyze_trend

from app.services.analysis.candles import (
    get_closed_candles,
    learn_session_reopen_minutes,
    select_analysis_candles,
    validate_candle_series,
)
from app.services.technical.candlestick_patterns import detect_patterns
from app.services.analysis.snapshot import (
    AnalysisSnapshot,
    IndicatorSnapshot,
    SwingSnapshot,
    StructureSnapshot,
    TimeframeSnapshot,
    TrendSnapshot,
)


TIMEFRAMES = ["M1", "M5", "M15", "M30", "H1", "H4", "D1"]


async def build_analysis_snapshot(
    provider: MT5BridgeProvider,
    symbol: str,
    count: int = 300,
    now: datetime | None = None,
) -> AnalysisSnapshot:
    """`now` (UTC) evaluates closed / stale candles as of a past time
    (historical replay); None = the real clock (live)."""
    clock = {"now": now} if now is not None else {}

    snapshot = AnalysisSnapshot(
        symbol=symbol,
        generated_at_utc=now or datetime.now(timezone.utc),
    )

    fetched = {
        timeframe: await provider.get_candles(
            symbol=symbol,
            timeframe=timeframe,
            count=count,
        )
        for timeframe in TIMEFRAMES
    }
    # The symbol's regular reopen time(s), learned from its own H1 history in
    # this same request: lets the gap check accept a holiday early close that
    # resumes at the normal reopen, while real data outages are still rejected.
    reopen_minutes = learn_session_reopen_minutes(fetched.get("H1") or [], "H1")

    for timeframe in TIMEFRAMES:

        candles = fetched[timeframe]

        validate_candle_series(candles, timeframe, session_reopen_minutes=reopen_minutes, **clock)

        analysis_candles = select_analysis_candles(
            candles,
            timeframe=timeframe,
            min_count=200,
            **clock,
        )

        if len(analysis_candles) < 200:
            raise ValueError(
                f"Insufficient candle data for {symbol} {timeframe}: "
                f"{len(analysis_candles)} candles"
            )

        # Evidence for AI: CLOSED candles only. select_analysis_candles() may
        # fall back to the raw series (incl. the forming bar), so re-filter.
        closed_candles = get_closed_candles(analysis_candles, timeframe, **clock)
        detected_patterns = (
            detect_patterns(closed_candles, at_zone=False)
            if closed_candles
            else []
        )

        closes = [c.close for c in analysis_candles]
        highs = [c.high for c in analysis_candles]
        lows = [c.low for c in analysis_candles]
        times = [c.time_utc for c in analysis_candles]

        ema20_value = ema(closes, 20)[-1]
        ema50_value = ema(closes, 50)[-1]
        ema200_value = ema(closes, 200)[-1]

        rsi_value = rsi(closes, 14)[-1]

        macd_values = macd(closes, 12, 26, 9)

        macd_value = macd_values[0][-1]
        macd_signal_value = macd_values[1][-1]
        macd_hist_value = macd_values[2][-1]

        atr_value = atr(
            highs,
            lows,
            closes,
            14,
        )[-1]

        # Swings from CLOSED candles only: a fractal needs `lookback` closed
        # candles on its right, so the forming bar must never confirm (and
        # later un-confirm) a swing.
        swing_source = closed_candles or analysis_candles
        swings = find_swings(
            highs=[c.high for c in swing_source],
            lows=[c.low for c in swing_source],
            times=[c.time_utc for c in swing_source],
            lookback=3,
        )

        structure_direction = classify_structure(swings)

        trend = analyze_trend(
            price=closes[-1],
            ema20=ema20_value,
            ema50=ema50_value,
            ema200=ema200_value,
            structure=structure_direction,
        )

        recent_swings = [
            SwingSnapshot(
                time_utc=swing.time_utc,
                type=swing.type,
                label=swing.label,
                price=swing.price,
            )
            for swing in swings[-10:]
        ]

        indicator_snapshot = IndicatorSnapshot(
            ema20=ema20_value,
            ema50=ema50_value,
            ema200=ema200_value,
            rsi14=rsi_value,
            macd=macd_value,
            macd_signal=macd_signal_value,
            macd_hist=macd_hist_value,
            atr14=atr_value,
        )

        structure_snapshot = StructureSnapshot(
            direction=structure_direction,
            recent_swings=recent_swings,
        )

        trend_snapshot = TrendSnapshot(
            direction=trend.direction,
            ema_alignment=trend.ema_alignment,
            reasons=trend.reasons,
        )

        timeframe_snapshot = TimeframeSnapshot(
            timeframe=timeframe,
            candle_time_utc=analysis_candles[-1].time_utc,
            price=closes[-1],
            indicators=indicator_snapshot,
            structure=structure_snapshot,
            trend=trend_snapshot,
            candles=list(closed_candles),
            patterns=list(detected_patterns),
        )

        snapshot.timeframes[timeframe] = timeframe_snapshot

    return snapshot


async def main():
    provider = MT5BridgeProvider(
        settings.mt5_bridge_url,
        settings.mt5_bridge_timeout_seconds,
    )

    try:
        snapshot = await build_analysis_snapshot(
            provider=provider,
            symbol="EURUSDm",
            count=300,
        )

        print("\n=== ANALYSIS SNAPSHOT ===")
        print(f"SYMBOL: {snapshot.symbol}")
        print(f"GENERATED: {snapshot.generated_at_utc}")

        for timeframe, data in snapshot.timeframes.items():

            print(f"\n--- {timeframe} ---")
            print(f"TIME      : {data.candle_time_utc}")
            print(f"PRICE     : {data.price}")
            print(f"EMA20     : {data.indicators.ema20}")
            print(f"EMA50     : {data.indicators.ema50}")
            print(f"EMA200    : {data.indicators.ema200}")
            print(f"RSI14     : {data.indicators.rsi14}")
            print(f"MACD      : {data.indicators.macd}")
            print(f"MACD SIG  : {data.indicators.macd_signal}")
            print(f"MACD HIST : {data.indicators.macd_hist}")
            print(f"ATR14     : {data.indicators.atr14}")
            print(f"STRUCTURE : {data.structure.direction}")
            print(f"TREND     : {data.trend.direction}")
            print(f"EMA ALIGN : {data.trend.ema_alignment}")

            print("SWINGS:")

            for swing in data.structure.recent_swings[-5:]:
                print(
                    f"  {swing.time_utc} | "
                    f"{swing.type} | "
                    f"{swing.label or '-'} | "
                    f"{swing.price}"
                )

    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
