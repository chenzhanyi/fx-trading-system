"""擺動極值假突破吞沒逆勢波段。"""

import math
from typing import NamedTuple

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Open
from fx.indicators import atr_series


DEFAULTS = {
    "swing_side": 2,
    "atr_period": 14,
    "move_atr": 3.0,
    "stop_atr": 1.0,
    "size_ratio": 1.0,
}
RANGES = {'swing_side': (1, 4), 'atr_period': (10, 20), 'move_atr': (2.0, 4.0), 'stop_atr': (0.5, 1.5), 'size_ratio': (0.5, 1.0)}


class Swing(NamedTuple):
    open_time: np.datetime64
    price: float
    price_r: float


def mid_prices(bid_prices, ask_prices):
    # [D1]
    bid = bid_prices.to_numpy(dtype=float, na_value=np.nan)
    ask = ask_prices.to_numpy(dtype=float, na_value=np.nan)
    return (bid + ask) / 2


def comparison_price(ctx, value):
    # [D1] 缺值維持為 NaN，價格比較不成立。
    return ctx.round_price(float(value)) if math.isfinite(value) else math.nan


def swing_confirmations(ctx, prices, side, compare):
    # [D2] 各窗口的末根收盤時才確認中央根。
    rounded = np.array([comparison_price(ctx, value) for value in prices])
    windows = sliding_window_view(rounded, 2 * side + 1)
    centers = windows[:, side:side + 1]
    left = compare(centers, windows[:, :side]).all(axis=1)
    right = compare(centers, windows[:, side + 1:]).all(axis=1)
    return centers[:, 0], left & right


