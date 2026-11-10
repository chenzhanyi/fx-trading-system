"""數據分段與保留段守衛。區間一律左閉右開、UTC。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


class HoldoutError(RuntimeError):
    pass


def _ts(x):
    if x is None:
        return None
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def segment_range(segments: dict, name: str) -> tuple[pd.Timestamp, pd.Timestamp | None]:
    if name not in segments:
        raise KeyError(f"未知分段 {name}，可選 {list(segments)}")
    a, b = segments[name]
    return _ts(a), _ts(b)


def overlaps_holdout(segments: dict, start, end) -> bool:
    h0, h1 = segment_range(segments, "holdout")
    start, end = _ts(start), _ts(end)
    after_start = end is None or end > h0
    before_end = h1 is None or start is None or start < h1
    return after_start and before_end


def guard(segments: dict, start, end, *, allow: bool, log_path: Path, strategy: str,
          symbol: str, timeframe: str) -> bool:
    """與保留段重疊且未顯式允許 ⟹ 拋 HoldoutError；允許則追加一行使用記錄。返回是否重疊。"""
    if not overlaps_holdout(segments, start, end):
        return False
    if not allow:
        raise HoldoutError(f"區間 {start} ~ {end} 與保留段重疊；確需使用請加 --holdout")
    line = "\t".join([datetime.now(timezone.utc).isoformat(timespec="seconds"), strategy, symbol,
                      timeframe, str(_ts(start)), str(_ts(end))])
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    return True
