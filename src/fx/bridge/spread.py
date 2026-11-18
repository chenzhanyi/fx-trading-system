"""Reconstruct historical asks from prior-session live spread observations.

The source must be one source/symbol feed, or carry ``source``/``symbol`` columns
so observations can be matched without mixing accounts or instruments. This is a
pure in-memory transformation: it never writes market data files.
"""
from __future__ import annotations

import statistics

import numpy as np
import pandas as pd

from ..data.quality import open_mask
from ..data.resample import trading_day_bounds

ASK_COLUMNS = tuple(f"ask_{field}" for field in ("open", "high", "low", "close"))
DEFAULT_LOOKBACK_DAYS = 42
DEFAULT_MAX_SESSIONS = 5
DEFAULT_WINDOW_MINUTES = 5
DEFAULT_MIN_SAMPLES = 10
DEFAULT_MIN_SESSIONS = 2
_DOW = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def reconstruct_backfill_asks(
    frame: pd.DataFrame,
    session: dict,
    *,
    max_lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    window_minutes: int = DEFAULT_WINDOW_MINUTES,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_sessions: int = DEFAULT_MIN_SESSIONS,
) -> pd.DataFrame:
    """Return a copy with backfill asks rebuilt from earlier trading sessions.

    Each missing/historical backfill ask uses the median of live ``spread_avg``
    observations from the same source and symbol, from up to ``max_sessions``
    prior sessions and within +/- ``window_minutes`` of the target's
    session-relative minute. Session-relative time is based on the New York
    17:00 trading-day boundary; ``session`` excludes the daily break (22:00 UTC
    in winter, 21:00 UTC in summer). The weekly opening segment is kept
    separate from regular weekday sessions, so the Sunday open does not borrow
    weekday rollover samples. At least ``min_samples`` across
    ``min_sessions`` are required. No current packet spread is consulted.

    Rows without a supported estimate retain every bid OHLC value and receive
    NaN ask OHLC/ask spread with ``ask_rule='missing_prior_session_spread'``.
    Existing live asks are left intact. Older stored backfill rows are
    recalculated only in this returned frame; callers must not persist it over
    the original feed.
    """
    if frame.empty:
        return frame.copy()
    if max_lookback_days < 1 or max_sessions < 1 or window_minutes < 0 or min_samples < 1 or min_sessions < 1:
        raise ValueError("點差估計參數不合法")
    needed = {"time", "backfill", "spread_avg", "point", "digits", "bid_open", "bid_high", "bid_low", "bid_close"}
    missing = needed - set(frame.columns)
    if missing:
        raise ValueError(f"點差估計缺少字段：{', '.join(sorted(missing))}")

    out = frame.copy(deep=True)
    for col in (*ASK_COLUMNS, "ask_spread_pts"):
        if col not in out:
            out[col] = np.nan
    if "ask_rule" not in out:
        out["ask_rule"] = ""
    if "ask_reference_n" not in out:
        out["ask_reference_n"] = 0
    if "ask_reference_sessions" not in out:
        out["ask_reference_sessions"] = 0

    times = pd.to_datetime(out["time"], utc=True, errors="coerce")
    valid_time = times.notna().to_numpy()
    if not valid_time.any():
        return out
    # pandas 4 may preserve parquet timestamps as microseconds; normalize to ns
    # before integer arithmetic because the constants below are nanoseconds.
    times_ns = times.dt.as_unit("ns")
    time_series = pd.Series(times_ns, index=out.index)
    session_open, _ = trading_day_bounds(time_series)
    session_open = session_open.dt.as_unit("ns")
    session_ns = session_open.astype("int64").to_numpy()
    time_ns = times_ns.astype("int64").to_numpy()
    minute_from_open = ((time_ns - session_ns) // 60_000_000_000).astype("int64")
    weekly_open_phase = np.zeros(len(out), dtype=bool)
    backfill = out["backfill"].fillna(False).astype(bool).to_numpy()
    spreads = pd.to_numeric(out["spread_avg"], errors="coerce").to_numpy(dtype="float64")
    session_open_mask = np.zeros(len(out), dtype=bool)
    valid_positions = np.flatnonzero(valid_time)
    if isinstance(session, dict) and {"week_open", "week_close"} <= session.keys():
        session_open_mask[valid_positions] = open_mask(pd.DatetimeIndex(times.iloc[valid_positions]), session)
        try:
            day_name, hm = str(session["week_open"]).split()
            open_minute = int(hm.split(":")[0]) * 60 + int(hm.split(":")[1])
            ny = times.dt.tz_convert("America/New_York")
            minute_of_day = ny.dt.hour.to_numpy() * 60 + ny.dt.minute.to_numpy()
            weekly_open_phase = ((ny.dt.day_of_week.to_numpy() == _DOW[day_name])
                                 & (minute_of_day >= open_minute))
        except (KeyError, ValueError, TypeError):
            session_open_mask[:] = False

    group_cols = [name for name in ("source", "symbol") if name in out.columns]
    group_values = [out[name].astype("object").to_numpy() for name in group_cols]

    def group_key(pos: int) -> tuple:
        key = []
        for values in group_values:
            value = values[pos]
            try:
                missing = bool(pd.isna(value))
            except (TypeError, ValueError):
                missing = False
            key.append(("__missing_group_value__",) if missing else value)
        return tuple(key)

    # Index live observations by source/symbol and trading session. Invalid or
    # synthetic/backfill spread fields never become observations.
    samples: dict[tuple, dict[bool, dict[int, list[tuple[int, float]]]]] = {}
    seen_observations = set()
    live_positions = np.flatnonzero(valid_time & ~backfill & session_open_mask & np.isfinite(spreads) & (spreads >= 0))
    # If a packet repeats a live minute already on disk, prefer the later row
    # from the incoming packet rather than weighting the same minute twice.
    for pos in live_positions[::-1]:
        key = group_key(pos)
        observation_key = (key, int(time_ns[pos]))
        if observation_key in seen_observations:
            continue
        seen_observations.add(observation_key)
        samples.setdefault(key, {}).setdefault(bool(weekly_open_phase[pos]), {}).setdefault(int(session_ns[pos]), []).append(
            (int(minute_from_open[pos]), float(spreads[pos])))
    for sessions in samples.values():
        for phase_sessions in sessions.values():
            for rows in phase_sessions.values():
                rows.sort(key=lambda item: item[0])

    bid_arrays = {field: pd.to_numeric(out[f"bid_{field}"], errors="coerce").to_numpy(dtype="float64")
                  for field in ("open", "high", "low", "close")}
    points = pd.to_numeric(out["point"], errors="coerce").to_numpy(dtype="float64")
    digits = pd.to_numeric(out["digits"], errors="coerce").fillna(0).to_numpy(dtype="int64")
    cutoff_ns = 60_000_000_000 * 60 * 24 * max_lookback_days
    for pos in np.flatnonzero(valid_time & backfill):
        # Samples and targets must both be inside their symbol's session.
        # Otherwise an XAU daily-break backfill minute could borrow the
        # neighboring open minute because trading-day-relative time continues
        # across the configured break.
        if not session_open_mask[pos]:
            out.iat[pos, out.columns.get_loc("ask_rule")] = "missing_prior_session_spread"
            out.iat[pos, out.columns.get_loc("ask_spread_pts")] = np.nan
            out.iat[pos, out.columns.get_loc("ask_reference_n")] = 0
            out.iat[pos, out.columns.get_loc("ask_reference_sessions")] = 0
            for col in ASK_COLUMNS:
                out.iat[pos, out.columns.get_loc(col)] = np.nan
            continue
        candidates = samples.get(group_key(pos), {}).get(bool(weekly_open_phase[pos]), {})
        lower = int(session_ns[pos]) - cutoff_ns
        eligible_sessions = sorted((sid for sid in candidates if lower <= sid < int(session_ns[pos])), reverse=True)
        reference: list[float] = []
        used_sessions = 0
        target_minute = int(minute_from_open[pos])
        for sid in eligible_sessions:
            rows = candidates[sid]
            values = [spread for minute, spread in rows if abs(minute - target_minute) <= window_minutes]
            if not values:
                continue
            reference.extend(values)
            used_sessions += 1
            if used_sessions >= max_sessions:
                break

        out.iat[pos, out.columns.get_loc("ask_reference_n")] = len(reference)
        out.iat[pos, out.columns.get_loc("ask_reference_sessions")] = used_sessions
        estimated = len(reference) >= min_samples and used_sessions >= min_sessions
        if not estimated:
            out.iat[pos, out.columns.get_loc("ask_rule")] = "missing_prior_session_spread"
            out.iat[pos, out.columns.get_loc("ask_spread_pts")] = np.nan
            for col in ASK_COLUMNS:
                out.iat[pos, out.columns.get_loc(col)] = np.nan
            continue

        spread_pts = float(statistics.median(reference))
        out.iat[pos, out.columns.get_loc("ask_rule")] = "fill_previous_sessions_median"
        out.iat[pos, out.columns.get_loc("ask_spread_pts")] = spread_pts
        for field, col in zip(("open", "high", "low", "close"), ASK_COLUMNS):
            bid = bid_arrays[field][pos]
            out.iat[pos, out.columns.get_loc(col)] = round(bid + spread_pts * points[pos], int(digits[pos])) if np.isfinite(bid) else np.nan
    return out
