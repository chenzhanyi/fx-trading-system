"""亞洲區間標準差外延反轉策略。"""

from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Context, PlaceOrder
from fx.indicators import donchian


DEFAULTS = {
    "range_start_hour": 20,
    "range_end_hour": 0,
    "range_bars": 16,
    "max_sd": 4,
    "entry_sd": 2,
    "stop_step": 1,
    "target_step": 1,
}

NEW_YORK = "America/New_York"


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未定義的策略參數 {sorted(unknown)}")
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")

        self.params = DEFAULTS.copy()
        self.last_range_end = None

    def on_bar(self, ctx: Context) -> PlaceOrder | None:
        # [E3] [F2] 此策略在 EURUSD 的 M15 收盤判定。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M15":
            return None

        params = self.params
        now = ctx.now
        # [D2] [E3] 用紐約鐘點定位區間終點，每個終點只判定一次。
        local_time = now.tz_convert(NEW_YORK).tz_localize(None)
        if local_time != local_time.normalize().replace(hour=params["range_end_hour"]):
            return None
        if self.last_range_end == now:
            return None
        self.last_range_end = now

        # [F3] 持倉或掛單均禁止送出新單。
        # [S2] [X2] 持倉沿用原止損及止盈，由引擎處理出場。
        if ctx.position is not None or ctx.order is not None:
            return None

        # [D1] [D2] 先計算當地日期和鐘點，再套用該時刻的紐約時區。
        range_start = (local_time - np.timedelta64(1, "D")).replace(
            hour=params["range_start_hour"]
        ).tz_localize(NEW_YORK)

        # [D3] 核對整個區間的覆蓋範圍、開盤歸屬及相鄰時間。
        range_bars = params["range_bars"]
        bars = ctx.bars("M15", range_bars)
        if len(bars) != range_bars:
            return None
        start_time = range_start.to_datetime64()
        end_time = now.to_datetime64()
        open_times = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if (
            open_times[0] != start_time
            or close_times[-1] != end_time
            or not np.array_equal(close_times[:-1], open_times[1:])
            or not ((open_times >= start_time) & (open_times < end_time)).all()
        ):
            return None

        # [D3] 取兩側報價的算術平均。
        extremes = bars[["bid_high", "ask_high", "bid_low", "ask_low"]].to_numpy()
        if not np.isfinite(extremes).all():
            return None
        bid_high, ask_high, bid_low, ask_low = extremes.T
        mid_high = bid_high * 0.5 + ask_high * 0.5
        mid_low = bid_low * 0.5 + ask_low * 0.5

        # [D4] 通道末值是這個完整區間的中間價高低點。
        highs, lows = donchian(mid_high, mid_low, range_bars)
        range_high, range_low = float(highs[-1]), float(lows[-1])
        range_high_r = ctx.round_price(range_high)
        range_low_r = ctx.round_price(range_low)
        # [F3] 取整後的區間必須有正寬度。
        if range_high_r <= range_low_r:
            return None

        # [D4] 以原值計算兩側從邊界到最大級數的外延線。
        offsets = np.arange(params["max_sd"] + 1) * (range_high - range_low)
        lower_lines = range_low - offsets
        upper_lines = range_high + offsets

        # [F2] 只取當時最近一根已收盤 D1，先取整再比較開收盤。
        daily = ctx.bars("D1", 1)
        if len(daily) == 0:
            return None
        daily_prices = daily[["bid_open", "ask_open", "bid_close", "ask_close"]].to_numpy()
        if not np.isfinite(daily_prices).all():
            return None
        bid_open, ask_open, bid_close, ask_close = map(float, daily_prices[-1])
        d1_open = bid_open * 0.5 + ask_open * 0.5
        d1_close = bid_close * 0.5 + ask_close * 0.5
        d1_open_r = ctx.round_price(d1_open)
        d1_close_r = ctx.round_price(d1_close)

        # [F1] 用本次日線偏向選定掛單方向，持平時不送單。
        if d1_close_r > d1_open_r:
            direction, lines = "long", lower_lines  # [E1]
        elif d1_close_r < d1_open_r:
            direction, lines = "short", upper_lines  # [E2]
        else:
            return None

        entry_level = params["entry_sd"]
        stop_level = entry_level + params["stop_step"]  # [S1]
        target_level = entry_level - params["target_step"]  # [X1] [X2]

        # [E3] 截止於交易日的區間開始鐘點。引擎包含在截止時刻收盤的 M1。
        expire_at = local_time.replace(hour=params["range_start_hour"]).tz_localize(
            NEW_YORK
        ).tz_convert("UTC")
        return PlaceOrder(
            kind="limit",
            direction=direction,
            price=float(lines[entry_level]),
            stop=float(lines[stop_level]),
            target=float(lines[target_level]),
            size_factor=1,  # [P1]
            expire_at=expire_at,
            indicators={
                "range_high": range_high,
                "range_high_r": range_high_r,
                "range_low": range_low,
                "range_low_r": range_low_r,
                "d1_open": d1_open,
                "d1_open_r": d1_open_r,
                "d1_close": d1_close,
                "d1_close_r": d1_close_r,
            },
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