def price_snapshot(pairs):
    snapshot = {}
    for name, (raw, rounded) in pairs.items():
        snapshot[name] = float(raw) if math.isfinite(raw) else None
        snapshot[f"{name}_r"] = float(rounded) if math.isfinite(rounded) else None
    return snapshot


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                if isinstance(default, bool):
                    valid = value is default
                else:
                    valid = (
                        not isinstance(value, bool)
                        and isinstance(value, (int, float))
                        and value == default
                    )
                if not valid:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            low, high = RANGES[name]
            allowed_types = (int,) if isinstance(low, int) and isinstance(high, int) else (int, float)
            if isinstance(value, bool) or not isinstance(value, allowed_types):
                raise ValueError(f"{name} 的參數型別錯誤")
            if not low <= value <= high:
                raise ValueError(f"{name} 必須介於 {low} 與 {high} 之間")
            self.params[name] = value

        self.lookback = max(2 * self.params["swing_side"], self.params["atr_period"]) + 2 + 1
        self.last_close_time = None
        self.swings = (None, None)
        self.swings_prev = (None, None)
        self.swings_prev_prev = (None, None)

    def advance_swings(self, ctx, open_times, close_times, high, low):
        # [D3] 首次從窗口開頭建立狀態，此後只處理新收盤根。
        first_new = 0
        if self.last_close_time is not None:
            first_new = close_times.searchsorted(self.last_close_time, side="right")
        if first_new == len(close_times):
            return

        # [D2] 批次檢查新確認根所需的窗口。
        side = self.params["swing_side"]
        first_complete = max(first_new, 2 * side)
        if first_complete < len(close_times):
            start = first_complete - 2 * side
            high_r, high_confirmed = swing_confirmations(ctx, high[start:], side, np.greater)
            low_r, low_confirmed = swing_confirmations(ctx, low[start:], side, np.less)

        for index in range(first_new, len(close_times)):
            # [D3] 保留最近三根收盤時各自已確認的擺點。
            self.swings_prev_prev = self.swings_prev
            self.swings_prev = self.swings
            if index < first_complete:
                continue

            # [D2] 擺點時間取中央根開盤時間。
            center = index - side
            center_time = open_times[center]
            if np.isnat(center_time):
                continue
            candidate = index - first_complete
            swing_high, swing_low = self.swings
            if high_confirmed[candidate]:
                swing_high = Swing(center_time, float(high[center]), high_r[candidate])
            if low_confirmed[candidate]:
                swing_low = Swing(center_time, float(low[center]), low_r[candidate])
            self.swings = (swing_high, swing_low)  # [D3]

        self.last_close_time = close_times[-1]

    def exit_signal(self, ctx, position, now, high, low, close):
        # [X6] 實際開倉後，以緊鄰的前一根 H4 作參考。
        if len(close) < 2 or position.entry_time >= now:
            return None

        close_r = comparison_price(ctx, close[-1])
        if position.direction == "short":
            # [X4]
            extreme, field = high, "high"
            reference_r = comparison_price(ctx, extreme[-2])
            crossed = close_r > reference_r
        else:
            # [X5]
            extreme, field = low, "low"
            reference_r = comparison_price(ctx, extreme[-2])
            crossed = close_r < reference_r
        if not crossed:
            return None

        snapshot = price_snapshot({
            "mid_close": (close[-1], close_r),
            "mid_close_prev": (close[-2], comparison_price(ctx, close[-2])),
            f"mid_{field}": (extreme[-1], comparison_price(ctx, extreme[-1])),
            f"mid_{field}_prev": (extreme[-2], reference_r),
        })
        return Close(reason="收盤越過前根極值", indicators=snapshot, fraction=1)  # [X6]

    def entry_signal(self, ctx, bars, high, low, close):
        # [D1] 突破前根、突破根和確認根是末三根。
        before_breakout = -2 - 1
        period = self.params["atr_period"]
        if len(close) < period + 2 + 1:  # [D4]
            return None
        swing_high, swing_low = self.swings_prev_prev  # [D3]
        if swing_high is None or swing_low is None or swing_high.open_time == swing_low.open_time:
            return None

        # [D3] 推進起點必須晚於待突破的擺點。
        if swing_low.open_time > swing_high.open_time:
            direction = "short"
            level, target = swing_high, swing_low  # [X1]
            extreme, field = high, "high"
        else:
            direction = "long"
            level, target = swing_low, swing_high  # [X2]
            extreme, field = low, "low"

        open_px = mid_prices(bars["bid_open"], bars["ask_open"])
        breakout_open, confirm_open = open_px[-2:]
        breakout_close, confirm_close = close[-2:]
        prior_extreme, breakout_extreme, confirm_extreme = extreme[before_breakout:]
        breakout_open_r = comparison_price(ctx, breakout_open)
        confirm_open_r = comparison_price(ctx, confirm_open)
        breakout_close_r = comparison_price(ctx, breakout_close)
        confirm_close_r = comparison_price(ctx, confirm_close)
        prior_extreme_r = comparison_price(ctx, prior_extreme)
        breakout_extreme_r = comparison_price(ctx, breakout_extreme)

        if direction == "short":
            # [E1]
            # [E3] 向上突破後看跌吞沒，收盤回到待測高點下方。
            if not (
                prior_extreme_r <= level.price_r < breakout_extreme_r
                and breakout_close_r > breakout_open_r
                and confirm_close_r < confirm_open_r
                and confirm_open_r >= breakout_close_r
                and confirm_close_r <= breakout_open_r
                and confirm_close_r < level.price_r
            ):
                return None
            if not confirm_close_r > target.price_r:  # [E6]
                return None
            distance = prior_extreme - target.price  # [F1]
        else:
            # [E2]
            # [E4] 向下突破後看漲吞沒，收盤回到待測低點上方。
            if not (
                prior_extreme_r >= level.price_r > breakout_extreme_r
                and breakout_close_r < breakout_open_r
                and confirm_close_r > confirm_open_r
                and confirm_open_r <= breakout_close_r
                and confirm_close_r >= breakout_open_r
                and confirm_close_r > level.price_r
            ):
                return None
            if not confirm_close_r < target.price_r:  # [E6]
                return None
            distance = target.price - prior_extreme  # [F2]

        # [D4] 只用 SMA 真實波幅，並要求最早一項有前收盤價。
        atr = atr_series(high, low, close, period, method="sma")
        prior_atr, confirm_atr = atr[before_breakout], atr[-1]
        prior_atr_r = comparison_price(ctx, prior_atr)
        confirm_atr_r = comparison_price(ctx, confirm_atr)
        if not (prior_atr_r > 0 and confirm_atr_r > 0):
            return None

        # [F3] 先用原值計算距離與門檻，再各自取整比較。
        threshold = self.params["move_atr"] * prior_atr
        distance_r = comparison_price(ctx, distance)
        threshold_r = comparison_price(ctx, threshold)
        if not distance_r >= threshold_r:
            return None

        # [S3] 指令使用原值。持倉時維持初始止損。
        buffer = self.params["stop_atr"] * confirm_atr
        if direction == "short":
            stop = max(breakout_extreme, confirm_extreme) + buffer  # [S1]
        else:
            stop = min(breakout_extreme, confirm_extreme) - buffer  # [S2]
        if not (math.isfinite(stop) and math.isfinite(target.price)):  # [E6]
            return None

        snapshot = price_snapshot({
            "mid_open": (confirm_open, confirm_open_r),
            "mid_open_prev": (breakout_open, breakout_open_r),
            "mid_close": (confirm_close, confirm_close_r),
            "mid_close_prev": (breakout_close, breakout_close_r),
            f"mid_{field}": (confirm_extreme, comparison_price(ctx, confirm_extreme)),
            f"mid_{field}_prev": (breakout_extreme, breakout_extreme_r),
            f"mid_{field}_before_breakout": (prior_extreme, prior_extreme_r),
            "breakout_level": (level.price, level.price_r),
            "target": (target.price, target.price_r),
            "atr": (confirm_atr, confirm_atr_r),
            "atr_prev": (atr[-2], comparison_price(ctx, atr[-2])),
            "atr_before_breakout": (prior_atr, prior_atr_r),
            "move_distance": (distance, distance_r),
            "move_threshold": (threshold, threshold_r),
        })
        snapshot["breakout_level_open_time"] = np.datetime_as_string(level.open_time, timezone="UTC")
        snapshot["target_open_time"] = np.datetime_as_string(target.open_time, timezone="UTC")
        snapshot["atr_method"] = "sma"
        snapshot["stop"] = float(stop)
        # [E5] 市價入場由引擎在第一根可成交的 M1 開盤執行。
        return Open(
            direction,
            stop=float(stop),
            target=target.price,  # [X3] 固定於入場判定所用的推進起點。
            indicators=snapshot,
            size_factor=self.params["size_ratio"],  # [P1]
        )

    def on_bar(self, ctx):
        # [D1]
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H4":
            return None
        bars = ctx.bars("H4", self.lookback)
        if len(bars) == 0:
            return None

        open_times = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        high = mid_prices(bars["bid_high"], bars["ask_high"])
        low = mid_prices(bars["bid_low"], bars["ask_low"])
        self.advance_swings(ctx, open_times, close_times, high, low)

        now = ctx.now
        if close_times[-1] != now.to_datetime64():  # [E5] [X6]
            return None
        close = mid_prices(bars["bid_close"], bars["ask_close"])
        position = ctx.position
        if position is not None:  # [E6]
            return self.exit_signal(ctx, position, now, high, low, close)
        return self.entry_signal(ctx, bars, high, low, close)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
