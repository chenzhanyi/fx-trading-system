"""控制台歷史數據的時效。沿用各品種交易時段及合成週期的分桶規則。"""
from __future__ import annotations

from datetime import datetime

import pandas as pd

from ..data.quality import open_mask
from ..data.resample import bucket_bounds

_MINUTE = pd.Timedelta(minutes=1)


def freshness(tfs: dict, session: dict | None, now: datetime) -> dict:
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
    grid = pd.date_range(end=end - _MINUTE, periods=8 * 1440, freq="min")
    opened = grid[open_mask(grid, session)]
    if opened.empty:
        return {"state": "unknown"}
    expected = opened[-1]
    if last > expected:
        return {"state": "invalid"}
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
    lag = int((expected - last) // _MINUTE)
    return {"state": "lagging" if lag else "incomplete" if behind else "latest",
            "last_closed": (last + _MINUTE).isoformat(), "lag_minutes": lag,
            "expected_close": (expected + _MINUTE).isoformat(), "pending_timeframes": behind}
