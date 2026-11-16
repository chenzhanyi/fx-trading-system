"""EURUSD H1 EMA 穿越次根收盤確認，規則編號對應同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "ema_period": 20,
    "atr_period": 14,
    "atr_multiplier": 1,
    "stop_buffer": 5,
    "reward_ratio": 1.4,
    "risk_percent": 1,
    "size_factor": 1,
}

# [S1] 基本信息中的每點價格，以十進位文字保留該固定規格。
POINT_PRICE = float("0.0001")


class Strategy:
    title = "EURUSD H1 EMA 穿越次根收盤確認策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數 {sorted(unknown)}")
        settings = {**DEFAULTS, **params}
        # [D3] [S1] [X1] [P2] 參數表的所有參數均固定。
        for name, default in DEFAULTS.items():
            value = settings[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            if isinstance(default, int):
                settings[name] = int(value)
            else:
                settings[name] = float(value)

        self.params = settings
        # [D3] [F1] 所需數據表的最小回看根數。
        self.lookback = max(settings["ema_period"] + 2, settings["atr_period"] + 1)
        # [D4] EMA 平滑係數。
        self.ema_alpha = 2 / (settings["ema_period"] + 1)
        # [D6] 每次回測從這些初值開始，持倉期間亦持續遞推。
        self.last_close_time = None
        self.n_seen = 0
        self.ema_seed_sum = 0.0
        self.ema_value = math.nan
        self.tr_count = 0
        self.atr_seed_sum = 0.0
        self.atr_value = math.nan
        self.previous_close = None
        self.recent_bars = []

    def on_bar(self, ctx):
        # [D1] 基本信息指定 EURUSD 與唯一判定週期 H1。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            raise ValueError("本策略限定 EURUSD H1")
        settings = self.params
        # [D1] [D6] 第一次非空切片的最早一根為初始化起點。
        bars = ctx.bars("H1", self.lookback)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        first_new = 0
        if self.last_close_time is not None:
            first_new = int(close_times.searchsorted(self.last_close_time, side="right"))
        # [D6] [E5] 每根已收盤 H1 僅處理、判定一次。
        if first_new == len(close_times):
            return None

        # [D2] 先轉 NumPy，再以買賣對應欄位的平均建立中間價 OHLC。
        (
            bid_open_px, ask_open_px, bid_high, ask_high,
            bid_low, ask_low, bid_close, ask_close,
        ) = bars[
            [
                "bid_open", "ask_open", "bid_high", "ask_high",
                "bid_low", "ask_low", "bid_close", "ask_close",
            ]
        ].to_numpy(dtype=float).T
        mid_open = (bid_open_px + ask_open_px) / 2
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_close = (bid_close + ask_close) / 2

        # [D6] 僅推進這次取得的新收盤資料，沿用同一序列的初始化進度。
        for index in range(first_new, len(close_times)):
            close_value = float(mid_close[index])
            high_value = float(mid_high[index])
            low_value = float(mid_low[index])
            self.n_seen += 1

            # [D4] 前 ema_period 根收盤的算術平均作種子，其後原值遞推。
            if self.n_seen <= settings["ema_period"]:
                self.ema_seed_sum += close_value
                if self.n_seen == settings["ema_period"]:
                    self.ema_value = self.ema_seed_sum / settings["ema_period"]
            else:
                self.ema_value = (
                    self.ema_alpha * close_value
                    + (1 - self.ema_alpha) * self.ema_value
                )

            # [D5] 從第二根起計算 TR，前 atr_period 個 TR 平均後作 Wilder 遞推。
            if self.previous_close is not None:
                true_range = float(
                    np.maximum(
                        high_value - low_value,
                        np.maximum(
                            abs(high_value - self.previous_close),
                            abs(low_value - self.previous_close),
                        ),
                    )
                )
                self.tr_count += 1
                if self.tr_count <= settings["atr_period"]:
                    self.atr_seed_sum += true_range
                    if self.tr_count == settings["atr_period"]:
                        self.atr_value = self.atr_seed_sum / settings["atr_period"]
                else:
                    self.atr_value = (
                        self.atr_value * (settings["atr_period"] - 1) + true_range
                    ) / settings["atr_period"]

            # [D1] [D6] 保存最近連續三根的原值與各自對應的指標值。
            self.recent_bars.append(
                {
                    "open_px": float(mid_open[index]),
                    "high": high_value,
                    "low": low_value,
                    "close": close_value,
                    "ema": self.ema_value,
                    "atr": self.atr_value,
                    "bid_close": float(bid_close[index]),
                    "ask_close": float(ask_close[index]),
                }
            )
            if len(self.recent_bars) > 2 + 1:
                self.recent_bars.pop(0)
            self.previous_close = close_value
            self.last_close_time = close_times[index]

        # [F1] 累計處理根數達到初始化門檻。
        if self.n_seen < self.lookback:
            return None
        # [F2] 入場限空倉且掛單為零，當次信號隨判定結束失效。
        # [X3] 已提交的固定止損、止盈由引擎維持至出場。
        if ctx.position is not None or ctx.order is not None:
            return None
        # [F3] UTC 全天每根可交易 H1 收盤均可評估，跨日沿用同一狀態。
        # [D1] [E5] 本次只評估剛收盤 C 及其緊鄰前根 B、A。
        a, b, c = self.recent_bars
        # [F1] 兩方向共用的必要 OHLC、A/B EMA 與 C ATR 須有限。
        required_values = (
            a["close"], a["ema"],
            b["open_px"], b["close"], b["ema"],
            c["open_px"], c["close"], c["atr"],
        )
        if not all(math.isfinite(value) for value in required_values):
            return None

        # [D2] 所有價格及 EMA 比較均使用平台取整後的值。
        rounding = ctx.round_price
        a_close_r = rounding(a["close"])
        a_ema_r = rounding(a["ema"])
        b_open_r = rounding(b["open_px"])
        b_close_r = rounding(b["close"])
        b_ema_r = rounding(b["ema"])
        c_open_r = rounding(c["open_px"])
        c_close_r = rounding(c["close"])

        # [D7] A 包含等於，B 嚴格穿越。
        long_cross = a_close_r <= a_ema_r and b_close_r > b_ema_r
        short_cross = a_close_r >= a_ema_r and b_close_r < b_ema_r
        # [E1] B 陽線且做多穿越。
        # [E2] C 陽線，最高價突破於下方判定。
        if long_cross and b_close_r > b_open_r and c_close_r > c_open_r:
            # [F1] [S2] 做多所需 B 最高價及 C 賣價收盤須有限。
            level = b["high"]
            reference = c["ask_close"]
            if not math.isfinite(level) or not math.isfinite(reference):
                return None
            level_r = rounding(level)
            # [E2] C 收盤嚴格高於含上影線的 B 最高價。
            if not c_close_r > level_r:
                return None
            direction = "long"
            direction_sign = 1
            level_key = "high_prev"
        # [E3] B 陰線且做空穿越。
        # [E4] C 陰線，最低價突破於下方判定。
        elif short_cross and b_close_r < b_open_r and c_close_r < c_open_r:
            # [F1] [S2] 做空所需 B 最低價及 C 買價收盤須有限。
            level = b["low"]
            reference = c["bid_close"]
            if not math.isfinite(level) or not math.isfinite(reference):
                return None
            level_r = rounding(level)
            # [E4] C 收盤嚴格低於含下影線的 B 最低價。
            if not c_close_r < level_r:
                return None
            direction = "short"
            direction_sign = -1
            level_key = "low_prev"
        else:
            return None

        # [S1] 止損距離為 ATR 倍數加固定點數。
        # [S2] 使用 C 的 ATR 與可成交側收盤原值計算止損。
        distance = (
            settings["atr_multiplier"] * c["atr"]
            + settings["stop_buffer"] * POINT_PRICE
        )
        stop = reference - direction_sign * distance
        # [X1] 止盈距離為初始止損距離的固定倍數。
        # [X2] 使用同一入場價格基準計算止盈，提交原值。
        target = reference + direction_sign * settings["reward_ratio"] * distance

        # [D2] [D7] [E1] [E2] [E3] [E4] 快照記錄全部實際比較的原值與取整值。
        snapshot = {
            "close": c["close"], "close_r": c_close_r,
            "open_px": c["open_px"], "open_px_r": c_open_r,
            "close_prev": b["close"], "close_prev_r": b_close_r,
            "open_px_prev": b["open_px"], "open_px_prev_r": b_open_r,
            "ema_prev": b["ema"], "ema_prev_r": b_ema_r,
            "close_prev2": a["close"], "close_prev2_r": a_close_r,
            "ema_prev2": a["ema"], "ema_prev2_r": a_ema_r,
            "ema": c["ema"], "ema_r": rounding(c["ema"]),
            "atr": c["atr"], "atr_r": rounding(c["atr"]),
            "atr_prev": b["atr"], "atr_prev_r": rounding(b["atr"]),
            "entry_reference": reference,
            "stop_distance": distance,
            "stop": stop,
            "target": target,
            "risk_percent": settings["risk_percent"],
            "size_factor": settings["size_factor"],
        }
        snapshot[level_key] = level
        snapshot[f"{level_key}_r"] = level_r
        # [P1] 基礎倉位由回測的權益風險百分比設定提供。
        # [P2] 回測基礎風險須設為 risk_percent%，兩方向使用同一 size_factor。
        # [E5] [S2] [X2] [X3] 在 C 收盤提交市價開倉及持續有效的固定出場價格。
        return Open(
            direction=direction,
            stop=stop,
            target=target,
            indicators=snapshot,
            size_factor=settings["size_factor"],
        )
