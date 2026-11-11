"""數據分段與保留段守衛。區間一律左閉右開、UTC。

守衛在引擎入口（run_backtest）裡：實際回測區間觸及保留段而沒有顯式放行 ⟹ 拋 HoldoutError；
放行（HoldoutPass）時追加一行使用記錄。命令行、截斷測試、策略校驗、抽查都經過 run_backtest，
因此都受同一道守衛保護。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


class HoldoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class HoldoutPass:
    """顯式放行保留段。strategy 寫進使用記錄；log_path 為 None 時寫到 settings.yaml 的 holdout_log。

    log_path 只供測試把記錄寫到臨時目錄（不再接受環境變量覆蓋，見 config.path）。
    """
    strategy: str
    log_path: Path | None = None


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


def _write_log(log_path: Path, strategy: str, symbol: str, timeframe: str, start, end) -> None:
    line = "\t".join([datetime.now(timezone.utc).isoformat(timespec="seconds"), strategy, symbol,
                      timeframe, str(_ts(start)), str(_ts(end))])
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def guard(segments: dict, start, end, *, allow: bool, log_path: Path, strategy: str,
          symbol: str, timeframe: str) -> bool:
    """與保留段重疊且未顯式允許 ⟹ 拋 HoldoutError；允許則追加一行使用記錄。返回是否重疊。"""
    if not overlaps_holdout(segments, start, end):
        return False
    if not allow:
        raise HoldoutError(f"區間 {start} ~ {end} 與保留段重疊；確需使用請加 --holdout")
    _write_log(log_path, strategy, symbol, timeframe, start, end)
    return True


def default_segments() -> dict:
    from ..data import config
    return config.settings()["segments"]


def check_run(segments: dict | None, start, end, holdout: HoldoutPass | None, *, symbol: str,
              timeframe: str) -> bool:
    """引擎入口的守衛：[start, end) 是實際回測區間。返回是否用了保留段。"""
    segs = default_segments() if segments is None else segments
    if not overlaps_holdout(segs, start, end):
        return False
    h0 = segment_range(segs, "holdout")[0]
    if holdout is None:
        raise HoldoutError(f"回測區間 {_ts(start)} ~ {_ts(end)} 觸及保留段（{h0.date()} 起）。"
                           "保留段只在最後驗收時顯式使用一次；命令行要加 --holdout 才放行。")
    if not isinstance(holdout, HoldoutPass):
        raise TypeError("holdout 只接受 HoldoutPass（顯式放行）")
    if holdout.log_path is None:
        from ..data import config
        log_path = config.path("holdout_log")
    else:
        log_path = holdout.log_path
    _write_log(log_path, holdout.strategy, symbol, timeframe, start, end)
    return True
