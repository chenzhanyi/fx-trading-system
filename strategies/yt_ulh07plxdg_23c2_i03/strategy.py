"""ATR 壓縮與唐奇安外軌突破；只實現同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "channel_period": 20,
    "atr_period": 14,
    "compression_lookback": 500,
    "compression_fraction": 0.15,
    "initial_atr_multiple": 1.0,
    "position_fraction": 1.0,
}


class Strategy:
    title = "ATR 壓縮與唐奇安外軌突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            p[name] = int(value) if isinstance(default, int) else float(value)

        self.params = p
        self.last_close_time = None
        self.last_mid_close = None
        self.atr_value = None
        self.atr_window = []
        self.previous_values = {}
        self.signal_close_time = None

    def snapshot(self, ctx, values, previous):
        """僅記錄比較輸入；回傳的快照不參與交易判斷。"""
        result = {}
        for name, value in values.items():
            value_prev = previous.get(name)
            result[name] = None if value is None else float(value)
            result[f"{name}_r"] = None if value is None else ctx.round_price(value)
            result[f"{name}_prev"] = None if value_prev is None else float(value_prev)
            result[f"{name}_prev_r"] = (
                None if value_prev is None else ctx.round_price(value_prev)
            )
        return result

    def on_bar(self, ctx):
        # [D6] 固定使用平台 D1 分界，沒有時段、跨日或週末重置。
        if ctx.timeframe != "D1":
            raise ValueError("判定週期固定為 D1")
        p = self.params
        channel_period = p["channel_period"]
        atr_period = p["atr_period"]
        lookback = p["compression_lookback"]
        # [F5] 首次必須取得完整預熱窗口；初始化後 ATR 歷史保存在自身狀態。
        warmup_need = max(channel_period + 1, atr_period + lookback + 1)
        # [D3] 後續只取當前及前一根通道快照所需的日線，不再讀整段預熱資料。
        need = warmup_need if self.atr_value is None else channel_period + 2
        # [D1] 僅取已收盤日線。
        bars = ctx.bars("D1", need)
        if len(bars) < need:  # [F5] 不縮短初始化或通道窗口。
            return None

        close_times = bars["close_time"].to_numpy()
        if self.last_close_time is not None and close_times[-1] <= self.last_close_time:
            return None  # [D4] [D6] 同一根日線只遞推、判定一次。

        # [D1] 對應買賣價先各轉數組，再求中間價；不逐行訪問資料框。
        bid_high = bars["bid_high"].to_numpy()
        ask_high = bars["ask_high"].to_numpy()
        bid_low = bars["bid_low"].to_numpy()
        ask_low = bars["ask_low"].to_numpy()
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_close = (bid_close + ask_close) / 2

        # [D4] 僅首次以完整窗口播種 Wilder ATR；最早一根只提供前收盤。
        if self.atr_value is None:
            true_ranges = np.maximum(
                mid_high[1:] - mid_low[1:],
                np.maximum(
                    np.abs(mid_high[1:] - mid_close[:-1]),
                    np.abs(mid_low[1:] - mid_close[:-1]),
                ),
            )
            self.atr_value = float(true_ranges[:atr_period].mean())
            observations = [self.atr_value]
            new_ranges = true_ranges[atr_period:]
        else:
            # [D4] 初始化後只算上次收盤以後的新 TR，不重算已見 ATR。
            start = int(np.searchsorted(close_times, self.last_close_time, side="right"))
            prior_closes = np.empty(len(mid_close) - start)
            prior_closes[0] = self.last_mid_close
            prior_closes[1:] = mid_close[start:-1]
            new_ranges = np.maximum(
                mid_high[start:] - mid_low[start:],
                np.maximum(
                    np.abs(mid_high[start:] - prior_closes),
                    np.abs(mid_low[start:] - prior_closes),
                ),
            )
            observations = self.atr_window.copy()

        # [D4] 新收盤資料按時間遞推；持倉中亦不停止更新。
        for true_range in new_ranges:
            self.atr_value = (
                (atr_period - 1) * self.atr_value + float(true_range)
            ) / atr_period
            observations.append(self.atr_value)
        self.atr_window = observations[-(lookback + 1):]
        self.last_close_time = close_times[-1]
        self.last_mid_close = float(mid_close[-1])

        # [D5] 排除 t，取向上取整名次的觀測值，不插值、不取歷史 ATR 最小值。
        rank_index = max(1, math.ceil(p["compression_fraction"] * lookback)) - 1
        compression_threshold = float(
            np.sort(np.asarray(observations[-(lookback + 1):-1]))[rank_index]
        )
        # 前一根門檻僅供快照；首次窗口只有 lookback+1 個 ATR，無法回填它。
        compression_threshold_prev = None
        if len(observations) >= lookback + 2:
            compression_threshold_prev = float(
                np.sort(np.asarray(observations[-(lookback + 2):-2]))[rank_index]
            )

        # [D2] 最高價最大值、最低價最小值及其算術平均，先得未取整原值。
        # [D3] 入場軌線排除 t；止損軌線包含 t。
        upper_before = float(np.max(mid_high[-(channel_period + 1):-1]))
        lower_before = float(np.min(mid_low[-(channel_period + 1):-1]))
        middle_before = (upper_before + lower_before) / 2
        upper_after = float(np.max(mid_high[-channel_period:]))
        lower_after = float(np.min(mid_low[-channel_period:]))

        # 以下前一根數值只供快照，不增加入場的穿越或連續性條件。
        upper_before_prev = float(np.max(mid_high[-(channel_period + 2):-2]))
        lower_before_prev = float(np.min(mid_low[-(channel_period + 2):-2]))
        previous = {
            "high": float(mid_high[-2]),
            "low": float(mid_low[-2]),
            "close": float(mid_close[-2]),
            "bid_close": float(bid_close[-2]),
            "ask_close": float(ask_close[-2]),
            "upper_before": upper_before_prev,
            "lower_before": lower_before_prev,
            "middle_before": (upper_before_prev + lower_before_prev) / 2,
            "upper_after": upper_before,
            "lower_after": lower_before,
            "atr": float(observations[-2]),
            "compression_threshold": compression_threshold_prev,
            "atr_floor": 0,
            "existing_stop": self.previous_values.get("existing_stop"),
            "candidate_stop": self.previous_values.get("candidate_stop"),
        }
        values = {
            "high": float(mid_high[-1]),
            "low": float(mid_low[-1]),
            "close": float(mid_close[-1]),
            "bid_close": float(bid_close[-1]),
            "ask_close": float(ask_close[-1]),
            "upper_before": upper_before,
            "lower_before": lower_before,
            "middle_before": middle_before,
            "upper_after": upper_after,
            "lower_after": lower_after,
            "atr": self.atr_value,
            "compression_threshold": compression_threshold,
            "atr_floor": 0,
            "existing_stop": None,
            "candidate_stop": None,
        }

        pos = ctx.position
        if pos is not None:  # [F5] 持倉只執行移動止損或 X2，不加倉、不反手。
            # [S5] 初始止損保留到信號 t 之後第一根日線收盤才可更新。
            if self.signal_close_time is not None and close_times[-1] <= self.signal_close_time:
                self.previous_values = values.copy()
                return None

            # [S4] [S5] [X1] 反向外軌止損僅收緊；max/min 按規則取原值。
            existing_stop = float(pos.stop)
            if pos.direction == "long":
                candidate_stop = max(existing_stop, lower_after)
            else:
                candidate_stop = min(existing_stop, upper_after)
            existing_stop_r = ctx.round_price(existing_stop)
            candidate_stop_r = ctx.round_price(candidate_stop)
            bid_close_r = ctx.round_price(float(bid_close[-1]))
            ask_close_r = ctx.round_price(float(ask_close[-1]))
            values["existing_stop"] = existing_stop
            values["candidate_stop"] = candidate_stop
            self.previous_values = values.copy()

            # [X2] 買價／賣價收盤與候選止損取整比較；先全平，當次不再改單或開倉。
            crossed = (
                bid_close_r <= candidate_stop_r
                if pos.direction == "long"
                else ask_close_r >= candidate_stop_r
            )
            if crossed:
                return Close(
                    reason="X2：收盤已越過候選止損",
                    indicators=self.snapshot(ctx, values, previous),
                    fraction=1,
                )

            # [S5] 取整後必須嚴格改善；改單仍提交候選原值。
            improves = (
                candidate_stop_r > existing_stop_r
                if pos.direction == "long"
                else candidate_stop_r < existing_stop_r
            )
            if improves:
                return Modify(stop=candidate_stop)
            return None  # [X3] 不因 ATR、中軌、反向信號或持倉時間另外出場。

        self.previous_values = values.copy()
        # [F5] 已有完整通道及 ATR 窗口；空倉、無掛單且 ATR 原值嚴格大於零。
        if ctx.order is not None or not self.atr_value > 0:
            return None

        # [F1] 入場必須通過 ATR 壓縮。
        # [F2] 壓縮只限制新倉；當前 ATR 與此前門檻取整後包含相等。
        atr_r = ctx.round_price(self.atr_value)
        compression_threshold_r = ctx.round_price(compression_threshold)
        if atr_r > compression_threshold_r:
            return None

        high_r = ctx.round_price(float(mid_high[-1]))
        low_r = ctx.round_price(float(mid_low[-1]))
        close_r = ctx.round_price(float(mid_close[-1]))
        upper_before_r = ctx.round_price(upper_before)
        lower_before_r = ctx.round_price(lower_before)
        middle_before_r = ctx.round_price(middle_before)

        # [E3] 每根完整日線獨立判定；只發市價指令，不要求前一根未觸軌。
        # [E1] 最高價觸上軌包含相等。
        # [F3] 以中軌區分方向。
        # [F4] 收盤必須嚴格高於突破前中軌。
        long_signal = high_r >= upper_before_r and close_r > middle_before_r
        # [E2] 最低價觸下軌包含相等。
        # [F4] 收盤必須嚴格低於中軌，故兩方向不可能同時成立。
        short_signal = low_r <= lower_before_r and close_r < middle_before_r

        # [P1] 基礎手數或風險由平台設定。
        # [P2] 固定使用 position_fraction，不依方向、ATR 或前筆輸贏改變。
        # [X3] 市價開倉不設止盈，亦不設分批或時間出場。
        if long_signal:
            # [S1] 多單初始止損以突破 K 線最低價向下扣 ATR。
            # [S3] 使用信號 t 的極值與當根未取整 ATR，與開倉一併提交。
            stop = float(mid_low[-1]) - p["initial_atr_multiple"] * self.atr_value
            self.signal_close_time = close_times[-1]
            return Open(
                direction="long",
                stop=stop,
                target=None,
                indicators=self.snapshot(ctx, values, previous),
                size_factor=p["position_fraction"],
            )
        if short_signal:
            # [S2] [S3] 信號 t 的最高價加上當根未取整 ATR，不按成交價重算。
            stop = float(mid_high[-1]) + p["initial_atr_multiple"] * self.atr_value
            self.signal_close_time = close_times[-1]
            return Open(
                direction="short",
                stop=stop,
                target=None,
                indicators=self.snapshot(ctx, values, previous),
                size_factor=p["position_fraction"],
            )
        return None
