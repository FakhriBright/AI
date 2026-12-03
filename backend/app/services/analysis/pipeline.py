import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Any

from app.services.ai.cache import (
    get_cached_analysis,
    make_analysis_fingerprint,
    store_cached_analysis,
)
from app.services.ai.metrics import metrics_collector
from app.services.ai.reasoning import AIReasoningService
from app.services.ai.serializer import build_ai_context
from app.services.analysis.bias import MarketBias, build_market_bias
from app.services.analysis.builder import build_analysis_snapshot
from app.services.analysis.confirmation import ConfirmationResult, confirm_scenario
from app.services.analysis.context import (
    MultiTimeframeContext,
    build_multi_timeframe_context,
)
from app.services.analysis.levels import KeyLevels, build_key_levels
from app.services.analysis.risk import RiskRequest, RiskPlan, calculate_risk
from app.services.analysis.scenario import Scenario, ScenarioAnalysis, build_scenarios
from app.services.analysis.stop import StopPlan, StopRequest, calculate_stop
from app.services.analysis.trade_plan import TradePlan, apply_strategy_gate, build_trade_plan
from app.services.analysis.snapshot import AnalysisSnapshot
from app.services.technical.smc import analyze as smc_analyze, point_from_digits
from app.services.strategy.evidence import build_evidence
from app.services.strategy.mtf_context import build_mtf_context
from app.services.strategy.regime import classify_regime
from app.services.strategy.htf_context import bias_diagnostics
from app.services.analysis.targets import collect_target_candidates
from app.services.strategy import engine as strategy_engine
from app.services.strategy.lifecycle import DEFAULT_STORE, LifecycleStore
from app.services.ai.base import AIResponse
from app.services.market_data.base import Candle, MarketDataProvider

logger = logging.getLogger(__name__)


@dataclass
class AnalysisPipelineResult:
    snapshot: AnalysisSnapshot
    context: MultiTimeframeContext
    bias: MarketBias
    levels: KeyLevels
    scenarios: ScenarioAnalysis
    selected_scenario: Scenario
    latest_candle: Candle
    confirmation: ConfirmationResult
    stop_plan: StopPlan | None
    trade_plan: TradePlan
    ai_context: dict[str, Any]
    ai_response: AIResponse
    ai_cached: bool = False


@dataclass
class DeterministicContext:
    """Deterministic pipeline output without AI call.

    Cached and reused by chat endpoint so that every chat message does not
    re-run 7-timeframe data fetch + indicator computation + scenario analysis.
    """
    snapshot: AnalysisSnapshot
    context: MultiTimeframeContext
    bias: MarketBias
    levels: KeyLevels
    scenarios: ScenarioAnalysis
    selected_scenario: Scenario
    latest_candle: Candle
    confirmation: ConfirmationResult
    stop_plan: StopPlan | None
    trade_plan: TradePlan
    ai_context: dict[str, Any]


# ---------------------------------------------------------------
# Deterministic context cache
#
# Chat messages arrive frequently.  Each one was previously running the
# full deterministic pipeline (7 × MT5 candle fetch, indicators, bias,
# levels, scenarios, confirmation, stop, risk, trade plan).
#
# The cache stores the latest DeterministicContext *per symbol* with a
# time-to-live (TTL).  Within the TTL window every chat message reuses
# the same context — zero additional MT5 / pipeline cost.
#
# The full-analysis endpoint (and the 30-second auto-refresh) always
# runs the pipeline fresh and refreshes this cache as a side-effect.
# ---------------------------------------------------------------

_DETERMINISTIC_CACHE_TTL_SECONDS = 25  # < auto-refresh interval (30 s)

_DeterministicCacheKey = tuple[str, float | None, int]


@dataclass
class _CachedDeterministic:
    ctx: DeterministicContext
    timestamp: float  # monotonic clock


_deterministic_cache: dict[_DeterministicCacheKey, _CachedDeterministic] = {}


def _store_deterministic(
    symbol: str,
    risk_percent: float | None,
    count: int,
    ctx: DeterministicContext,
) -> None:
    key = (symbol, risk_percent, count)
    _deterministic_cache[key] = _CachedDeterministic(
        ctx=ctx,
        timestamp=monotonic(),
    )


