"""Dynamic multi-timeframe context: roles, combined direction, conflicts.

Roles (preference order; a timeframe takes a role only when its data is
fresh and sufficient - see evidence.timeframe_status):
  htf_context   : D1, H4   (both when available)
  setup         : H1, then M30 as fallback
  confirmation  : M15, M5  (both when available)
  refinement    : M1       (optional)

Direction per timeframe = its structure state from technical/smc.py (the
direction of its latest BOS/CHoCH). A role's direction is the shared
direction of its timeframes; disagreement inside a role is "conflicted".
The combined context reports alignment (aligned / conflict / partial /
unknown), explicit conflicts and every source of uncertainty (missing or
stale timeframes, UNKNOWN regimes). It never produces a BUY/SELL per
timeframe; the Trade Plan stays the only decision.
"""

from __future__ import annotations

from typing import Any

ROLE_PREFERENCES = {
    "htf_context": (("D1", "H4"), "all"),
    "setup": (("H1", "M30"), "first"),
    "confirmation": (("M15", "M5"), "all"),
    "refinement": (("M1",), "first"),
}
USABLE = {"fresh"}


def _role_direction(dirs: list[str | None]) -> str:
    known = {d for d in dirs if d in ("bullish", "bearish")}
    if not dirs or not known:
        return "unknown"
    if len(known) > 1:
        return "conflicted"
    return known.pop()


def build_mtf_context(
    smc_reads: dict[str, dict[str, Any]],
    timeframe_status: dict[str, dict[str, Any]],
    regimes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    roles: dict[str, Any] = {}
    uncertainty: list[str] = []
    for role, (prefs, mode) in ROLE_PREFERENCES.items():
        usable = [tf for tf in prefs if (timeframe_status.get(tf) or {}).get("status") in USABLE]
        for tf in prefs:
            st = (timeframe_status.get(tf) or {}).get("status", "missing")
            if st not in USABLE:
                uncertainty.append(f"{tf} {st} ({role})")
        chosen = usable if mode == "all" else usable[:1]
        members = [
            {"timeframe": tf, "direction": (smc_reads.get(tf) or {}).get("trend"),
             "regime": (regimes.get(tf) or {}).get("regime", "UNKNOWN")}
            for tf in chosen
        ]
        for m in members:
            if m["regime"] == "UNKNOWN":
                uncertainty.append(f"{m['timeframe']} regime UNKNOWN ({role})")
        roles[role] = {
            "timeframes": chosen,
            "direction": _role_direction([m["direction"] for m in members]) if members else "unavailable",
            "members": members,
        }

    core = ("htf_context", "setup", "confirmation")
    directions = {r: roles[r]["direction"] for r in core}
    conflicts = [f"{r} has conflicting timeframes" for r, d in directions.items() if d == "conflicted"]
    known = {r: d for r, d in directions.items() if d in ("bullish", "bearish")}
    pairs = [("htf_context", "setup"), ("setup", "confirmation"), ("htf_context", "confirmation")]
    for a, b in pairs:
        if a in known and b in known and known[a] != known[b]:
            conflicts.append(f"{a} {known[a]} vs {b} {known[b]}")

    if conflicts:
        alignment = "conflict"
    elif len(known) == len(core):
        alignment = "aligned"
    elif known:
        alignment = "partial"
    else:
        alignment = "unknown"

    return {
        "unified": unified_bias(smc_reads, timeframe_status, regimes),
        "roles": roles,
        "htf_bias": directions["htf_context"],
        "alignment": alignment,
        "conflicts": conflicts,
        "uncertainty": uncertainty,
        "note": "context only; the Trade Plan action is the single executable decision",
    }


UNIFIED_STATES = ("BULLISH", "BEARISH", "NEUTRAL", "RANGING", "MIXED", "WAITING_FOR_CONFIRMATION")


def unified_bias(
    smc_reads: dict[str, dict[str, Any]],
    timeframe_status: dict[str, dict[str, Any]],
    regimes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """One directional hierarchy (Stage 6), never averaged:
      D1 / H4 external .. trend of MAJOR swings (smc result["external"])
      H1 setup .......... internal (minor) structure trend
      M15 / M5 internal . internal structure trend; M1 refinement
    htf_bias: D1 and H4 external agree -> that direction; only one known ->
    that one (partial); they disagree -> "conflicted"; none -> None.
    state: MIXED (conflicted), WAITING_FOR_CONFIRMATION (HTF direction while
    the H1 setup structure points the other way: an internal pullback),
    BULLISH / BEARISH, RANGING (no HTF direction, H4 regime RANGING), NEUTRAL.
    Only FRESH timeframes contribute; the rest are reported as unavailable."""
    def fresh(tf: str) -> bool:
        return (timeframe_status.get(tf) or {}).get("status") == "fresh"

    def ext(tf: str) -> str | None:
        return ((smc_reads.get(tf) or {}).get("external") or {}).get("trend") if fresh(tf) else None

    def internal(tf: str) -> str | None:
        return (smc_reads.get(tf) or {}).get("trend") if fresh(tf) else None

    d1, h4 = ext("D1"), ext("H4")
    known = [x for x in (d1, h4) if x in ("bullish", "bearish")]
    if len(known) == 2 and known[0] != known[1]:
        htf = "conflicted"
    elif known:
        htf = known[0]
    else:
        htf = None
    setup = internal("H1")
    lower = {tf: internal(tf) for tf in ("M15", "M5")}
    notes: list[str] = []
    if htf == "conflicted":
        state = "MIXED"
        notes.append(f"D1 external {d1} vs H4 external {h4}")
    elif htf in ("bullish", "bearish"):
        if setup in ("bullish", "bearish") and setup != htf:
            state = "WAITING_FOR_CONFIRMATION"
            notes.append(f"H1 internal structure {setup} against the {htf} external HTF bias (internal pullback)")
        else:
            state = htf.upper()
        if len(known) == 1:
            notes.append("only one of D1 / H4 has an external trend")
    elif ((regimes.get("H4") or {}).get("regime")) == "RANGING":
        state = "RANGING"
    else:
        state = "NEUTRAL"
        notes.append("no external D1/H4 structure trend")
    internal_htf = {tf: internal(tf) for tf in ("D1", "H4")}
    for tf in ("D1", "H4"):
        if internal_htf[tf] and ext(tf) and internal_htf[tf] != ext(tf):
            notes.append(f"{tf} internal structure {internal_htf[tf]} differs from its external {ext(tf)} (minor move)")
    return {
        "state": state,
        "htf_bias": htf,
        "external": {"D1": d1, "H4": h4},
        "internal_htf": internal_htf,
        "setup_H1": setup,
        "internal": lower,
        "refinement_M1": internal("M1"),
        "unavailable": [tf for tf in ("D1", "H4", "H1", "M15", "M5", "M1") if not fresh(tf)],
        "notes": notes,
    }
