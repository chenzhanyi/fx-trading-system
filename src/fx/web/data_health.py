"""控制台歷史數據的時效。沿用各品種交易時段及合成週期的分桶規則。"""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache

import pandas as pd

from ..data.history_calendar import provider
from ..data.quality import open_mask
from ..data.resample import bucket_bounds

_MINUTE = pd.Timedelta(minutes=1)


def archive_coverage(tfs: dict) -> dict:
    from ..data.history_catalog import YEARS

    m1 = tfs.get("M1", {})
    if m1.get("bad_files"):
        return {"state": "unreadable"}
    missing = sorted(set(YEARS) - set(m1.get("years", [])))
    return {"state": "missing_archive" if missing else "archived", "missing_years": missing,
            "first_year": YEARS[0], "last_year": YEARS[-1]}


@lru_cache(maxsize=32)
def _older_lag(start, stop, week_open, week_close, daily_break, calendar, symbol, source):
    """很久未更新時按年分塊。舊區間截至整日，避免每次刷新重掃多年。"""
    session = {"week_open": week_open, "week_close": week_close, "daily_break": daily_break}
    lag = 0
    while start < stop:
        end = min(stop, start + pd.Timedelta(days=365))
        grid = pd.date_range(start, end, freq="min", inclusive="left")
        lag += int((open_mask(grid, session) & (calendar.mask(grid, symbol, source) == 0)).sum())
        start = end
    return lag


def freshness(tfs: dict, session: dict | None, now: datetime, *, symbol=None, calendar=None) -> dict:
    """以最後一根已收盤的交易分鐘為準。M1 和合成文件都記錄開盤時間。"""
    m1 = tfs.get("M1", {})
    if m1.get("bad_files"):
        return {"state": "unreadable"}
    if not m1.get("last"):
        return {"state": "missing"}
    last = pd.to_datetime(m1["last"], utc=True, errors="coerce")
    end = pd.Timestamp(now).floor("min")
    if pd.isna(last) or last >= end or last != last.floor("min"):
        return {"state": "invalid"}
    if not session or not session.get("week_close") or not session.get("week_open"):
        return {"state": "unknown"}
    # 包含紐約換季多出的一小時，休市時可回溯至上次收盤。
    grid = pd.date_range(end.normalize() - pd.Timedelta(days=8), end, inclusive="left", freq="min")
    regular = open_mask(grid, session)
    if calendar is not None:
        source = provider(m1.get("last_source") or "")
        status = calendar.mask(grid, symbol, source)
        # 若休市時段未獲確認，也不能因為暫無新報價而斷言已落後。
        if ((grid > last) & regular & (status == 2)).any() and not ((grid > last) & regular & (status == 0)).any():
            return {"state": "unknown"}
        regular &= status == 0
    opened = grid[regular]
    if opened.empty:
        return {"state": "unknown"}
    expected = opened[-1]
    if last > expected:
        # 休市表只排除缺失分鐘。提早收市時間後若仍有有效收盤資料，要保留它。
        if calendar is None or status[grid.get_loc(last)] != 1:
            return {"state": "invalid"}
        expected = last
    # 合成未追上也不能報已補齊。比較所屬週期，不能直接比較各週期時間戳。
    latest = pd.Series([last])
    behind = []
    for tf, info in tfs.items():
        if tf == "M1":
            continue
        bucket = bucket_bounds(latest, tf)[0].iloc[0]
        derived = pd.to_datetime(info.get("last"), utc=True, errors="coerce")
        if pd.isna(derived) or derived < bucket:
            behind.append(tf)
        elif derived > bucket:
            return {"state": "invalid"}
    if calendar is None:
        lag = int((expected - last) // _MINUTE)
    else:
        lag = int((opened > last).sum())
        if last + _MINUTE < grid[0]:
            lag += _older_lag(last + _MINUTE, grid[0], session["week_open"], session["week_close"],
                              tuple(session.get("daily_break") or ()), calendar, symbol, source)
    return {"state": "lagging" if lag else "incomplete" if behind else "latest",
            "last_closed": (last + _MINUTE).isoformat(), "lag_minutes": lag,
            "expected_close": (expected + _MINUTE).isoformat(), "pending_timeframes": behind}
