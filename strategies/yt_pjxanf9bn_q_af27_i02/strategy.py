"""依本目錄規則單實現 H1 EMA 穿越後緊鄰次根確認策略。"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "ema_period": 20,
    "atr_period": 14,
    "atr_multiple": 1,
    "stop_buffer": 5,
    "reward_risk": 1,
    "risk_percent": 1,
    "size_factor": 1,
}

# [S2] 基本信息指定 EURUSD 每點對應的固定價格。
POINT_SIZE = float("0.0001")


class Strategy:
    title = "20 EMA 穿越後緊鄰次根收盤突破極值策略（1∶1 變體）"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            p[name] = default

        self.params = p
        # [D1] [F3] 所需數據表的最小初始化窗口。
        self.window_size = max(p["ema_period"], p["atr_period"] + 1) + 2
        # [D4] 遞推係數及未取整的 EMA 狀態。
        self.ema_alpha = 2 / (p["ema_period"] + 1)
        self.ema = None
        self.ema_prev = None
        self.ema_prev_prev = None
        # [D5] 未取整的 Wilder ATR 及上一根 ATR。
        self.atr = None
        self.atr_prev = None
        # [D2] [D4] [D5] 跨判定保存最新已處理 K 線與收盤價。
        self.last_close_time = None
        self.last_mid_close = None

    def on_bar(self, ctx):
        p = self.params
        # [D2] 固定 H1，B、A、Z 按平台交出的已收盤 K 線順序定位。
        bars = ctx.bars("H1", self.window_size)
        if len(bars) < self.window_size:  # [F3]
            return None

        # [D3] 先轉數組，再以買賣報價算術平均取得原始中間價。
        bid_open = bars["bid_open"].to_numpy()
        ask_open = bars["ask_open"].to_numpy()
        bid_high = bars["bid_high"].to_numpy()
        ask_high = bars["ask_high"].to_numpy()
        bid_low = bars["bid_low"].to_numpy()
        ask_low = bars["ask_low"].to_numpy()
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        close_times = bars["close_time"].to_numpy()
        mid_open = (bid_open + ask_open) / 2
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_close = (bid_close + ask_close) / 2

        if self.last_close_time is None:
            # [D1] [D4] 首次滿足 F3 時從窗口最早的 EMA 樣本取種子。
            ema_period = p["ema_period"]
            ema_values = [float(mid_close[:ema_period].mean())]
            for close_px in mid_close[ema_period:]:
                ema_values.append(
                    self.ema_alpha * float(close_px)
                    + (1 - self.ema_alpha) * ema_values[-1]
                )
            self.ema_prev_prev, self.ema_prev, self.ema = ema_values[-2 - 1:]

            # [D1] [D5] 從窗口第二根計算 TR，以最早的 ATR 樣本取種子。
            true_ranges = np.maximum(
                mid_high[1:] - mid_low[1:],
                np.maximum(
                    np.abs(mid_high[1:] - mid_close[:-1]),
                    np.abs(mid_low[1:] - mid_close[:-1]),
                ),
            )
            atr_period = p["atr_period"]
            self.atr = float(true_ranges[:atr_period].mean())
            for true_range in true_ranges[atr_period:]:
                self.atr_prev = self.atr
                self.atr = (
                    (atr_period - 1) * self.atr + float(true_range)
                ) / atr_period
            self.last_mid_close = float(mid_close[-1])
        else:
            # [D2] [D4] [D5] 每次只處理上次之後新收盤的 K 線。
            start = int(close_times.searchsorted(self.last_close_time, side="right"))
            if start == len(close_times):
                return None
            for index in range(start, len(close_times)):
                close_px = float(mid_close[index])
                high_px = float(mid_high[index])
                low_px = float(mid_low[index])
                true_range = max(
                    high_px - low_px,
                    abs(high_px - self.last_mid_close),
                    abs(low_px - self.last_mid_close),
                )
                self.ema_prev_prev = self.ema_prev
                self.ema_prev = self.ema
                self.ema = (
                    self.ema_alpha * close_px
                    + (1 - self.ema_alpha) * self.ema
                )
                self.atr_prev = self.atr
                self.atr = (
                    (p["atr_period"] - 1) * self.atr + true_range
                ) / p["atr_period"]
                self.last_mid_close = close_px
        self.last_close_time = close_times[-1]

        # [F3] 初始化完成的同一次判定即可使用 Z、A 的 EMA 與 B 的 ATR。
        if not all(
            math.isfinite(value)
            for value in (self.ema_prev_prev, self.ema_prev, self.atr)
        ):
            return None

        # [E3] [S2] [X2] 先更新指標，再檢查空倉及無掛單資格。
        # 已持有的倉位沿用初始止損止盈，由引擎觸發整筆出場。
        if ctx.position is not None or ctx.order is not None:
            return None

        # [D2] [F1] 每次只使用當次緊鄰的 Z、A、B，信號於本次判定到期。
        z_close = float(mid_close[-2 - 1])
        a_open = float(mid_open[-2])
        a_close = float(mid_close[-2])
        a_high = float(mid_high[-2])
        a_low = float(mid_low[-2])
        b_open = float(mid_open[-1])
        b_close = float(mid_close[-1])

        # [D3] [D6] 所有信號價格及 EMA 均先按平台契約取整。
        z_close_r = ctx.round_price(z_close)
        z_ema_r = ctx.round_price(self.ema_prev_prev)
        a_open_r = ctx.round_price(a_open)
        a_close_r = ctx.round_price(a_close)
        a_high_r = ctx.round_price(a_high)
        a_low_r = ctx.round_price(a_low)
        a_ema_r = ctx.round_price(self.ema_prev)
        b_open_r = ctx.round_price(b_open)
        b_close_r = ctx.round_price(b_close)

        # [D6] 穿越兩端均須嚴格位於 EMA 的異側。
        cross_up = z_close_r < z_ema_r and a_close_r > a_ema_r
        cross_down = z_close_r > z_ema_r and a_close_r < a_ema_r
        # [E1] [D3] A、B 均為陽線，B 收盤嚴格突破 A 完整最高價。
        long_signal = (
            cross_up
            and a_close_r > a_open_r
            and b_close_r > b_open_r
            and b_close_r > a_high_r
        )
        # [E2] [D3] A、B 均為陰線，B 收盤嚴格跌破 A 完整最低價。
        short_signal = (
            cross_down
            and a_close_r < a_open_r
            and b_close_r < b_open_r
            and b_close_r < a_low_r
        )
        # [F1] [F2] 全天每次 H1 收盤均有資格，當次未確認即到期。
        if not (long_signal or short_signal):
            return None

        # [D7] 保留 B 同方向入場報價收盤的原值。
        if long_signal:
            direction = "long"
            direction_sign = 1
            reference = float(ask_close[-1])
        else:
            direction = "short"
            direction_sign = -1
            reference = float(bid_close[-1])

        # [S1] [S2] ATR_B 加固定點數，初始止損保留原值。
        risk_distance = p["atr_multiple"] * self.atr + p["stop_buffer"] * POINT_SIZE
        stop = reference - direction_sign * risk_distance
        # [X1] [X2] 固定風險回報倍數，初始止盈保留原值。
        target = reference + direction_sign * p["reward_risk"] * risk_distance

        # [D3] [D6] [E1] [E2] 快照記錄實際比較值，僅供成交核對。
        snapshot = {
            "mid_open": b_open,
            "mid_open_r": b_open_r,
            "mid_open_prev": a_open,
            "mid_open_prev_r": a_open_r,
            "mid_close": b_close,
            "mid_close_r": b_close_r,
            "mid_close_prev": a_close,
            "mid_close_prev_r": a_close_r,
            "mid_close_prev_prev": z_close,
            "mid_close_prev_prev_r": z_close_r,
            "mid_high": float(mid_high[-1]),
            "mid_high_r": ctx.round_price(float(mid_high[-1])),
            "mid_high_prev": a_high,
            "mid_high_prev_r": a_high_r,
            "mid_low": float(mid_low[-1]),
            "mid_low_r": ctx.round_price(float(mid_low[-1])),
            "mid_low_prev": a_low,
            "mid_low_prev_r": a_low_r,
            "ema": self.ema,
            "ema_r": ctx.round_price(self.ema),
            "ema_prev": self.ema_prev,
            "ema_prev_r": a_ema_r,
            "ema_prev_prev": self.ema_prev_prev,
            "ema_prev_prev_r": z_ema_r,
            "atr": self.atr,
            "atr_r": ctx.round_price(self.atr),
            "atr_prev": self.atr_prev,
            "atr_prev_r": ctx.round_price(self.atr_prev),
            "reference": reference,
            "risk_distance": risk_distance,
            "stop": stop,
            "target": target,
        }

        # [P1] [P2] 回測基礎倉位須設定為 risk_percent% 權益風險。
        # [E3] 市價指令提供基礎倉位比例及固定的絕對止損止盈。
        return Open(
            direction=direction,
            stop=stop,
            target=target,
            indicators=snapshot,
            size_factor=p["size_factor"],
        )
