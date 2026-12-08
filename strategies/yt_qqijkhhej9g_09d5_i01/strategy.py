"""ICT PO3（AMD）假突破反轉策略。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr, donchian


DEFAULTS = {
    "range_bars": 20,
    "atr_period": 14,
    "range_atr_mult": 2.0,
    "trend_bars": 10,
    "trend_atr_mult": 2.0,
    "swing_bars": 3,
    "target_lookback": 120,
    "stop_offset": 0.1,
    "base_size_factor": 1.0,
}
RANGES = {'range_bars': (14, 28), 'atr_period': (10, 20), 'range_atr_mult': (1.5, 3.0), 'trend_bars': (6, 14), 'trend_atr_mult': (1.5, 3.0), 'swing_bars': (2, 5), 'target_lookback': (72, 168), 'stop_offset': (0.1, 0.5), 'base_size_factor': (0.5, 1.0)}

# [S3] 基本信息定義的點價值。
POINT_IN_PRICE = float("0.0001")


@dataclass(frozen=True)
class SwingCheck:
    window_start: np.datetime64
    bar_time: np.datetime64
    price: float
    price_r: float
    neighbor: float
    neighbor_r: float


def rounded_price(ctx, value):
    # [D1] 缺值保留為 NaN，使價格比較不成立。
    return ctx.round_price(value) if isfinite(value) else np.nan


def record_price(snapshot, name, raw, rounded):
    snapshot[name] = float(raw) if isfinite(raw) else None
    snapshot[f"{name}_r"] = float(rounded) if isfinite(rounded) else None


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值，收到 {value!r}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {value!r}")

            if name in RANGES:
                lower, upper = RANGES[name]
                if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                    raise ValueError(f"{name} 必須是整數，收到 {value!r}")
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須介於 {lower} 與 {upper}，收到 {value!r}")
            elif value != default:
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            self.params[name] = value

        # 當根與前一根各可突破。最早需要箱體之前的基準根及 ATR 的前收盤。
        self.lookback = max(
            self.params["range_bars"] + max(self.params["atr_period"], self.params["trend_bars"]) + 2 + 1,
            self.params["target_lookback"],
        )
        self.last_swing_check_time = None
        self.swings = {"short": [], "long": []}

    def assess_breakout(self, ctx, high, low, close, breakout, close_r, breakout_close_r):
        # [D2] 對這根突破 K 線固定箱體，ATR 與位移都以箱體前一根為末根。
        p = self.params
        range_start = breakout - p["range_bars"]
        base = range_start - 1
        upper, lower = donchian(high[range_start:breakout], low[range_start:breakout], p["range_bars"])
        atr_window = slice(base - p["atr_period"], base + 1)
        base_atr = atr(high[atr_window], low[atr_window], close[atr_window], p["atr_period"])
        trend_move = close[base] - close[base - p["trend_bars"]]
        values = {
            "high": high[breakout],
            "low": low[breakout],
            "range_upper": upper[-1],
            "range_lower": lower[-1],
            "range_width": upper[-1] - lower[-1],
            "range_limit": base_atr * p["range_atr_mult"],
            "atr": base_atr,
            "trend_move": trend_move,
            "trend_distance": abs(trend_move),
            "trend_limit": base_atr * p["trend_atr_mult"],
        }
        rounded = {name: rounded_price(ctx, value) for name, value in values.items()}
        upper_r, lower_r = rounded["range_upper"], rounded["range_lower"]
        range_ok = upper_r > lower_r and rounded["range_width"] < rounded["range_limit"]
        trend_ok = rounded["trend_distance"] >= rounded["trend_limit"]

        # [E3] 呼叫端只檢查當根及緊接於當根之前的突破根。
        same_bar = breakout == len(close) - 1
        # [E4] 隔根確認時，突破根須收在突破側或該側邊界。
        short_close_ok = same_bar or breakout_close_r >= upper_r
        long_close_ok = same_bar or breakout_close_r <= lower_r

        inside = lower_r < close_r < upper_r
        # [E1] 上破後收回箱內。
        short_pattern = rounded["high"] > upper_r and inside and short_close_ok
        # [E2] 下破後收回箱內。
        long_pattern = rounded["low"] < lower_r and inside and long_close_ok
        # [F1] 做空須有箱體及前段上行。
        if short_pattern and range_ok and trend_ok and rounded["trend_move"] > 0:
            return "short", values, rounded
        # [F2] 做多須有箱體及前段下行。
        if long_pattern and range_ok and trend_ok and rounded["trend_move"] < 0:
            return "long", values, rounded
        return None, values, rounded

    def update_swings(self, ctx, times, high, low):
        # [D3] 每個窗口以最後一根的收盤時間追蹤確認進度。
        side = self.params["swing_bars"]
        first_end = 2 * side
        if self.last_swing_check_time is not None:
            first_end = max(first_end, times.searchsorted(self.last_swing_check_time, side="right"))
        first_start = first_end - 2 * side
        new_checks = {}

        for direction, prices, extreme in (("short", low, np.min), ("long", high, np.max)):
            swings = [swing for swing in self.swings[direction] if swing.window_start >= times[0]]
            checks = []
            if first_end < len(times):
                windows = np.lib.stride_tricks.sliding_window_view(prices[first_start:], 2 * side + 1)
                left = extreme(windows[:, :side], axis=1)
                right = extreme(windows[:, side + 1:], axis=1)
                neighbors = extreme(np.stack((left, right)), axis=0)
                # 取整單調。與兩側極值取整後比較，等價於與每根取整後的價格嚴格比較。
                for start, (price, neighbor) in enumerate(zip(windows[:, side], neighbors), first_start):
                    price_r = rounded_price(ctx, price)
                    neighbor_r = rounded_price(ctx, neighbor)
                    check = SwingCheck(times[start], times[start + side], price, price_r, neighbor, neighbor_r)
                    checks.append(check)
                    qualifies = price_r < neighbor_r if direction == "short" else price_r > neighbor_r
                    if qualifies:
                        swings.append(check)

            self.swings[direction] = swings
            new_checks[direction] = checks

        self.last_swing_check_time = times[-1]
        return new_checks

    def find_target(self, direction, close_r):
        # [X3] 從近期開始比較，取整後同價時保留最先遇到的擺動根。
        swings = reversed(self.swings[direction])
        if direction == "short":
            # [X1] 做空取收盤價下方最高的已確認支撐。
            return max((swing for swing in swings if swing.price_r < close_r),
                       key=lambda swing: swing.price_r, default=None)
        # [X2] 做多取收盤價上方最低的已確認阻力。
        return min((swing for swing in swings if swing.price_r > close_r),
                   key=lambda swing: swing.price_r, default=None)

    def on_bar(self, ctx):
        # [D1] 按規則單的品種和固定週期，只取已收盤 H1。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        bars = ctx.bars("H1", self.lookback)
        if len(bars) < self.lookback:
            return None

        bid_high, ask_high, bid_low, ask_low = (
            bars[column].to_numpy(dtype=float, na_value=np.nan)
            for column in ("bid_high", "ask_high", "bid_low", "ask_low")
        )
        high = (bid_high + ask_high) / 2
        low = (bid_low + ask_low) / 2
        # [D3] 窗口隨 H1 收盤更新，供之後的入場判定使用。
        target_lookback = self.params["target_lookback"]
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")[-target_lookback:]
        new_checks = self.update_swings(ctx, times, high[-target_lookback:], low[-target_lookback:])

        # [E5] 空倉才可入場。
        # [X4] 持倉時由引擎沿用初始止損與止盈出場。
        if ctx.position is not None:
            return None
        bid_close = bars["bid_close"].to_numpy(dtype=float, na_value=np.nan)
        ask_close = bars["ask_close"].to_numpy(dtype=float, na_value=np.nan)
        close = (bid_close + ask_close) / 2
        close_r = rounded_price(ctx, close[-1])
        if not isfinite(close_r):
            return None
        close_prev_r = rounded_price(ctx, close[-2])

        current, previous = len(close) - 1, len(close) - 2
        current_direction, current_raw, current_rounded = self.assess_breakout(
            ctx, high, low, close, current, close_r, close_r,
        )
        previous_direction, previous_raw, previous_rounded = self.assess_breakout(
            ctx, high, low, close, previous, close_r, close_prev_r,
        )
        directions = {direction for direction in (current_direction, previous_direction) if direction is not None}
        if not directions:
            return None

        targets = {direction: self.find_target(direction, close_r) for direction in sorted(directions)}
        # [E5] 有符合 X3 的目標才有資格。
        eligible = [(direction, target) for direction, target in targets.items() if target is not None]
        # [E6] 雙向同時有資格時跳過。同方向優先採較早的突破根。
        if len(eligible) != 1:
            return None
        direction, target = eligible[0]
        breakout = previous if direction == previous_direction else current

        # [S3] 按報價側的突破極值外移固定點距，向引擎提交原值。
        stop_distance = self.params["stop_offset"] * POINT_IN_PRICE
        if direction == "short":
            # [S1] 賣價最高價加上正點距。
            stop_basis = ask_high[breakout]
            stop = stop_basis + stop_distance
        else:
            # [S2] 買價最低價減去正點距。
            stop_basis = bid_low[breakout]
            stop = stop_basis - stop_distance

        snapshot = {
            "breakout_bars_ago": current - breakout,
            "target_bars_ago": int(len(times) - 1 - times.searchsorted(target.bar_time)),
            "atr_method": "sma",
        }
        record_price(snapshot, "close", close[-1], close_r)
        record_price(snapshot, "close_prev", close[-2], close_prev_r)
        for name in current_raw:
            record_price(snapshot, name, current_raw[name], current_rounded[name])
            record_price(snapshot, f"{name}_prev", previous_raw[name], previous_rounded[name])
        for side_direction, checks in new_checks.items():
            audited = {check.bar_time: check for check in checks}
            if side_direction in directions:
                audited.update((swing.bar_time, swing) for swing in self.swings[side_direction])
            for check in audited.values():
                bars_ago = len(times) - 1 - times.searchsorted(check.bar_time)
                name = f"swing_{side_direction}_{bars_ago}_bars_ago"
                record_price(snapshot, name, check.price, check.price_r)
                record_price(snapshot, f"{name}_neighbor", check.neighbor, check.neighbor_r)
        record_price(snapshot, "target", target.price, target.price_r)
        record_price(snapshot, "stop_basis", stop_basis, rounded_price(ctx, stop_basis))
        record_price(snapshot, "stop", stop, rounded_price(ctx, stop))

        # [E6] 當前確認根收盤發出市價開倉指令。
        # [P1] 倉位由引擎的基礎設定乘上指定比例。
        return Open(direction, stop=float(stop), target=float(target.price),
                    size_factor=self.params["base_size_factor"], indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
