"""EURUSD 日線 SMA 交叉與次根收盤確認。"""

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma


DEFAULTS = {
    "fast_period": 15,
    "slow_period": 25,
    "trend_period": 50,
    "stop_distance": 200,
    "target_distance": 400,
    "size_factor": 1.0,
}
RANGES = {'fast_period': (11, 18), 'slow_period': (22, 32), 'trend_period': (40, 65), 'stop_distance': (170, 230), 'target_distance': (340, 460), 'size_factor': (0.5, 1.0)}

PRICE_PER_POINT = float("0.0001")  # [S3] EURUSD 每點的價格換算值


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")

        values = {**DEFAULTS, **params}
        for name, value in values.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 須為布林值，收到 {value!r}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 須為數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 須為整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須介於 {lower} 與 {upper}，收到 {value!r}")

        self.fast_period = values["fast_period"]
        self.slow_period = values["slow_period"]
        self.trend_period = values["trend_period"]
        self.lookback = max(  # [D6]
            self.fast_period + 2,
            self.slow_period + 2,
            self.trend_period + 1,
        )
        self.stop_offset = values["stop_distance"] * PRICE_PER_POINT  # [S3]
        self.target_offset = values["target_distance"] * PRICE_PER_POINT  # [X1] [X2]
        self.size_factor = values["size_factor"]  # [P1]

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":  # [D1] 判定週期與適用品種
            return None
        if ctx.position is not None or ctx.order is not None:  # [E3]
            # [S3] [X2] 由引擎按開倉指定的固定價位整筆止損或止盈。
            return None

        bars = ctx.bars("D1", self.lookback)  # [D1] 平台在 D1 收盤時交出已收盤資料
        if len(bars) < self.lookback:  # [D6]
            return None
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        # [D6] 兩欄覆蓋各 SMA 窗口、兩根中間價及兩個方向的入場基準。
        if not (np.isfinite(bid_close).all() and np.isfinite(ask_close).all()):
            return None

        mid_close = (bid_close + ask_close) / 2  # [D2]
        # [D3] [E3] 最後一根是確認根，只檢查緊接在它之前的交叉根。
        cross_history = mid_close[:-1]
        close = float(mid_close[-1])
        close_prev = float(cross_history[-1])
        # [D1] [D2] 只算交叉前根及交叉根的快線與慢線。
        fast = sma(cross_history[-(self.fast_period + 1):], self.fast_period)
        slow = sma(cross_history[-(self.slow_period + 1):], self.slow_period)
        fast_cross_prev, fast_cross = float(fast[-2]), float(fast[-1])
        slow_cross_prev, slow_cross = float(slow[-2]), float(slow[-1])

        round_price = ctx.round_price  # [D2]
        close_r, close_prev_r = round_price(close), round_price(close_prev)
        fast_cross_prev_r, fast_cross_r = round_price(fast_cross_prev), round_price(fast_cross)
        slow_cross_prev_r, slow_cross_r = round_price(slow_cross_prev), round_price(slow_cross)
        crossed_up = fast_cross_prev_r <= slow_cross_prev_r and fast_cross_r > slow_cross_r  # [D3]
        crossed_down = fast_cross_prev_r >= slow_cross_prev_r and fast_cross_r < slow_cross_r  # [D3]
        long_confirmed = crossed_up and close_r > close_prev_r  # [E1]
        short_confirmed = crossed_down and close_r < close_prev_r  # [E2]
        if not (long_confirmed or short_confirmed):
            return None

        # [D1] [D2] [D5] 趨勢過濾用交叉根的中間價收盤值和趨勢線。
        trend_cross = float(sma(cross_history[-self.trend_period:], self.trend_period)[-1])
        trend_cross_r = round_price(trend_cross)
        if long_confirmed and close_prev_r > trend_cross_r:  # [F1]
            direction = "long"
            entry_reference = float(ask_close[-1])  # [D4]
            stop = entry_reference - self.stop_offset  # [S1] [S3]
            target = entry_reference + self.target_offset  # [X2]
        elif short_confirmed and close_prev_r < trend_cross_r:  # [F2]
            direction = "short"
            entry_reference = float(bid_close[-1])  # [D4]
            stop = entry_reference + self.stop_offset  # [S2] [S3]
            target = entry_reference - self.target_offset  # [X2]
        else:
            return None

        indicators = {
            "close": close,
            "close_r": close_r,
            "close_prev": close_prev,
            "close_prev_r": close_prev_r,
            "fast_cross": fast_cross,
            "fast_cross_r": fast_cross_r,
            "fast_cross_prev": fast_cross_prev,
            "fast_cross_prev_r": fast_cross_prev_r,
            "slow_cross": slow_cross,
            "slow_cross_r": slow_cross_r,
            "slow_cross_prev": slow_cross_prev,
            "slow_cross_prev_r": slow_cross_prev_r,
            "trend_cross": trend_cross,
            "trend_cross_r": trend_cross_r,
            "entry_reference": entry_reference,
        }
        return Open(  # [E3]
            direction=direction,
            stop=stop,
            target=target,
            indicators=indicators,
            size_factor=self.size_factor,  # [P1]
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
