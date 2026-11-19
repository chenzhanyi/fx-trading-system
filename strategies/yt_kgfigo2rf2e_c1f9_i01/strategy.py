"""按規則單實現日線 MACD 交叉與簡單均線做多策略。"""

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "sma_period": 26,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "stop_loss_pct": 0.28,
    "size_factor": 1,
}


class Strategy:
    title = "日線 MACD 交叉與簡單均線做多策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != expected
            ):
                raise ValueError(f"{name} 為固定參數，只接受 {expected!r}")
            p[name] = int(value) if isinstance(expected, int) else float(value)

        self.params = p
        # [D5] 固定初始化窗口；狀態僅在完整窗口首次可用後建立。
        self.window = max(p["sma_period"], p["macd_slow"] + p["macd_signal"] - 1) + 1
        # [D4] 所有遞推均保留未取整值。
        self.fast_alpha = 2 / (p["macd_fast"] + 1)
        self.slow_alpha = 2 / (p["macd_slow"] + 1)
        self.signal_alpha = 2 / (p["macd_signal"] + 1)
        self.fast_ema = None
        self.slow_ema = None
        self.dif = None
        self.dif_prev = None
        self.signal = None
        self.signal_prev = None
        self.last_close_time = None

    def initialize(self, mid):
        # [D4] 快、慢 EMA 分別以窗口最早的對應期數收盤均值播種。
        # [D5] 本方法只在首次取得完整窗口時執行。
        p = self.params
        self.fast_ema = float(np.mean(mid[:p["macd_fast"]]))
        self.slow_ema = float(np.mean(mid[:p["macd_slow"]]))
        for value in mid[p["macd_fast"]:p["macd_slow"]]:
            self.fast_ema = (
                self.fast_alpha * float(value)
                + (1 - self.fast_alpha) * self.fast_ema
            )

        # [D3] DIF 僅在兩條 EMA 均有值後產生。
        self.dif = self.fast_ema - self.slow_ema
        dif_values = [self.dif]
        for value in mid[p["macd_slow"]:]:
            # [D4] 先將快、慢 EMA 同步推進至同一根日線。
            self.fast_ema = (
                self.fast_alpha * float(value)
                + (1 - self.fast_alpha) * self.fast_ema
            )
            self.slow_ema = (
                self.slow_alpha * float(value)
                + (1 - self.slow_alpha) * self.slow_ema
            )
            self.dif_prev = self.dif
            self.dif = self.fast_ema - self.slow_ema
            dif_values.append(self.dif)

        # [D4] 信號線以最早的指定期數 DIF 均值播種，其後連續遞推。
        self.signal = float(np.mean(dif_values[:p["macd_signal"]]))
        for value in dif_values[p["macd_signal"]:]:
            self.signal_prev = self.signal
            self.signal = (
                self.signal_alpha * value
                + (1 - self.signal_alpha) * self.signal
            )

    def advance(self, value):
        # [D4] [D5] 只推進一根新日線，前值與本值來自同一連續遞推。
        self.dif_prev = self.dif
        self.signal_prev = self.signal
        self.fast_ema = (
            self.fast_alpha * value + (1 - self.fast_alpha) * self.fast_ema
        )
        self.slow_ema = (
            self.slow_alpha * value + (1 - self.slow_alpha) * self.slow_ema
        )
        self.dif = self.fast_ema - self.slow_ema
        self.signal = (
            self.signal_alpha * self.dif + (1 - self.signal_alpha) * self.signal
        )

    def on_bar(self, ctx):
        # [D1] [D5] 僅取平台已收盤 D1，不重切日界，也不切換判定週期。
        bars = ctx.bars("D1", self.window)
        if len(bars) < self.window:
            return None
        close_times = bars["close_time"].to_numpy()
        if self.last_close_time is not None and close_times[-1] <= self.last_close_time:
            return None

        # [D1] 所有指標使用買、賣價收盤的中間價。
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        mid = (bid_close + ask_close) / 2

        # [D5] 首次恰用完整窗口；其後按收盤時間只處理新日線。
        if self.last_close_time is None:
            self.initialize(mid)
        else:
            start = int(np.searchsorted(close_times, self.last_close_time, side="right"))
            for value in mid[start:]:
                self.advance(float(value))
        self.last_close_time = close_times[-1]

        # [D2] [D4] 入場及出場共用同一條收盤簡單均線。
        period = self.params["sma_period"]
        close = float(mid[-1])
        close_prev = float(mid[-2])
        sma = float(np.mean(mid[-period:]))
        sma_prev = float(np.mean(mid[-period - 1:-1]))

        # [D6] 價格及線值分別取整後，才進行交易條件比較。
        close_r = ctx.round_price(close)
        sma_r = ctx.round_price(sma)
        dif_r = ctx.round_price(self.dif)
        dif_prev_r = ctx.round_price(self.dif_prev)
        signal_r = ctx.round_price(self.signal)
        signal_prev_r = ctx.round_price(self.signal_prev)
        # [E1] 前根允許相等，本根必須嚴格上穿。
        up = dif_prev_r <= signal_prev_r and dif_r > signal_r
        # [X1] 前根允許相等，本根必須嚴格下穿。
        down = dif_prev_r >= signal_prev_r and dif_r < signal_r
        # [F1] 均線上方為狀態條件，不另要求價格同根上穿。
        above_sma = close_r > sma_r
        # [X2] 均線下方為狀態條件，不要求前根在均線上方。
        below_sma = close_r < sma_r

        # 核對快照只記錄；本根與前根的原值及取整值不反向參與判斷。
        snapshot = {
            "close": close,
            "close_r": close_r,
            "close_prev": close_prev,
            "close_prev_r": ctx.round_price(close_prev),
            "sma": sma,
            "sma_r": sma_r,
            "sma_prev": sma_prev,
            "sma_prev_r": ctx.round_price(sma_prev),
            "dif": self.dif,
            "dif_r": dif_r,
            "dif_prev": self.dif_prev,
            "dif_prev_r": dif_prev_r,
            "signal": self.signal,
            "signal_r": signal_r,
            "signal_prev": self.signal_prev,
            "signal_prev_r": signal_prev_r,
        }

        # [E2] 持倉中不開倉；[S1] 止損保持初始值，不發修改指令。
        position = ctx.position
        if position is not None:
            # [X1] [X2] [X3] 任一退出條件成立，只發一條市價全平指令。
            if position.direction == "long" and (down or below_sma):
                return Close(
                    reason="MACD 下穿或日線收盤低於 SMA",
                    indicators=snapshot,
                    fraction=1,
                )
            return None

        # [E2] 初始化完成、空倉且沒有掛單，才允許市價開倉。
        if ctx.order is not None:
            return None
        if up and above_sma:
            # [S1] [S2] 止損以信號日未取整賣價收盤一次定價，原值提交。
            reference = float(ask_close[-1])
            stop = reference * (1 - self.params["stop_loss_pct"])
            snapshot["ask_close"] = reference
            snapshot["initial_stop"] = stop
            # [E3] 僅做多；[P1] 使用平台基礎倉位乘以固定比例。
            # [X3] 不設定固定止盈。
            return Open(
                direction="long",
                stop=stop,
                target=None,
                indicators=snapshot,
                size_factor=self.params["size_factor"],
            )
        return None
