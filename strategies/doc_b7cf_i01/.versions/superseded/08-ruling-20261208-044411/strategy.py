"""H4 通道突破與 ATR 追蹤止損，依規則單編號實現。"""

from fx.backtest.strategy import Modify, Open
from fx.indicators import donchian, true_range


DEFAULTS = {
    "ema_period": 100,
    "breakout_period": 20,
    "atr_period": 14,
    "body_atr_multiple": 1,
    "stop_atr_multiple": 2,
    "size_factor": 1,
}
RANGES = {}


def midpoint(bars, bid_column, ask_column):
    # [D1] 先以浮點數組取買賣價，再算各 OHLC 欄的算術平均。
    bid = bars[bid_column].to_numpy(dtype=float)
    ask = bars[ask_column].to_numpy(dtype=float)
    return (bid + ask) / 2


class Strategy:
    title = "H4 通道突破與 ATR 追蹤止損"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"doc_b7cf_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != expected
            ):
                raise ValueError(f"{name} 固定為 {expected!r}")
            p[name] = expected

        self.params = p
        # [F3] 回看初始化窗口；其後只取遞推與突破核對所需的 H4。
        self.initial_window_size = max(
            p["ema_period"], p["breakout_period"] + 1, p["atr_period"] + 1
        )
        self.entry_window_size = p["breakout_period"] + 2
        self.ema_alpha = 2 / (p["ema_period"] + 1)  # [D2]
        self.last_close_time = None
        self.last_close = None
        self.ema_value = None
        self.atr_value = None
        self.initial_window_first_close_time = None
        self.initial_window_last_close_time = None
        self.signal_close = None
        self.signal_atr = None
        self.extreme_close = None

    def advance_ema(self, closes):
        # [D2] 按規則單的運算順序遞推，保留信號前根的 EMA 供核對。
        previous = None
        for close in closes:
            previous = self.ema_value
            self.ema_value = previous + self.ema_alpha * (float(close) - previous)
        return previous

    def advance_atr(self, ranges):
        # [D3] 以原值執行 Wilder 遞推。
        period = self.params["atr_period"]
        previous = None
        for tr in ranges:
            previous = self.atr_value
            self.atr_value = (previous * (period - 1) + float(tr)) / period
        return previous

    def on_bar(self, ctx):
        p = self.params
        position = ctx.position  # [E3]
        initializing = self.last_close_time is None
        # [D1] [F3] 空倉時保留一根額外前窗供前根快照，持倉時只取遞推所需的根數。
        if initializing:
            need = self.initial_window_size
        else:
            need = self.entry_window_size if position is None else 2
        bars = ctx.bars("H4", need)
        if bars.empty or (initializing and len(bars) < need):
            return None
        close_times = bars["close_time"].to_numpy()
        if not initializing:
            if close_times[-1] <= self.last_close_time:
                return None
            # [D2] [D3] 短窗口全是新根時，取回規則所列的回看窗口以承接遞推。
            if close_times[0] > self.last_close_time:
                bars = ctx.bars("H4", self.initial_window_size)
                close_times = bars["close_time"].to_numpy()

        # [D1] OHLC 先轉為數組，再計算未取整的中間價。
        high_px = midpoint(bars, "bid_high", "ask_high")
        low_px = midpoint(bars, "bid_low", "ask_low")
        close_px = midpoint(bars, "bid_close", "ask_close")

        if initializing:
            # [F3] 記錄實際初始化窗口的邊界，供重放同一起點。
            self.initial_window_first_close_time = str(close_times[0])
            self.initial_window_last_close_time = str(close_times[-1])
            # [D2] 首個完整窗口最早一段收盤價的算術平均值。
            ema_period = p["ema_period"]
            self.ema_value = float(close_px[:ema_period].mean())
            ema_closes = close_px[ema_period:]
            # [D3] 去掉窗口首根的 high-low，從首個帶前收盤的 TR 起取均值。
            atr_period = p["atr_period"]
            ranges = true_range(high_px, low_px, close_px)[1:]
            self.atr_value = float(ranges[:atr_period].mean())
            atr_ranges = ranges[atr_period:]
            first_new = len(close_px) - 1
        else:
            # [D2] [D3] 只遞推上次判定之後新收盤的 H4，跨休市保留狀態。
            first_new = int(close_times.searchsorted(self.last_close_time, side="right"))
            ema_closes = close_px[first_new:]
            atr_ranges = true_range(high_px[first_new:], low_px[first_new:], ema_closes)
            # 最早新根的前收盤來自上次判定，跨休市亦沿用此值。
            atr_ranges[0] = max(
                atr_ranges[0],
                abs(high_px[first_new] - self.last_close),
                abs(low_px[first_new] - self.last_close),
            )

        ema_prev = self.advance_ema(ema_closes)  # [D2]
        atr_prev = self.advance_atr(atr_ranges)  # [D3]
        self.last_close = float(close_px[-1])
        self.last_close_time = close_times[-1]
        r = ctx.round_price

        # [E3] [X1] 持倉期間依止損管理，止盈由開倉指令留空。
        if position is not None:
            # [D4] 極值公式納入成交時刻之後、新收盤的 H4 原始收盤價。
            new_closes = close_px[first_new:]
            eligible_closes = new_closes[
                close_times[first_new:] > position.entry_time
            ]
            distance = p["stop_atr_multiple"] * self.signal_atr
            if position.direction == "long":
                if len(eligible_closes):
                    self.extreme_close = max(
                        self.extreme_close, float(eligible_closes.max())
                    )
                # [S3] [S4] 原值計算候選與新止損，取整後嚴格上移才提交。
                candidate = self.extreme_close - distance
                new_stop = max(candidate, position.stop)
                if r(new_stop) > r(position.stop):
                    return Modify(stop=new_stop)
            else:
                if len(eligible_closes):
                    self.extreme_close = min(
                        self.extreme_close, float(eligible_closes.min())
                    )
                # [S4] 空單使用最低收盤價，取整後嚴格下移才提交。
                candidate = self.extreme_close + distance
                new_stop = min(candidate, position.stop)
                if r(new_stop) < r(position.stop):
                    return Modify(stop=new_stop)
            return None

        # [D4] [E3] 空倉時清理上一筆持倉的記錄，新入場重新初始化。
        self.signal_close = None
        self.signal_atr = None
        self.extreme_close = None

        # [E1] [E2] 突破窗口排除信號根，極值公式保留原值。
        breakout_period = p["breakout_period"]
        window_start = -self.entry_window_size
        upper, lower = donchian(
            high_px[window_start:-1], low_px[window_start:-1], breakout_period
        )
        breakout_high = float(upper[-1])
        breakout_low = float(lower[-1])
        current_close = self.last_close
        current_close_r = r(current_close)
        breakout_high_r = r(breakout_high)
        breakout_low_r = r(breakout_low)
        long_breakout = current_close_r > breakout_high_r  # [E1]
        short_breakout = current_close_r < breakout_low_r  # [E2]

        # [F1] 信號收盤價與同根遞推 EMA 取整後嚴格比較。
        ema_r = r(self.ema_value)
        long_trend = current_close_r > ema_r
        short_trend = current_close_r < ema_r

        # [F2] 實體和 ATR 倍數門檻各自取整後嚴格比較。
        open_px = midpoint(bars, "bid_open", "ask_open")
        body = abs(current_close - float(open_px[-1]))
        body_atr_threshold = p["body_atr_multiple"] * self.atr_value
        body_r = r(body)
        body_atr_threshold_r = r(body_atr_threshold)
        if body_r <= body_atr_threshold_r:
            return None

        # [E3] [F3] 當次新收盤信號組合決定方向。
        if long_breakout and long_trend:
            direction = "long"
            # [S1] 多單初始止損提交未取整的公式結果。
            initial_stop = current_close - p["stop_atr_multiple"] * self.atr_value
        elif short_breakout and short_trend:
            direction = "short"
            # [S2] 空單初始止損提交未取整的公式結果。
            initial_stop = current_close + p["stop_atr_multiple"] * self.atr_value
        else:
            return None

        # [D1] [D2] [D3] [E1] [E2] [F1] [F2] 核對快照只記錄。
        # 首個 EMA 初始化點之前的 EMA 尚無定義，前根快照以 None 表示。
        breakout_high_prev = float(upper[-2])
        breakout_low_prev = float(lower[-2])
        body_prev = abs(float(close_px[-2]) - float(open_px[-2]))
        body_atr_threshold_prev = (
            None if atr_prev is None else p["body_atr_multiple"] * atr_prev
        )
        snapshot = {
            "ema_seed": "sma_of_first_closes_in_initial_window",
            "atr_seed": "sma_of_first_true_ranges_with_previous_close",
            "atr_smoothing": "wilder",
            "initial_window_first_close_time": self.initial_window_first_close_time,
            "initial_window_last_close_time": self.initial_window_last_close_time,
        }
        for name, value, previous in (
            ("close", current_close, float(close_px[-2])),
            ("open_px", float(open_px[-1]), float(open_px[-2])),
            ("high", float(high_px[-1]), float(high_px[-2])),
            ("low", float(low_px[-1]), float(low_px[-2])),
            ("ema", self.ema_value, ema_prev),
            ("atr", self.atr_value, atr_prev),
            ("breakout_high", breakout_high, breakout_high_prev),
            ("breakout_low", breakout_low, breakout_low_prev),
            ("body", body, body_prev),
            ("body_atr_threshold", body_atr_threshold, body_atr_threshold_prev),
        ):
            snapshot[name] = value
            snapshot[f"{name}_r"] = r(value)
            snapshot[f"{name}_prev"] = previous
            snapshot[f"{name}_prev_r"] = None if previous is None else r(previous)

        # [D4] 每筆以對應信號收盤價及信號 ATR 獨立初始化。
        self.signal_close = current_close
        self.signal_atr = self.atr_value
        self.extreme_close = self.signal_close
        # [E3] [P1] [X1] 當次市價開倉、固定倉位比例，止盈留空。
        return Open(
            direction,
            stop=initial_stop,
            target=None,
            size_factor=p["size_factor"],
            indicators=snapshot,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
