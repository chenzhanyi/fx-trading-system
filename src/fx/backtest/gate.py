"""時鐘閘口：策略取數據的唯一入口。

- 閘口持有當前時間 now，只交出 close_time ≤ now 的 K 線（M1 的收盤 = time + 1 分鐘）。
- 大週期在名義收盤後才可見；交出的永遠是副本。
- 各週期由 M1 合成。已收盤的 K 線只依賴它自己的 M1，
  故「全量合成再按 close_time 篩」與「對 now 之前的 M1 前綴合成」逐欄相同（tests/test_gate.py 驗證）。
- 這裡只有 K 線，不預算任何指標。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..data.resample import OUT_COLS, TIMEFRAMES, resample

M1_STEP = pd.Timedelta(minutes=1)


def m1_as_bars(m1: pd.DataFrame) -> pd.DataFrame:
    """M1 轉成與大週期相同的欄位格式（open_time、close_time…）。"""
    out = m1.rename(columns={"time": "open_time"}).copy()
    out["close_time"] = out["open_time"] + M1_STEP
    if "source" not in out.columns:
        out["source"] = ""
    return out[OUT_COLS].reset_index(drop=True)


class Gate:
    def __init__(self, m1: pd.DataFrame):
        m1 = m1.sort_values("time", kind="stable").reset_index(drop=True)
        self._m1 = m1
        self._bars: dict[str, pd.DataFrame] = {}
        self._close_ns: dict[str, np.ndarray] = {}
        self._now: pd.Timestamp | None = None

    @property
    def now(self) -> pd.Timestamp:
        if self._now is None:
            raise RuntimeError("閘口時間未設定")
        return self._now

    def _set_now(self, now: pd.Timestamp) -> None:
        """只供引擎調用。"""
        self._now = pd.Timestamp(now)

    def _table(self, tf: str) -> tuple[pd.DataFrame, np.ndarray]:
        if tf not in self._bars:
            if tf == "M1":
                bars = m1_as_bars(self._m1)
            elif tf in TIMEFRAMES:
                bars = resample(self._m1, tf)
            else:
                raise ValueError(f"未知週期 {tf}")
            bars = bars.reset_index(drop=True)
            self._bars[tf] = bars
            self._close_ns[tf] = bars["close_time"].to_numpy("datetime64[ns]").view("int64")
        return self._bars[tf], self._close_ns[tf]

    def bars(self, tf: str, n: int) -> pd.DataFrame:
        """close_time ≤ now 的最後 n 根（副本）。"""
        if int(n) < 1:
            raise ValueError("n 必須 ≥ 1")
        df, cns = self._table(tf)
        k = int(np.searchsorted(cns, self.now.value, side="right"))
        return df.iloc[max(0, k - int(n)):k].copy().reset_index(drop=True)

    def _closes(self, tf: str) -> pd.DataFrame:
        """只供引擎取判定時刻表（open_time、close_time）。"""
        return self._table(tf)[0][["open_time", "close_time"]]
