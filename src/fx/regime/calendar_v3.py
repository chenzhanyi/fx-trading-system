"""Frozen v3 market calendar and scheduled-minute completeness helpers."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd

NY = ZoneInfo("America/New_York")


def _utc(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _calendar(config: dict | None):
    if config and "calendar" in config:
        return config["calendar"]
    return {
        "timezone": "America/New_York",
        "sessions": {
            "EURUSD": {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None},
            "XAUUSD": {"week_open": "Sun 18:00", "week_close": "Fri 17:00", "daily_break": ["17:00", "18:00"]},
        },
        "special_closures": [], "special_closure_matching": "exact_source_and_symbol",
    }


def _minute_of_week(local: datetime) -> int:
    return local.weekday() * 1440 + local.hour * 60 + local.minute


def _parse_weekday_time(value: str) -> int:
    day, clock = value.split()
    days = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
    hh, mm = map(int, clock.split(":"))
    return days[day] * 1440 + hh * 60 + mm


def _is_open(ts: pd.Timestamp, symbol: str, source: str | None, config: dict | None) -> bool:
    cal = _calendar(config)
    spec = cal["sessions"][symbol]
    local = ts.to_pydatetime().astimezone(ZoneInfo(cal.get("timezone", "America/New_York")))
    minute = _minute_of_week(local)
    op, cl = _parse_weekday_time(spec["week_open"]), _parse_weekday_time(spec["week_close"])
    opened = op <= minute < cl if op < cl else minute >= op or minute < cl
    if not opened:
        return False
    daily = spec.get("daily_break")
    if daily:
        a, b = (int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in daily)
        m = local.hour * 60 + local.minute
        if a <= m < b:
            return False
    for closure in cal.get("special_closures", []):
        if closure.get("symbol") != symbol or closure.get("source") != source:
            continue
        if _utc(closure["start"]) <= ts < _utc(closure["end"]):
            return False
    return True


def expected_open_minutes(open_time, close_time, symbol: str, source: str | None = None,
                          config: dict | None = None) -> int:
    """Count open UTC minute timestamps in the half-open H4 interval."""
    start, end = _utc(open_time), _utc(close_time)
    if start.second or start.microsecond or end.second or end.microsecond:
        raise ValueError("calendar intervals must be minute aligned")
    minutes = pd.date_range(start, end, freq="min", inclusive="left")
    return sum(_is_open(ts, symbol, source, config) for ts in minutes)


def completeness(open_time, close_time, observed_times, symbol: str, source: str | None = None,
                 config: dict | None = None) -> dict:
    """Compute exact integer 5% gate; observed timestamps count once per open minute."""
    start, end = _utc(open_time), _utc(close_time)
    times = pd.DatetimeIndex(pd.to_datetime(list(observed_times), utc=True))
    if times.has_duplicates:
        raise ValueError("duplicate timestamps must be rejected before calendar completeness")
    in_bucket = times[(times >= start) & (times < end)]
    expected = [ts for ts in pd.date_range(start, end, freq="min", inclusive="left")
                if _is_open(ts, symbol, source, config)]
    expected_set = set(expected)
    present = {ts for ts in in_bucket if ts in expected_set}
    e, missing = len(expected), len(expected) - len(present)
    return {"expected_open_minutes": e, "missing_open_minutes": missing,
            "missing_open_fraction": (missing / e if e else None),
            "complete": bool(e > 0 and missing * 20 <= e),
            "off_schedule_count": int(sum(ts not in expected_set for ts in in_bucket))}