def _get_deterministic(
    symbol: str,
    risk_percent: float | None,
    count: int,
) -> DeterministicContext | None:
    key = (symbol, risk_percent, count)
    entry = _deterministic_cache.get(key)
    if entry is None:
        return None
    age = monotonic() - entry.timestamp
    if age > _DETERMINISTIC_CACHE_TTL_SECONDS:
        _deterministic_cache.pop(key, None)
        return None
    return entry.ctx


def _select_scenario(
    scenario_analysis: ScenarioAnalysis,
    bias: MarketBias,
) -> Scenario:
    """Choose the strongest evidence-backed scalp candidate for the dashboard.

    Intraday candidates remain available to AI Chat. Dashboard selection is
    restricted to scalp scenarios and then ranked by evidence, confirmation,
    proximity, and higher-timeframe alignment.
    """
    # The dashboard's primary decision is scalping. Intraday scenarios remain
    # available in the full context for AI Chat, but must not win dashboard selection.
    scenarios = scenario_analysis.scalp_scenarios
    if not scenarios:
        # A mixed/neutral entry bias is a valid market state, not a backend error.
        # Keep the dashboard and AI Chat available, but explicitly represent WAIT
        # instead of silently substituting an intraday setup into the scalp slot.
        return Scenario(
            name="scalp_wait_for_directional_bias",
            direction="mixed",
            status="conditional",
            trigger="wait_for_clear_directional_bias_and_confirmed_setup",
            invalidation="reassess_when_entry_bias_becomes_directional",
            breakout_status="awaiting",
            conviction="low",
            confluence_score=0,
            trigger_confirmed=False,
            rationale=["no_scalp_candidate", "entry_bias_not_directional", "wait_for_confirmation"],
        )

    conviction_rank = {"high": 3, "medium": 2, "low": 1}
    invalid_status = {"invalidated", "rejected"}

    def rank(scenario: Scenario) -> tuple[float, ...]:
        direction = scenario.direction
        score = float(scenario.confluence_score or 0)
        score += conviction_rank.get(scenario.conviction, 0) * 4
        if scenario.trigger_confirmed:
            score += 22
        if scenario.breakout_status in {"true_breakout", "pullback_valid"}:
            score += 8
        if scenario.near_trigger:
            score += 3
        if scenario.status in invalid_status:
            score -= 100
        if scenario.trigger_reference is None:
            score -= 8

        # Higher-timeframe alignment is important but not an absolute veto.
        if bias.htf.direction in {"bullish", "bearish"}:
            score += 7 if direction == bias.htf.direction else -7
        if bias.intraday.direction in {"bullish", "bearish"}:
            score += 3 if direction == bias.intraday.direction else -3

        distance = scenario.trigger_distance_atr
        proximity = -(float(distance) if distance is not None else 99.0)
        return (
            score,
            1.0 if scenario.trigger_confirmed else 0.0,
            float(scenario.confluence_score or 0),
            proximity,
        )

    return max(scenarios, key=rank)


def _provider_identity(ai_service: AIReasoningService) -> tuple[str, str]:
    provider = ai_service.provider
    provider_name = getattr(
        provider,
        "provider",
        type(provider).__name__,
    )
    model = getattr(provider, "model", "")
    return str(provider_name), str(model)


def _build_stop_plan(
    confirmation: ConfirmationResult,
    scenario: Scenario,
) -> tuple[StopPlan | None, str | None]:
    """Stop only at a valid invalidation reference, never estimated.

    Bearish confirmations carry it as confirmation.stop_price; bullish ones use
    the scenario's invalidation_reference. A missing or wrong-side reference
    returns (None, reason) so the plan stays at "confirmed_needs_stop" instead
    of failing the whole analysis (previously a 502, e.g. a bullish scalp
    scenario without invalidation_reference).
    """
    if not confirmation.confirmed or confirmation.entry_price is None:
        return None, None
    invalidation = (
        confirmation.stop_price
        if confirmation.stop_price is not None
        else scenario.invalidation_reference
    )
    if invalidation is None:
        return None, "No invalidation reference for the confirmed scenario; stop not placed"
    try:
        return calculate_stop(
            StopRequest(
                direction=scenario.direction,
                entry_price=confirmation.entry_price,
                trigger_reference=(
                    scenario.trigger_reference
                    if scenario.trigger_reference is not None
                    else invalidation
                ),
                invalidation_reference=invalidation,
                atr_reference=scenario.atr_reference,
            )
        ), None
    except ValueError as exc:
        return None, f"Stop not placed: {exc}"


