from typing import Any

from pydantic import BaseModel


class AIAnalysisResponse(BaseModel):
    provider: str
    model: str
    analysis: str
    raw: dict[str, Any] | None = None


class AnalysisResponse(BaseModel):
    symbol: str
    generated_at_utc: str

    market_bias: dict[str, Any]
    multi_timeframe: dict[str, Any]
    key_levels: dict[str, Any]
    scenarios: dict[str, Any]

    selected_scenario: dict[str, Any]
    latest_candle: dict[str, Any]
    confirmation: dict[str, Any]

    stop_plan: dict[str, Any] | None = None
    trade_plan: dict[str, Any]

    ai: AIAnalysisResponse

    # Deterministic chart overlays (see services/chart/overlays.py). Additive:
    # older frontends ignore it.
    chart_overlays: dict[str, Any] | None = None

    # Descriptive intelligence (evidence, regimes, multi-timeframe context);
    # additive and optional, never a trade decision (see trade_plan.action).
    intelligence: dict[str, Any] | None = None

    # Adaptive strategy engine (active strategy, lifecycle, candidates,
    # alerts; shadow mode). Additive and optional; it can only keep or
    # downgrade trade_plan.action, never create one.
    strategy: dict[str, Any] | None = None


class ChatMessage(BaseModel):
    role: str  # "user", "assistant", or "system"
    content: str


class AnalysisChatRequest(BaseModel):
    symbol: str
    message: str
    history: list[ChatMessage] = []
    analysis_context: dict[str, Any] | None = None


class AnalysisChatResponse(BaseModel):
    symbol: str
    reply: str
    provider: str
    model: str
    # Chart commands derived from this exchange without another LLM call.
    chart: dict[str, Any] | None = None

