"""EURUSD D1 均線方向基線；交易規則以編號註明。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "long_period": 200,
    "short_period": 50,
    "slope_lookback": 20,
    "atr_period": 20,
    "atr_multiple": 2.0,
    "risk_fraction": 0.01,
    "size_factor": 1,
}

# 參數表的邊界：長線 150–250，短線 30–70，ATR 倍數 1.5–3。
RANGES = {
    "long_period": (
        DEFAULTS["long_period"] - DEFAULTS["short_period"],
        DEFAULTS["long_period"] + DEFAULTS["short_period"],
    ),
    "short_period": (
        DEFAULTS["short_period"] - DEFAULTS["slope_lookback"],
        DEFAULTS["short_period"] + DEFAULTS["slope_lookback"],
    ),
    "slope_lookback": (DEFAULTS["slope_lookback"], DEFAULTS["slope_lookback"]),
    "atr_period": (DEFAULTS["atr_period"], DEFAULTS["atr_period"]),
    "atr_multiple": ((1 + 2) / 2, 1 + 2),
    "risk_fraction": (DEFAULTS["risk_fraction"], DEFAULTS["risk_fraction"]),
    "size_factor": (DEFAULTS["size_factor"], DEFAULTS["size_factor"]),
}


class Strategy:
    title = "EURUSD D1 均線方向基線"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"doc_6497_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = p[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")
            if not math.isfinite(value):
                raise ValueError(f"{name} 必須是有限數值")
            if isinstance(DEFAULTS[name], int):
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                value = int(value)
            else:
                value = float(value)
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper}，含兩端")
            p[name] = value

        self.params = p
        # [F3] 完整新倉窗口；出場另以短線窗口判斷。
        self.entry_need = max(
            p["long_period"] + p["slope_lookback"],
            p["short_period"] + 1,
            p["atr_period"] + 1,
        )
        self.exit_need = p["short_period"] + 1
        # [D3] [D4] 有界環形緩衝區及滾動和，只保存已看過的數據。
        self.close_values = np.zeros(max(p["long_period"], p["short_period"]))
        self.long_values = np.zeros(p["slope_lookback"] + 1)
        self.true_ranges = np.zeros(p["atr_period"])
        self.close_cursor = 0
        self.long_cursor = 0
        self.atr_cursor = 0
        self.short_sum = 0.0
        self.long_sum = 0.0
        self.atr_sum = 0.0
        self.seen_bars = 0
        self.last_close_time = None
        self.close_value = None
        self.close_prev = None
        self.short_value = None
        self.short_prev = None
        self.long_value = None
        self.long_prev = None
        self.long_slope = None
        self.atr_value = None

    def advance(self, close_time, close_px, high_px, low_px):
        """每根新收盤 D1 僅推進一次，不重新掃描指標窗口。"""
        p = self.params
        capacity = len(self.close_values)

        # [D3] 兩條 SMA 均包含本根，減去剛離開各自窗口的收盤價。
        if self.seen_bars >= p["short_period"]:
            index = (self.close_cursor - p["short_period"]) % capacity
            self.short_sum -= self.close_values[index]
        self.short_sum += close_px
        if self.seen_bars >= p["long_period"]:
            index = (self.close_cursor - p["long_period"]) % capacity
            self.long_sum -= self.close_values[index]
        self.long_sum += close_px

        # [D4] 真實波幅以原始中間高低價及前收盤計算，作算術平均。
        # 首根沒有前收盤，不產生真實波幅；完整 ATR 需額外一根收盤。
        if self.seen_bars > 0:
            true_range = max(
                high_px - low_px,
                abs(high_px - self.close_value),
                abs(low_px - self.close_value),
            )
            self.atr_sum += true_range - self.true_ranges[self.atr_cursor]
            self.true_ranges[self.atr_cursor] = true_range
            self.atr_cursor = (self.atr_cursor + 1) % p["atr_period"]

        self.close_prev = self.close_value
        self.close_value = close_px
        self.short_prev = self.short_value
        self.long_prev = self.long_value
        self.seen_bars += 1

        # [D3] 保留前一根短 SMA，及相隔指定根數的歷史長 SMA。
        if self.seen_bars >= p["short_period"]:
            self.short_value = float(self.short_sum / p["short_period"])
        if self.seen_bars >= p["long_period"]:
            self.long_value = float(self.long_sum / p["long_period"])
            self.long_values[self.long_cursor] = self.long_value
            if self.seen_bars >= p["long_period"] + p["slope_lookback"]:
                index = (self.long_cursor - p["slope_lookback"]) % len(self.long_values)
                self.long_slope = float(self.long_values[index])
            self.long_cursor = (self.long_cursor + 1) % len(self.long_values)
        if self.seen_bars >= p["atr_period"] + 1:  # [D4]
            self.atr_value = float(self.atr_sum / p["atr_period"])

        self.close_values[self.close_cursor] = close_px
        self.close_cursor = (self.close_cursor + 1) % capacity
        self.last_close_time = close_time

    def on_bar(self, ctx):
        # [D1] 判定週期固定為 D1，不宣告可切換的調優週期。
        if ctx.timeframe != "D1":
            raise ValueError("doc_6497_i01 只接受 D1 判定週期")

        # [D1] [F3] 首次只取完整所需窗口；其後每次 D1 判定取新收盤的一根。
        count = self.entry_need if self.last_close_time is None else 1
        bars = ctx.bars("D1", count)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        if self.last_close_time is not None and close_times[-1] <= self.last_close_time:
            return None

        # [D2] [D6] 使用平台 D1 邊界；逐欄先轉數組，再算中間價。
        close_px = (bars["bid_close"].to_numpy() + bars["ask_close"].to_numpy()) / 2
        high_px = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        low_px = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        for index in range(len(close_times)):
            self.advance(
                close_times[index], float(close_px[index]),
                float(high_px[index]), float(low_px[index]),
            )

        # [F3] 穿越出場只需短線窗口，不受新倉完整窗口門檻限制。
        if self.seen_bars < self.exit_need:
            return None

        # [D5] 各比較量先沿用平台算法取整；前根含相等，本根嚴格穿越。
        close_r = ctx.round_price(self.close_value)
        close_prev_r = ctx.round_price(self.close_prev)
        short_r = ctx.round_price(self.short_value)
        short_prev_r = ctx.round_price(self.short_prev)
        cross_up = close_prev_r <= short_prev_r and close_r > short_r
        cross_down = close_prev_r >= short_prev_r and close_r < short_r

        # 判定快照僅記錄；交易判斷直接使用上面的取整值。
        snapshot = {
            "close": self.close_value,
            "close_r": close_r,
            "close_prev": self.close_prev,
            "close_prev_r": close_prev_r,
            "short": self.short_value,
            "short_r": short_r,
            "short_prev": self.short_prev,
            "short_prev_r": short_prev_r,
        }

        position = ctx.position
        if position is not None:
            if position.direction == "long" and cross_down:  # [X1]
                return Close("收盤下穿短 SMA", indicators=snapshot, fraction=1)
            if position.direction == "short" and cross_up:  # [X2]
                return Close("收盤上穿短 SMA", indicators=snapshot, fraction=1)
            # [S3] 不修改初始止損。[X3] 盤中觸價止損由引擎執行。
            return None

        # [E1] [E2] 僅空倉判定新倉，且必須有相應穿越。
        if not (cross_up or cross_down):
            return None
        if self.seen_bars < self.entry_need:  # [F3]
            return None

        # [F1] [F2] 價位及長 SMA 方向均使用嚴格比較，不含相等。
        long_r = ctx.round_price(self.long_value)
        long_slope_r = ctx.round_price(self.long_slope)
        allow_long = close_r > long_r and long_r > long_slope_r
        allow_short = close_r < long_r and long_r < long_slope_r

        snapshot.update({
            "long": self.long_value,
            "long_r": long_r,
            "long_prev": self.long_prev,
            "long_prev_r": ctx.round_price(self.long_prev),
            "long_slope": self.long_slope,
            "long_slope_r": long_slope_r,
            "slope_lookback": self.params["slope_lookback"],
            "bars_seen": self.seen_bars,
            "entry_need": self.entry_need,
            "atr": self.atr_value,
        })
        distance = self.params["atr_multiple"] * self.atr_value
        # [P1] 回測設定須採每筆權益風險 risk_fraction；協議由引擎算基礎倉位。
        # [P2] 每個開倉信號均完整使用固定的 size_factor。
        # [X3] 不設固定止盈；止損原值直接提交，不先取整。
        if cross_up and allow_long:  # [E1] [F1] [F3]
            stop = self.close_value - distance  # [S1]
            snapshot["stop"] = stop
            return Open(
                "long", stop=stop, target=None, indicators=snapshot,
                size_factor=self.params["size_factor"],
            )
        if cross_down and allow_short:  # [E2] [F2] [F3]
            stop = self.close_value + distance  # [S2]
            snapshot["stop"] = stop
            return Open(
                "short", stop=stop, target=None, indicators=snapshot,
                size_factor=self.params["size_factor"],
            )
        return None
