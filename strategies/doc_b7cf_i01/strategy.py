"""H4 通道突破與 ATR 追蹤止損，依規則單編號實現。"""

import numpy as np

from fx.backtest.strategy import Modify, Open


DEFAULTS = {
    "ema_period": 100,
    "breakout_period": 20,
    "atr_period": 14,
    "body_atr_multiple": 1,
    "stop_atr_multiple": 2,
    "size_factor": 1,
}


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
        self.last_close_time = None
        self.last_close = None
        self.ema_value = None
        self.atr_value = None
        self.signal_close = None
        self.signal_atr = None
        self.extreme_close = None

    def on_bar(self, ctx):
        p = self.params
        # [D1] [F3] 固定使用 H4，回看根數依規則單的初始化窗口。
        need = max(
            p["ema_period"],
            p["breakout_period"] + 1,
            p["atr_period"] + 1,
        )
        bars = ctx.bars("H4", need)
        if len(bars) < need:
            return None
        close_times = bars["close_time"].to_numpy()
        if (
            self.last_close_time is not None
            and close_times[-1] <= self.last_close_time
        ):
            return None

        # [D1] OHLC 先轉為數組，再計算未取整的中間價。
        open_px = (bars["bid_open"].to_numpy() + bars["ask_open"].to_numpy()) / 2
        high_px = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        low_px = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        close_px = (bars["bid_close"].to_numpy() + bars["ask_close"].to_numpy()) / 2
        ema_period = p["ema_period"]
        atr_period = p["atr_period"]
        alpha = 2 / (ema_period + 1)

        if self.last_close_time is None:
            # [D2] [F3] 首個完整窗口的最早一段收盤價均值初始化 EMA。
            self.ema_value = float(close_px[:ema_period].mean())
            ema_prev = None
            for index in range(ema_period, len(close_px)):
                ema_prev = self.ema_value
                self.ema_value += alpha * (float(close_px[index]) - self.ema_value)

            # [D3] [F3] TR 從窗口第二根開始，首段均值後以 Wilder 遞推。
            true_ranges = np.maximum(
                high_px[1:] - low_px[1:],
                np.maximum(
                    np.abs(high_px[1:] - close_px[:-1]),
                    np.abs(low_px[1:] - close_px[:-1]),
                ),
            )
            self.atr_value = float(true_ranges[:atr_period].mean())
            atr_prev = None
            for index in range(atr_period, len(true_ranges)):
                atr_prev = self.atr_value
                self.atr_value = (
                    self.atr_value * (atr_period - 1) + float(true_ranges[index])
                ) / atr_period
            first_new = 0
            self.last_close = float(close_px[-1])
        else:
            # [D2] [D3] 只遞推上次判定之後新收盤的 H4，跨休市保留狀態。
            first_new = int(
                np.searchsorted(close_times, self.last_close_time, side="right")
            )
            for index in range(first_new, len(close_px)):
                ema_prev = self.ema_value
                atr_prev = self.atr_value
                current_close = float(close_px[index])
                current_high = float(high_px[index])
                current_low = float(low_px[index])
                self.ema_value += alpha * (current_close - self.ema_value)
                true_range = max(
                    current_high - current_low,
                    abs(current_high - self.last_close),
                    abs(current_low - self.last_close),
                )
                self.atr_value = (
                    self.atr_value * (atr_period - 1) + true_range
                ) / atr_period
                self.last_close = current_close

        self.last_close_time = close_times[-1]
        position = ctx.position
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
        breakout_high = float(high_px[-breakout_period - 1:-1].max())
        breakout_low = float(low_px[-breakout_period - 1:-1].min())
        current_close = float(close_px[-1])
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
        breakout_high_prev = float(high_px[-breakout_period - 2:-2].max())
        breakout_low_prev = float(low_px[-breakout_period - 2:-2].min())
        body_prev = abs(float(close_px[-2]) - float(open_px[-2]))
        body_atr_threshold_prev = (
            None if atr_prev is None else p["body_atr_multiple"] * atr_prev
        )
        snapshot = {}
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
