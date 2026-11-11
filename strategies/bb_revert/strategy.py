"""布林帶均值回歸：按 strategies/bb_revert/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import sma

DEFAULTS = {
    "bb_period": 20,
    "bb_mult": 2.0,
    "rsi_period": 14,
    "rsi_low": 30,
    "rsi_high": 70,
    "trend_ma": 200,
    "trend_dist": 500,
    "sl_buffer": 2,
    "eod_hour": 16,
    "risk_pct": 1.0,
}

RANGES = {
    "bb_period": (20, 20),
    "bb_mult": (2.0, 2.0),
    "rsi_period": (14, 14),
    "rsi_low": (30, 30),
    "rsi_high": (70, 70),
    "trend_ma": (200, 200),
    "trend_dist": (500, 500),
    "sl_buffer": (1, 10),
    "eod_hour": (15, 17),
    "risk_pct": (1.0, 1.0),
}

POINT = 1e-4  # 基本信息：點 = 0.0001
RSI_SCALE = 1e2  # RSI 公式常數


def _rolling_std(close: np.ndarray, period: int) -> np.ndarray:
    """Rolling population standard deviation over a window of size period."""
    out = np.full(len(close), np.nan)
    if len(close) < period:
        return out
    c = np.cumsum(np.insert(close, 0, 0.0))
    c2 = np.cumsum(np.insert(close ** 2, 0, 0.0))
    n = period
    mean = (c[n:] - c[:-n]) / n
    mean_sq = (c2[n:] - c2[:-n]) / n
    var = np.maximum(mean_sq - mean ** 2, 0.0)
    out[n - 1:] = np.sqrt(var)
    return out


def _wilder_rsi(close: np.ndarray, period: int) -> np.ndarray:
    """Wilder-smoothed RSI."""
    out = np.full(len(close), np.nan)
    delta = np.diff(close)
    if len(delta) < period:
        return out
    gains = np.where(delta > 0, delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    avg_gain = gains[:period].mean()
    avg_loss = losses[:period].mean()
    if avg_loss == 0:
        out[period] = RSI_SCALE
    else:
        out[period] = RSI_SCALE - RSI_SCALE / (1.0 + avg_gain / avg_loss)
    for i in range(period, len(delta)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            out[i + 1] = RSI_SCALE
        else:
            out[i + 1] = RSI_SCALE - RSI_SCALE / (1.0 + avg_gain / avg_loss)
    return out


class Strategy:
    title = "布林帶均值回歸"
    param_labels = {
        "bb_period": "布林帶週期", "bb_mult": "布林帶標準差倍數",
        "rsi_period": "RSI 週期", "rsi_low": "RSI 做多閾值", "rsi_high": "RSI 做空閾值",
        "trend_ma": "趨勢均線週期", "trend_dist": "趨勢距離上限（點）",
        "sl_buffer": "止損緩衝（點）", "eod_hour": "日內平倉時限（紐約時間）",
        "risk_pct": "每筆風險佔權益%",
    }
    indicator_labels = {
        "close": "M15 收盤價（中間價，原值）",
        "close_r": "M15 收盤價（取整後）",
        "close_prev": "前一根 M15 收盤價（原值）",
        "close_prev_r": "前一根 M15 收盤價（取整後）",
        "bb_lower": "布林帶下軌（原值）",
        "bb_lower_r": "布林帶下軌（取整後）",
        "bb_lower_prev": "前一根布林帶下軌（原值）",
        "bb_lower_prev_r": "前一根布林帶下軌（取整後）",
        "bb_upper": "布林帶上軌（原值）",
        "bb_upper_r": "布林帶上軌（取整後）",
        "bb_upper_prev": "前一根布林帶上軌（原值）",
        "bb_upper_prev_r": "前一根布林帶上軌（取整後）",
        "bb_mid": "布林帶中軌（原值）",
        "bb_mid_prev": "前一根布林帶中軌（原值）",
        "rsi": "RSI（當前一根）",
        "rsi_prev": "RSI（前一根）",
        "h1_close": "H1 收盤價（中間價，原值）",
        "h1_close_r": "H1 收盤價（取整後）",
        "trend_ma_val": "趨勢均線值（原值）",
        "trend_ma_r": "趨勢均線值（取整後）",
        "ny_hour": "紐約時間小時",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"bb_revert 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(DEFAULTS[name], int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        pos = ctx.position

        # --- M15 數據與指標 ---
        m15_need = p["bb_period"] + p["rsi_period"] + p["rsi_period"]   # 所需數據：約 50 根
        b = ctx.bars("M15", m15_need)
        if len(b) < p["bb_period"]:
            return None
        mid_close = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        mid_high = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        mid_low = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()

        # 布林帶
        bb_mid_arr = sma(mid_close, p["bb_period"])                     # [X1]
        bb_std_arr = _rolling_std(mid_close, p["bb_period"])
        bb_upper_arr = bb_mid_arr + p["bb_mult"] * bb_std_arr           # [E2]
        bb_lower_arr = bb_mid_arr - p["bb_mult"] * bb_std_arr           # [E1]

        bb_mid = float(bb_mid_arr[-1])
        bb_upper = float(bb_upper_arr[-1])
        bb_lower = float(bb_lower_arr[-1])
        if not math.isfinite(bb_mid):
            return None

        # --- 持倉處理 ---
        if pos is not None:
            # [X2] 日內平倉：紐約時間小時 ≥ eod_hour
            now = ctx.now
            ny_time = now.tz_localize("UTC").tz_convert("America/New_York") if now.tzinfo is None else now.tz_convert("America/New_York")
            ny_hour = ny_time.hour
            if ny_hour >= p["eod_hour"]:                                # [X2] 「不低於」含相等
                snap = {"ny_hour": ny_hour, "bb_mid": bb_mid}
                return Close("日內平倉", indicators=snap)               # [X2]
            # [X1] 中軌止盈：每次 M15 判定時更新止盈價為當前中軌值
            return Modify(target=bb_mid)                                # [X1]

        # --- 無持倉：檢查入場 ---
        # RSI
        rsi_arr = _wilder_rsi(mid_close, p["rsi_period"])               # [E1, E2]
        rsi_val = float(rsi_arr[-1])
        if not math.isfinite(rsi_val):
            return None

        close_val = float(mid_close[-1])
        close_r = r(close_val)
        bb_lower_r = r(bb_lower)
        bb_upper_r = r(bb_upper)

        # [E1] 做多：收盤價（取整後）< 下軌（取整後）且 RSI < rsi_low
        long_signal = close_r < bb_lower_r and rsi_val < p["rsi_low"]   # [E1]
        # [E2] 做空：收盤價（取整後）> 上軌（取整後）且 RSI > rsi_high
        short_signal = close_r > bb_upper_r and rsi_val > p["rsi_high"] # [E2]

        if not long_signal and not short_signal:
            return None

        # [F1] 趨勢過濾：H1 收盤價與趨勢均線之差的絕對值 ≤ trend_dist 點
        h1_b = ctx.bars("H1", p["trend_ma"])                           # [D1, F1]
        if len(h1_b) < p["trend_ma"]:
            return None
        h1_close_arr = ((h1_b["bid_close"] + h1_b["ask_close"]) / 2).to_numpy()
        trend_arr = sma(h1_close_arr, p["trend_ma"])                    # [D1]
        trend_val = float(trend_arr[-1])
        if not math.isfinite(trend_val):
            return None
        h1_close_val = float(h1_close_arr[-1])
        h1_close_r = r(h1_close_val)
        trend_r = r(trend_val)
        if abs(h1_close_r - trend_r) > p["trend_dist"] * POINT:        # [F1] 「不超過」含相等
            return None

        # --- 指標快照 ---
        close_prev = float(mid_close[-2]) if len(mid_close) > 1 else None
        bb_lower_prev = float(bb_lower_arr[-2]) if len(bb_lower_arr) > 1 and math.isfinite(bb_lower_arr[-2]) else None
        bb_upper_prev = float(bb_upper_arr[-2]) if len(bb_upper_arr) > 1 and math.isfinite(bb_upper_arr[-2]) else None
        bb_mid_prev = float(bb_mid_arr[-2]) if len(bb_mid_arr) > 1 and math.isfinite(bb_mid_arr[-2]) else None
        rsi_prev = float(rsi_arr[-2]) if len(rsi_arr) > 1 and math.isfinite(rsi_arr[-2]) else None

        snap = {
            "close": close_val,
            "close_r": close_r,
            "close_prev": close_prev,
            "close_prev_r": r(close_prev) if close_prev is not None else None,
            "bb_lower": bb_lower,
            "bb_lower_r": bb_lower_r,
            "bb_lower_prev": bb_lower_prev,
            "bb_lower_prev_r": r(bb_lower_prev) if bb_lower_prev is not None else None,
            "bb_upper": bb_upper,
            "bb_upper_r": bb_upper_r,
            "bb_upper_prev": bb_upper_prev,
            "bb_upper_prev_r": r(bb_upper_prev) if bb_upper_prev is not None else None,
            "bb_mid": bb_mid,
            "bb_mid_prev": bb_mid_prev,
            "rsi": rsi_val,
            "rsi_prev": rsi_prev,
            "h1_close": h1_close_val,
            "h1_close_r": h1_close_r,
            "trend_ma_val": trend_val,
            "trend_ma_r": trend_r,
        }

        # [P1] 倉位由回測設定計算，策略不帶手數
        if long_signal:                                                 # [E1]
            sl = float(mid_low[-1]) - p["sl_buffer"] * POINT           # [S1] 信號 K 線最低價 − sl_buffer 點
            return Open("long", stop=sl, target=bb_mid,                 # [S1, X1]
                        indicators=snap)
        # short_signal                                                  # [E2]
        sl = float(mid_high[-1]) + p["sl_buffer"] * POINT              # [S1] 信號 K 線最高價 + sl_buffer 點
        return Open("short", stop=sl, target=bb_mid,                    # [S1, X1]
                    indicators=snap)
