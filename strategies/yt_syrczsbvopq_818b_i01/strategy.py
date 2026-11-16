"""依規則單實現 8／25 SMA 日線回調均值回歸。"""

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "fast_period": 8,
    "slow_period": 25,
    "stop_distance": 400,
    "size_factor": 1,
}

# [S1] 基本信息規定每點的固定價格，獨立於參數表。
POINT_SIZE = float("0.0001")


class Strategy:
    title = "8／25 SMA 日線回調均值回歸"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = values[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != expected
            ):
                raise ValueError(f"{name} 固定為 {expected}，收到 {value!r}")
            values[name] = expected

        self.params = values
        # [D2] 只保存已見過的慢線及其時間，供前一根快照使用。
        self.last_close_time = None
        self.last_slow = None

    def on_bar(self, ctx):
        # [E3] 本策略的品種為 EURUSD。
        if ctx.symbol != "EURUSD":
            raise ValueError("本策略的品種固定為 EURUSD")
        # [D3] 方向、入場及出場均在 D1 收盤判定。
        if ctx.timeframe != "D1":
            raise ValueError("本策略的判定週期固定為 D1")

        params = self.params
        # [D2] 只取所需的完整已收盤 D1 窗口。
        bars = ctx.bars("D1", params["slow_period"])
        if len(bars) < params["slow_period"]:
            return None
        bid_close = bars["bid_close"].to_numpy(dtype=float)
        ask_close = bars["ask_close"].to_numpy(dtype=float)
        if not np.isfinite(bid_close).all() or not np.isfinite(ask_close).all():
            return None

        # [D1] [D2] 由未取整的中間收盤價計算含信號 K 線的算術平均。
        mid_close = (bid_close + ask_close) / 2
        close = float(mid_close[-1])
        fast = float(mid_close[-params["fast_period"]:].mean())
        slow = float(mid_close.mean())
        close_r = ctx.round_price(close)
        fast_r = ctx.round_price(fast)
        slow_r = ctx.round_price(slow)

        # [D2] 前根數值僅作快照，所需數據均來自已見過的日線。
        close_times = bars["close_time"].to_numpy()
        close_prev = float(mid_close[-2])
        fast_prev = float(mid_close[-params["fast_period"] - 1:-1].mean())
        slow_prev = None
        if self.last_close_time == close_times[-2]:
            slow_prev = self.last_slow
        self.last_close_time = close_times[-1]
        self.last_slow = slow

        # [D2] 快照只記錄。前根慢線無已見的完整窗口時記為 None。
        snapshot = {
            "close": close,
            "close_r": close_r,
            "close_prev": close_prev,
            "close_prev_r": ctx.round_price(close_prev),
            "fast": fast,
            "fast_r": fast_r,
            "fast_prev": fast_prev,
            "fast_prev_r": ctx.round_price(fast_prev),
            "slow": slow,
            "slow_r": slow_r,
            "slow_prev": slow_prev,
            "slow_prev_r": (
                None if slow_prev is None else ctx.round_price(slow_prev)
            ),
            "bid_close": float(bid_close[-1]),
            "ask_close": float(ask_close[-1]),
        }

        position = ctx.position
        if position is not None:  # [E3] 持倉期間只判定出場。
            # [X1] [X3] 多單收盤嚴格高於快線時全數平倉。
            if position.direction == "long" and close_r > fast_r:
                return Close("中間收盤高於快線", indicators=snapshot, fraction=1)
            # [X2] [X3] 空單收盤嚴格低於快線時全數平倉。
            if position.direction == "short" and close_r < fast_r:
                return Close("中間收盤低於快線", indicators=snapshot, fraction=1)
            # [S2] [X3] 持倉期間保持初始止損，按日線條件繼續管理。
            return None

        if ctx.order is not None:  # [E3] 空倉且無掛單才能市價開倉。
            return None

        long_location = close_r < fast_r  # [E1] 本根收盤嚴格低於快線。
        short_location = close_r > fast_r  # [E2] 本根收盤嚴格高於快線。
        long_direction = fast_r > slow_r  # [F1] 快線嚴格高於慢線。
        short_direction = fast_r < slow_r  # [F2] 快線嚴格低於慢線。
        distance = params["stop_distance"] * POINT_SIZE  # [S1]

        # [E1] [E3] [F1] 每次空倉重新判定當根組合。
        if long_location and long_direction:
            return Open(
                "long",
                stop=float(ask_close[-1]) - distance,  # [S1] 原始賣價收盤基準。
                target=None,  # [X3] 固定止盈留空。
                indicators=snapshot,
                size_factor=params["size_factor"],  # [P1] 平台基礎倉位比例。
            )
        # [E2] [E3] [F2] 每次空倉重新判定當根組合。
        if short_location and short_direction:
            return Open(
                "short",
                stop=float(bid_close[-1]) + distance,  # [S1] 原始買價收盤基準。
                target=None,  # [X3] 固定止盈留空。
                indicators=snapshot,
                size_factor=params["size_factor"],  # [P1] 平台基礎倉位比例。
            )
        return None