# One pipeline run at a time per symbol (per event loop): the strategy
# lifecycle memory is read before and written after the plan is built.
_symbol_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _symbol_lock(symbol: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), symbol)
    lock = _symbol_locks.get(key)
    if lock is None:
        lock = _symbol_locks[key] = asyncio.Lock()
    return lock


async def _build_deterministic(
    symbol: str,
    provider: MarketDataProvider,
    risk_percent: float | None = None,
    count: int = 300,
    now: datetime | None = None,
    store: LifecycleStore | None = None,
) -> DeterministicContext:
    """Run the full deterministic pipeline (no AI call).

    `now` (UTC) replays the pipeline as of a past time (historical replay);
    `store` selects the strategy lifecycle memory (default: the process-wide
    in-memory store). Both default to live behaviour.
    """
    async with _symbol_lock(symbol):
        return await _build_deterministic_locked(
            symbol, provider, risk_percent, count, now, store or DEFAULT_STORE
        )


async def _build_deterministic_locked(
    symbol: str,
    provider: MarketDataProvider,
    risk_percent: float | None,
    count: int,
    now: datetime | None,
    store: LifecycleStore,
) -> DeterministicContext:
    snapshot = await build_analysis_snapshot(
        provider=provider,
        symbol=symbol,
        count=count,
        now=now,
    )

    context = build_multi_timeframe_context(snapshot)

    bias = build_market_bias(context)

    levels = build_key_levels(context)

    scenario_analysis = build_scenarios(
        context=context,
        bias=bias,
        levels=levels,
    )

    if not scenario_analysis.scenarios:
        raise RuntimeError(
            f"No scenarios generated for {symbol}"
        )

    # Broker price precision (MT5 symbol digits) for every plan level, and the
    # current spread in price units (spread_current x point) as the transaction
    # cost the minimum-RR gate deducts. Missing data -> None (gate uses gross RR).
    price_digits: int | None = None
    spread_cost: float | None = None
    info = None
    try:
        info = await provider.symbol_info(symbol)
        digits = info.digits
        if isinstance(digits, int) and not isinstance(digits, bool) and 0 <= digits <= 10:
            price_digits = digits
        spread_points, point = info.spread_current, info.point
        if (
            isinstance(spread_points, int) and not isinstance(spread_points, bool) and spread_points >= 0
            and isinstance(point, (int, float)) and not isinstance(point, bool) and point > 0
        ):
            spread_cost = spread_points * point
    except Exception:
        info = None
        price_digits = None
        spread_cost = None

    # Deterministic ICT/SMC read per timeframe, from that timeframe's own
    # CLOSED candles (technical/smc.py). Chart overlays, the desk brief and the
    # strategy engine read this; no AI is involved and no level is estimated.
    point = point_from_digits(price_digits)
    smc_reads = {
        tf: smc_analyze(
            data.evidence_candles,
            tf,
            current_price=levels.current_price,
            point=point,
        )
        for tf, data in context.timeframes.items()
    }

    # Stage 2 intelligence: typed evidence (incl. key levels), regime per
    # timeframe and the combined multi-timeframe context.
    evidence = build_evidence(smc_reads, snapshot.generated_at_utc, levels=levels)
    regimes = {tf: classify_regime(read) for tf, read in smc_reads.items()}
    mtf = build_mtf_context(smc_reads, evidence["timeframes"], regimes)

    # Stage 3: the active strategy (with hysteresis) becomes the scenario the
    # Trade Plan is built from. Without an eligible strategy the legacy scalp
    # selection is kept for display; its plan cannot execute (gate below).
    candles_by_tf = {tf: data.evidence_candles for tf, data in context.timeframes.items()}
    try:
        selection = strategy_engine.select(
            symbol, smc_reads, evidence, regimes, mtf, levels, levels.current_price,
            candles_by_tf, snapshot.generated_at_utc, store, market_bias=bias,
        )
    except Exception:
        # A strategy-engine failure must not break the analysis; without a
        # validated strategy the plan can only be WAIT (gate below).
        logger.exception("STRATEGY_ENGINE select failed for %s", symbol)
        selection = strategy_engine.empty_selection(symbol, snapshot.generated_at_utc)
    strategy_scenario = strategy_engine.scenario_for(selection, levels.current_price)
    if strategy_scenario is not None:
        scenario_analysis.strategy_scenarios = [strategy_scenario]
        selected_scenario = strategy_scenario
        confirmation_tf = selection.chosen["confirmation_tf"]
    else:
        selected_scenario = _select_scenario(
            scenario_analysis=scenario_analysis,
            bias=bias,
        )
        confirmation_tf = (
            "M5" if selected_scenario.name.startswith("scalp_") else "M15"
        )

    # Confirm against the latest CLOSED candle on the timeframe that produced
    # the setup evidence. The previous M1 fetch could use a still-forming bar
    # to confirm an M15 setup, making the entry state inconsistent with the
    # breakout classifier and candle-pattern evidence.
    confirmation_data = context.timeframes.get(confirmation_tf)
    confirmation_candles = (
        confirmation_data.evidence_candles if confirmation_data is not None else []
    )
    if not confirmation_candles:
        raise RuntimeError(
            f"No closed {confirmation_tf} candles available for {symbol}"
        )

    latest_candle = confirmation_candles[-1]

    confirmation = confirm_scenario(
        context=context,
        scenario=selected_scenario,
        latest_open=latest_candle.open,
        latest_high=latest_candle.high,
        latest_low=latest_candle.low,
        latest_close=latest_candle.close,
    )
    selected_scenario.trigger_confirmed = confirmation.confirmed

    stop_plan, stop_error = _build_stop_plan(confirmation, selected_scenario)

    risk_plan: RiskPlan | None = None
    risk_error: str | None = None

    if (
        confirmation.confirmed
        and stop_plan is not None
        and risk_percent is not None
    ):
        try:
            account = await provider.account_info()

            if account.equity > 0:
                symbol_info = info if info is not None else await provider.symbol_info(symbol)

                risk_plan = calculate_risk(
                    RiskRequest(
                        symbol=symbol,
                        account_equity=account.equity,
                        risk_percent=risk_percent,
                        entry_price=stop_plan.entry_price,
                        stop_price=stop_plan.stop_price,
                    ),
                    tick_size=symbol_info.tick_size,
                    tick_value=symbol_info.tick_value,
                    volume_min=symbol_info.volume_min,
                    volume_max=symbol_info.volume_max,
                    volume_step=symbol_info.volume_step,
                )

        except Exception as exc:
            risk_plan = None
            risk_error = str(exc)


    trade_plan = build_trade_plan(
        symbol=symbol,
        scenario=selected_scenario,
        confirmation=confirmation,
        stop_plan=stop_plan,
        risk_plan=risk_plan,
        bias=bias,
        context=context,
        levels=levels,
        risk_error=risk_error,
        stop_error=stop_error,
        price_digits=price_digits,
        spread=spread_cost,
        # Stage 3: existing liquidity / structure objects as target candidates.
        target_candidates=collect_target_candidates(smc_reads, levels),
    )

    # Stage 4: lifecycle + alerts, and the downgrade-only strategy gate on the
    # plan (BUY/SELL only when the active strategy is ENTRY_VALID). Every
    # consumer below reads this one final plan.
    try:
        strategy = strategy_engine.finalize(selection, trade_plan, candles_by_tf, store)
    except Exception:
        logger.exception("STRATEGY_ENGINE finalize failed for %s", symbol)
        apply_strategy_gate(trade_plan, entry_valid=False, strategy_id=None, lifecycle_state=None,
                            reason="strategy engine error")
        strategy = {"mode": strategy_engine.MODE, "error": "strategy engine unavailable", "active": None,
                    "lifecycle": {"state": None, "reasons": ["strategy engine error"], "entry_valid": False}}

    ai_context = build_ai_context(
        context=context,
        bias=bias,
        levels=levels,
        scenarios=scenario_analysis,
        trade_plan=trade_plan,
    )
    ai_context["smc"] = smc_reads
    ai_context["intelligence"] = {
        "evidence": evidence,
        "regimes": regimes,
        "mtf": mtf,
        "bias_diagnostics": bias_diagnostics(bias, context, smc_reads, mtf),
    }
    ai_context["strategy"] = strategy

    det = DeterministicContext(
        snapshot=snapshot,
        context=context,
        bias=bias,
        levels=levels,
        scenarios=scenario_analysis,
        selected_scenario=selected_scenario,
        latest_candle=latest_candle,
        confirmation=confirmation,
        stop_plan=stop_plan,
        trade_plan=trade_plan,
        ai_context=ai_context,
    )

    # Always refresh the deterministic cache for (symbol, risk_percent, count),
    # except for historical replays (now given), which must not leak into live.
    if now is None:
        _store_deterministic(symbol, risk_percent, count, det)

    return det


