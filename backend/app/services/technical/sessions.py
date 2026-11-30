"""ICT kill zones with verified time-zone handling.

Windows are defined in America/New_York local time and converted with the
system IANA time-zone database (zoneinfo), so US daylight-saving changes are
handled by the database, not by hand-written offsets:

    London Open  02:00-05:00 New York
    NY AM        08:30-11:00 New York
    NY PM        13:30-16:00 New York

Kill-zone evidence is authoritative ("valid") only when both hold:
1. the IANA zone "America/New_York" loads, and
2. the candle timestamps are verified as UTC for this analysis: the latest
   closed M1 candle closed no more than MAX_TIMESTAMP_LAG_MINUTES before the
   analysis time (the bridge's time_utc tracks the real UTC clock).
Otherwise the result is "unsupported" with the reason (market closed, data
lagging, broker-time candles or no time-zone data): session timing is then
not used as evidence.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

KILL_ZONES = (
    ("London Open", 2 * 60, 5 * 60),
    ("NY AM", 8 * 60 + 30, 11 * 60),
    ("NY PM", 13 * 60 + 30, 16 * 60),
)
MAX_TIMESTAMP_LAG_MINUTES = 10
NEW_YORK = "America/New_York"


def _new_york():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(NEW_YORK)
    except Exception:  # noqa: BLE001 - missing tz database is a supported state
        return None


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def timestamps_verified(at_utc: Any, last_m1_open_utc: Any) -> tuple[bool, str]:
    """True when the newest closed M1 candle closed within the allowed lag of
    the analysis time (UTC-aligned, fresh data)."""
    at, last = _utc(at_utc), _utc(last_m1_open_utc)
    if at is None or last is None:
        return False, "no M1 candle time to verify against"
    lag = at - (last + timedelta(minutes=1))
    if lag < timedelta(minutes=-1):
        return False, f"candle time is {-lag} ahead of the analysis time (not UTC)"
    if lag > timedelta(minutes=MAX_TIMESTAMP_LAG_MINUTES):
        return False, f"latest M1 candle closed {lag} before the analysis time (market closed or data lagging)"
    return True, "M1 candle time matches the UTC analysis time"


def kill_zone(at_utc: Any, last_m1_open_utc: Any = None) -> dict[str, Any]:
    tz = _new_york()
    at = _utc(at_utc)
    if tz is None or at is None:
        return {"status": "unsupported", "reason": "IANA time-zone data unavailable" if tz is None else "no analysis time",
                "active": None, "in_killzone": False}
    ny = at.astimezone(tz)
    minutes = ny.hour * 60 + ny.minute
    active = next((name for name, start, end in KILL_ZONES if start <= minutes < end), None)
    verified, why = timestamps_verified(at, last_m1_open_utc)
    return {
        "status": "valid" if verified else "unsupported",
        "reason": why,
        "ny_time": ny.strftime("%H:%M"),
        "ny_utc_offset": ny.strftime("%z"),
        "active": active,
        "in_killzone": active is not None,
        "windows_ny": [f"{n} {s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}" for n, s, e in KILL_ZONES],
    }
