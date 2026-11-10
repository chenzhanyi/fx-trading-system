"""由 M1 合成大週期。

- M5/M15/H1：按 UTC 整點對齊。
- D1：交易日 = 紐約 17:00 至次日紐約 17:00，開收盤時刻各自由紐約時間換算成 UTC，
  夏令時自動處理（換時那天長 23 或 25 小時，落在週末休市內）。
- H4：交易日開盤起每 4 小時一根（紐約 17/21/1/5/9/13 點），末根收盤不超過交易日收盤。
- close_time 為該週期名義收盤時刻；open_time <= M1 時間 < close_time。
"""
from __future__ import annotations

import pandas as pd

from .store import PRICE_COLS

NY = "America/New_York"
DAY_START_HOUR = 17
UTC_TF = {"M5": "5min", "M15": "15min", "H1": "1h"}
TIMEFRAMES = ["M5", "M15", "H1", "H4", "D1"]

AGG = {}
for _side in ("bid", "ask"):
    AGG.update({f"{_side}_open": "first", f"{_side}_high": "max",
                f"{_side}_low": "min", f"{_side}_close": "last"})
AGG["volume"] = "sum"
OUT_COLS = ["open_time", "close_time", *PRICE_COLS, "volume", "source"]


def trading_day_bounds(t: pd.Series) -> tuple[pd.Series, pd.Series]:
    """每個 UTC 時刻所屬紐約交易日的 (開盤, 收盤)，皆為 UTC。"""
    ny = t.dt.tz_convert(NY).dt.tz_localize(None)
    day = (ny - pd.Timedelta(hours=DAY_START_HOUR)).dt.floor("D")
    uniq = pd.DatetimeIndex(day.unique())
    # 紐約 17:00 不會落在夏令時的不存在或重複時段
    opens = (uniq + pd.Timedelta(hours=DAY_START_HOUR)).tz_localize(NY).tz_convert("UTC")
    closes = (uniq + pd.Timedelta(days=1, hours=DAY_START_HOUR)).tz_localize(NY).tz_convert("UTC")
    o = pd.Series(opens, index=uniq)
    c = pd.Series(closes, index=uniq)
    return (day.map(o).astype(t.dtype), day.map(c).astype(t.dtype))


def bucket_bounds(t: pd.Series, timeframe: str) -> tuple[pd.Series, pd.Series]:
    """每根 M1 所屬大週期 K 線的 (open_time, close_time)。"""
    if timeframe in UTC_TF:
        step = pd.Timedelta(UTC_TF[timeframe])
        o = t.dt.floor(UTC_TF[timeframe])
        return o, o + step
    d_open, d_close = trading_day_bounds(t)
    if timeframe == "D1":
        return d_open, d_close
    if timeframe == "H4":
        step = pd.Timedelta(hours=4)
        k = (t - d_open) // step
        o = d_open + k * step
        c = (o + step).where(o + step <= d_close, d_close)
        return o, c
    raise ValueError(f"未知週期 {timeframe}，可選 {TIMEFRAMES}")


def resample(m1_df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """純函數：M1（欄位 time、bid_*/ask_*、volume、可選 source）→ 大週期 K 線。"""
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"未知週期 {timeframe}，可選 {TIMEFRAMES}")
    if len(m1_df) == 0:
        return pd.DataFrame(columns=OUT_COLS)
    df = m1_df.sort_values("time", kind="stable")
    t = pd.to_datetime(df["time"], utc=True)
    o, c = bucket_bounds(t, timeframe)
    work = df[[*PRICE_COLS, "volume"]].copy()
    work["open_time"] = o.to_numpy()
    work["close_time"] = c.to_numpy()
    g = work.groupby(["open_time", "close_time"], sort=True)
    out = g.agg(AGG)
    if "source" in df.columns:
        src = df["source"].astype(str).to_numpy()
        s = pd.DataFrame({"open_time": o.to_numpy(), "close_time": c.to_numpy(), "s": src})
        sg = s.groupby(["open_time", "close_time"], sort=True)["s"]
        first, nuniq = sg.first(), sg.nunique()
        out["source"] = first.where(nuniq == 1, "mixed")
    else:
        out["source"] = ""
    out = out.reset_index()
    return out[OUT_COLS]
