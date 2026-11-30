"""Strategy intelligence foundation (Stage 2): evidence, regime and MTF context.

Deterministic layers over the engine's existing detector output
(technical/smc.py per timeframe). They describe the market; they never emit
BUY/SELL - the Trade Plan (analysis/trade_plan.py) remains the only decision.
"""
