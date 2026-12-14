"""策略包的生效時刻：該策略判定周期的「下一根 K 線收盤」（設計 §12.4）。

K 線邊界直接重用系統的 ``fx.data.resample.bucket_bounds``（M5/M15/H1 按 UTC 整點；D1 = 紐約 17:00 日界；
H4 = 交易日開盤起每 4 小時、末根收在日界），交易時段用 ``fx.data.quality.open_mask``（config/symbols.yaml 的
session：週開收市、日內休市）。兩者都依賴 pandas，所以放在這裡，package.py 保持純標準庫（工作站有 pandas）。

規則：staged_at 之後（嚴格晚於）第一個「名義收盤時刻」，而且那根 K 線在交易時段內至少有一分鐘（休市中
不會有 K 線、也不會有判定）。剛好等於某根收盤 ⟹ 取再下一根（那一根的判定可能在核驗前已做完，取下一根
兩邊才確定）。假日停市不在 session 裡：那時算出的生效時刻落在停市中，但閘門只比「決策時刻 ≥ 生效時刻」，
停市中沒有決策，結果與真正下一根相同。
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd

from ..data.quality import open_mask
from ..data.resample import TIMEFRAMES, bucket_bounds

__all__ = ["DEFAULT_SESSION", "SUPPORTED", "effective_at", "effective_at_iso"]

# 預設交易時段＝外匯一般週時段（EURUSD 的 symbols.yaml 設定）。呼叫方應傳該品種自己的 session。
DEFAULT_SESSION = {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None}
SUPPORTED = ("M1", *TIMEFRAMES)
_LOOKBACK = pd.Timedelta(days=2)       # 涵蓋 staged_at 所在 D1/H4 的開盤
_HORIZON = pd.Timedelta(days=10)       # 跨週末、長假後仍找得到


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    if t.tzinfo is None:
        raise ValueError(f"時刻必須帶時區：{value!r}")
    return t.tz_convert("UTC")


def effective_at(staged_at, timeframe: str, session: dict | None = None) -> datetime:
    """staged_at（帶時區的 datetime／Timestamp／ISO 字串）之後，timeframe 的下一根 K 線收盤（UTC datetime）。

    session：該品種的 config/symbols.yaml session；省略 ⟹ ``DEFAULT_SESSION``。
    """
    if timeframe not in SUPPORTED:
        raise ValueError(f"未知判定周期 {timeframe}，可選 {SUPPORTED}")
    staged = _utc(staged_at)
    session = session or DEFAULT_SESSION
    start = staged.floor("min") - _LOOKBACK
    minutes = pd.date_range(start, staged.floor("min") + _HORIZON, freq="min", inclusive="left")
    minutes = minutes[open_mask(minutes, session)]
    if timeframe == "M1":
        closes = pd.Series(minutes + pd.Timedelta(minutes=1))
    else:
        closes = bucket_bounds(pd.Series(minutes), timeframe)[1]
    closes = closes[closes > staged]
    if closes.empty:
        raise ValueError(f"{staged.isoformat()} 之後 {_HORIZON} 內找不到 {timeframe} 的 K 線收盤（交易時段設定有誤？）")
    return closes.min().to_pydatetime()


def effective_at_iso(staged_at, timeframe: str, session: dict | None = None) -> str:
    """同 ``effective_at``，回 UTC ISO 字串（與 target_book 的時刻寫法相同，可直接放進閘門狀態）。"""
    return pd.Timestamp(effective_at(staged_at, timeframe, session)).tz_convert("UTC").isoformat()