async def get_deterministic_context(
    symbol: str,
    provider: MarketDataProvider,
    risk_percent: float | None = None,
    count: int = 300,
) -> DeterministicContext:
    """Return cached deterministic context if fresh, otherwise rebuild.

    Used by the chat endpoint to avoid re-running the full pipeline on
    every message.  The full-analysis endpoint calls analyze_symbol()
    which always rebuilds and refreshes this cache.
    """
    cached = _get_deterministic(symbol, risk_percent, count)
    if cached is not None:
        return cached

    return await _build_deterministic(
        symbol=symbol,
        provider=provider,
        risk_percent=risk_percent,
        count=count,
    )


async def analyze_symbol(
    symbol: str,
    provider: MarketDataProvider,
    ai_service: AIReasoningService | None,
    risk_percent: float | None = None,
    count: int = 300,
    run_ai: bool = True,
) -> AnalysisPipelineResult:

    det = await _build_deterministic(
        symbol=symbol,
        provider=provider,
        risk_percent=risk_percent,
        count=count,
    )

    ai_cached = False

    if not run_ai:
        ai_response = AIResponse(
            provider="skipped",
            model="skipped",
            analysis="",
            raw={"status": "skipped"},
        )
    else:
        if ai_service is None:
            provider_name, model = "unavailable", "unavailable"
            ai_response = AIResponse(
                provider=provider_name,
                model=model,
                analysis="AI analysis unavailable.",
                raw={"status": "unavailable", "error_type": "provider_initialization"},
            )
            return AnalysisPipelineResult(
                snapshot=det.snapshot,
                context=det.context,
                bias=det.bias,
                levels=det.levels,
                scenarios=det.scenarios,
                selected_scenario=det.selected_scenario,
                latest_candle=det.latest_candle,
                confirmation=det.confirmation,
                stop_plan=det.stop_plan,
                trade_plan=det.trade_plan,
                ai_context=det.ai_context,
                ai_response=ai_response,
                ai_cached=False,
            )

        provider_name, model = _provider_identity(ai_service)
        fingerprint = make_analysis_fingerprint(
            det.ai_context,
            provider_name=provider_name,
            model=model,
        )
        cached = get_cached_analysis(fingerprint)

        if cached is not None:
            ai_response = cached
            ai_cached = True
            raw = dict(ai_response.raw or {})
            raw["cache_hit"] = True
            ai_response.raw = raw
            usage = raw.get("usage", {})
            tokens_saved = usage.get("total_tokens", 2500)
            metrics_collector.record_call(
                feature="Full Analysis",
                provider=provider_name,
                model=model,
                cache_status="HIT",
                prompt_tokens=0,
                completion_tokens=0,
                token_type=usage.get("type", "ACTUAL"),
                tokens_saved=tokens_saved,
            )
        else:
            try:
                ai_response = await ai_service.analyze(det.ai_context)
            except Exception as exc:
                ai_response = AIResponse(
                    provider=provider_name,
                    model=model or "unknown",
                    analysis=f"AI analysis unavailable: {exc}",
                    raw={
                        "status": "error",
                        "error_type": type(exc).__name__,
                    },
                )
            else:
                store_cached_analysis(fingerprint, ai_response)
                raw = ai_response.raw or {}
                usage = raw.get("usage", {})
                p_tok = usage.get("prompt_tokens", 0)
                c_tok = usage.get("completion_tokens", 0)
                t_type = usage.get("type", "ACTUAL")
                metrics_collector.record_call(
                    feature="Full Analysis",
                    provider=provider_name,
                    model=model,
                    cache_status="MISS",
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    token_type=t_type,
                )

    return AnalysisPipelineResult(
        snapshot=det.snapshot,
        context=det.context,
        bias=det.bias,
        levels=det.levels,
        scenarios=det.scenarios,
        selected_scenario=det.selected_scenario,
        latest_candle=det.latest_candle,
        confirmation=det.confirmation,
        stop_plan=det.stop_plan,
        trade_plan=det.trade_plan,
        ai_context=det.ai_context,
        ai_response=ai_response,
        ai_cached=ai_cached,
    )
