"""按規則單實現日線、H4 結構與 H1 均線回撤策略。"""

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "daily_lookback": 5,
    "ema_period": 50,
    "ema_history": 250,
    "pivot_span": 2,
    "structure_lookback": 120,
    "wick_ratio": 0.6,
    "stop_buffer": 1,
    "size_factor": 1,
}

# [D3] 基本信息規定的價格單位，屬於固定報價規格。
PRICE_UNIT = float("0.00001")
# [S2] 基本信息規定每點對應的價格。
PIP_SIZE = float("0.0001")


class Strategy:
    title = "日線、H4 結構與 H1 均線回撤策略"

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
                or value != default
            ):
                raise ValueError(f"{name} 為固定參數，只接受 {default}")
            p[name] = default

        self.params = p
        # [D6] 展開同一固定窗口的遞推，幾何權重僅依參數生成。
        # 前根 EMA 的初始化仍是本次窗口最早 ema_period 根的均值。
        self.ema_coefficient = 2 / (p["ema_period"] + 1)
        self.ema_decay = 1 - self.ema_coefficient
        steps = p["ema_history"] - p["ema_period"]
        self.ema_previous_seed_weight = self.ema_decay ** (steps - 1)
        self.ema_previous_weights = self.ema_coefficient * (
            self.ema_decay ** np.arange(steps - 2, -1, -1)
        )
        # [D5] 只保留確認一個新中心所需的已見 H4，以及已確認轉折。
        self.last_structure_close = None
        self.recent_structure = []
        self.pivot_highs = []
        self.pivot_lows = []

    def collect_structure(self, ctx, bars):
        """[D5] 每根新收盤 H4 只確認一次，移除左側已超出窗口的轉折。"""
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if (
            self.last_structure_close is not None
            and close_times[-1] == self.last_structure_close
        ):
            return

        open_times = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        # [D3] 先轉成數組，再計算中間價。
        high = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        low = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        if self.last_structure_close is None:
            new_indices = np.arange(len(close_times))
        else:
            new_indices = np.flatnonzero(close_times > self.last_structure_close)

        span = self.params["pivot_span"]
        width = 2 * span + 1
        r = ctx.round_price
        # [D5] 首次取得窗口時初始化，此後僅推進本次新增的 H4。
        for index in new_indices:
            self.recent_structure.append(
                {
                    "open_time": open_times[index],
                    "high": float(high[index]),
                    "low": float(low[index]),
                    "high_r": r(high[index]),
                    "low_r": r(low[index]),
                }
            )
            if len(self.recent_structure) > width:
                self.recent_structure.pop(0)
            if len(self.recent_structure) < width:
                continue

            center = self.recent_structure[span]
            neighbors = (
                self.recent_structure[:span] + self.recent_structure[span + 1 :]
            )
            left_time = self.recent_structure[0]["open_time"]
            # [D3] [D5] 中心與左右鄰根均先取整，嚴格極值不含相等。
            if center["high_r"] > max(bar["high_r"] for bar in neighbors):
                self.pivot_highs.append(
                    {
                        "left_time": left_time,
                        "center_time": center["open_time"],
                        "price": center["high"],
                        "price_r": center["high_r"],
                    }
                )
            if center["low_r"] < min(bar["low_r"] for bar in neighbors):
                self.pivot_lows.append(
                    {
                        "left_time": left_time,
                        "center_time": center["open_time"],
                        "price": center["low"],
                        "price_r": center["low_r"],
                    }
                )

        self.last_structure_close = close_times[-1]
        # [D5] 左側確認根也須留在當前 structure_lookback 窗口內。
        # 中途持倉或過濾造成多根未處理時，同樣按本次窗口裁去舊轉折。
        self.pivot_highs = [
            pivot for pivot in self.pivot_highs if pivot["left_time"] >= open_times[0]
        ]
        self.pivot_lows = [
            pivot for pivot in self.pivot_lows if pivot["left_time"] >= open_times[0]
        ]

    def on_bar(self, ctx):
        # [S2] [X2] 持倉全倉保留初始止損與目標，由引擎觸發出場。
        if ctx.position is not None:
            return None

        p = self.params
        # [D1] [E1] [E3] H1 收盤判定，週期固定。
        hourly = ctx.bars("H1", p["ema_history"])
        if len(hourly) < p["ema_history"]:  # [F4]
            return None

        # [D3] 所有價格只由本次 ctx.bars 提供的已收盤數據生成。
        mid = {
            field: (
                hourly[f"bid_{field}"].to_numpy()
                + hourly[f"ask_{field}"].to_numpy()
            )
            / 2
            for field in ("open", "high", "low", "close")
        }
        close = mid["close"]
        # [D6] 固定窗口均值初始化，前根與本根 EMA 共用本次窗口。
        seed = float(close[: p["ema_period"]].mean())
        ema_prev = float(
            seed * self.ema_previous_seed_weight
            + np.dot(self.ema_previous_weights, close[p["ema_period"] : -1])
        )
        ema = self.ema_coefficient * float(close[-1]) + self.ema_decay * ema_prev

        r = ctx.round_price
        open_px = float(mid["open"][-1])
        high_px = float(mid["high"][-1])
        low_px = float(mid["low"][-1])
        close_px = float(close[-1])
        open_prev = float(mid["open"][-2])
        high_prev = float(mid["high"][-2])
        low_prev = float(mid["low"][-2])
        close_prev = float(close[-2])
        # [D3] 比較使用取整值，止損與目標保留原值。
        open_r, high_r, low_r, close_r = (
            r(open_px), r(high_px), r(low_px), r(close_px)
        )
        open_prev_r, close_prev_r = r(open_prev), r(close_prev)
        ema_r, ema_prev_r = r(ema), r(ema_prev)

        # [D7] 由取整後 OHLC 算整數報價單位長度，避免門檻相等時的浮點差。
        range_ticks = int((high_r - low_r) / PRICE_UNIT + 0.5)
        lower_ticks = int((min(open_r, close_r) - low_r) / PRICE_UNIT + 0.5)
        upper_ticks = int((high_r - max(open_r, close_r)) / PRICE_UNIT + 0.5)
        lower_ratio = lower_ticks / range_ticks if range_ticks > 0 else 0
        upper_ratio = upper_ticks / range_ticks if range_ticks > 0 else 0
        long_rejection = range_ticks > 0 and lower_ratio >= p["wick_ratio"]
        short_rejection = range_ticks > 0 and upper_ratio >= p["wick_ratio"]
        long_engulfing = (
            close_prev_r < open_prev_r
            and close_r > open_r
            and open_r <= close_prev_r
            and close_r >= open_prev_r
        )
        short_engulfing = (
            close_prev_r > open_prev_r
            and close_r < open_r
            and open_r >= close_prev_r
            and close_r <= open_prev_r
        )
        # [E1] [E2] [E3] 本次信號同時完成回撤、收回與方向形態。
        long_signal = (
            close_prev_r > ema_prev_r
            and low_r <= ema_r
            and close_r > ema_r
            and (long_rejection or long_engulfing)
        )
        short_signal = (
            close_prev_r < ema_prev_r
            and high_r >= ema_r
            and close_r < ema_r
            and (short_rejection or short_engulfing)
        )
        if not (long_signal or short_signal):
            return None

        # [D1] [D2] [F1] 最近 daily_lookback 根 D1 的最早開盤與最晚收盤。
        daily = ctx.bars("D1", p["daily_lookback"])
        if len(daily) < p["daily_lookback"]:  # [F4]
            return None
        daily_open = (
            daily["bid_open"].to_numpy() + daily["ask_open"].to_numpy()
        ) / 2
        daily_close = (
            daily["bid_close"].to_numpy() + daily["ask_close"].to_numpy()
        ) / 2
        daily_start_open = float(daily_open[0])
        daily_end_close = float(daily_close[-1])
        daily_start_open_r = r(daily_start_open)
        daily_end_close_r = r(daily_end_close)
        if long_signal and daily_end_close_r <= daily_start_open_r:  # [F1]
            return None
        if short_signal and daily_end_close_r >= daily_start_open_r:  # [F1]
            return None

        # [D4] datetime64[ns] 轉換將帶時區欄位統一為 UTC 時刻。
        boundary = daily["close_time"].to_numpy(dtype="datetime64[ns]")[-1]
        hourly_open_times = hourly["open_time"].to_numpy(dtype="datetime64[ns]")
        hourly_close_times = hourly["close_time"].to_numpy(dtype="datetime64[ns]")
        now = ctx.now.tz_convert("UTC").to_datetime64()
        segment_indices = np.flatnonzero(
            (hourly_open_times >= boundary) & (hourly_close_times <= now)
        )
        # [F4] 本段非空，且窗口須有分界當刻或更早的 H1。
        if len(segment_indices) == 0 or not np.any(hourly_open_times <= boundary):
            return None
        day_open = float(mid["open"][segment_indices[0]])
        day_close = float(close[segment_indices[-1]])
        day_open_r, day_close_r = r(day_open), r(day_close)
        # [D4] [F2] [F4] 做多只接受陽線，做空只接受陰線，中性皆等待。
        if long_signal and day_close_r <= day_open_r:
            return None
        if short_signal and day_close_r >= day_open_r:
            return None

        # [D1] [D5] H4 結構與目標共用最小規定窗口。
        structure = ctx.bars("H4", p["structure_lookback"])
        if len(structure) < p["structure_lookback"]:  # [F4]
            return None
        self.collect_structure(ctx, structure)
        if len(self.pivot_highs) < 2 or len(self.pivot_lows) < 2:  # [F4]
            return None
        high_pivot_prev, high_pivot = self.pivot_highs[-2:]
        low_pivot_prev, low_pivot = self.pivot_lows[-2:]
        # [F3] 最近兩個高點及低點分別比較，兩組須同方向嚴格移動。
        if long_signal and not (
            high_pivot["price_r"] > high_pivot_prev["price_r"]
            and low_pivot["price_r"] > low_pivot_prev["price_r"]
        ):
            return None
        if short_signal and not (
            high_pivot["price_r"] < high_pivot_prev["price_r"]
            and low_pivot["price_r"] < low_pivot_prev["price_r"]
        ):
            return None

        # [X1] [X2] 按取整價選最近的前方結構，相同價位取最新中心根。
        candidates = self.pivot_highs if long_signal else self.pivot_lows
        target = None
        for pivot in candidates:
            if long_signal:
                eligible = pivot["price_r"] > close_r
                nearer = target is None or pivot["price_r"] <= target["price_r"]
            else:
                eligible = pivot["price_r"] < close_r
                nearer = target is None or pivot["price_r"] >= target["price_r"]
            if eligible and nearer:
                target = pivot
        if target is None:  # [F4]
            return None

        # [S1] [S2] 本次 H1 信號極值外移指定點數，提交原始計算價。
        buffer_price = p["stop_buffer"] * PIP_SIZE
        stop = low_px - buffer_price if long_signal else high_px + buffer_price

        # 快照在所有判斷完成後生成，只記錄實際輸入及比較值。
        prices = {
            "open_px": (open_px, open_r),
            "high": (high_px, high_r),
            "low": (low_px, low_r),
            "close": (close_px, close_r),
            "open_px_prev": (open_prev, open_prev_r),
            "high_prev": (high_prev, r(high_prev)),
            "low_prev": (low_prev, r(low_prev)),
            "close_prev": (close_prev, close_prev_r),
            "ema": (ema, ema_r),
            "ema_prev": (ema_prev, ema_prev_r),
            "daily_start_open": (daily_start_open, daily_start_open_r),
            "daily_end_close": (daily_end_close, daily_end_close_r),
            "day_open": (day_open, day_open_r),
            "day_close": (day_close, day_close_r),
            "pivot_high": (high_pivot["price"], high_pivot["price_r"]),
            "pivot_high_prev": (
                high_pivot_prev["price"], high_pivot_prev["price_r"]
            ),
            "pivot_low": (low_pivot["price"], low_pivot["price_r"]),
            "pivot_low_prev": (low_pivot_prev["price"], low_pivot_prev["price_r"]),
            "target": (target["price"], target["price_r"]),
            "stop": (stop, r(stop)),
        }
        for index, pivot in enumerate(candidates):
            prices[f"target_candidate_{index}"] = (pivot["price"], pivot["price_r"])
        snapshot = {}
        for name, (raw, rounded) in prices.items():
            snapshot[name] = float(raw)
            snapshot[f"{name}_r"] = float(rounded)
        snapshot.update(
            {
                "range_ticks": range_ticks,
                "lower_wick_ticks": lower_ticks,
                "upper_wick_ticks": upper_ticks,
                "lower_wick_ratio": lower_ratio,
                "upper_wick_ratio": upper_ratio,
                "wick_ratio": p["wick_ratio"],
                "long_rejection": long_rejection,
                "short_rejection": short_rejection,
                "long_engulfing": long_engulfing,
                "short_engulfing": short_engulfing,
                "daily_boundary": str(boundary),
                "day_first_h1_open_time": str(hourly_open_times[segment_indices[0]]),
                "day_last_h1_close_time": str(hourly_close_times[segment_indices[-1]]),
                "pivot_high_time": str(high_pivot["center_time"]),
                "pivot_high_prev_time": str(high_pivot_prev["center_time"]),
                "pivot_low_time": str(low_pivot["center_time"]),
                "pivot_low_prev_time": str(low_pivot_prev["center_time"]),
                "target_time": str(target["center_time"]),
            }
        )
        # [E3] [P1] 市價開倉同時提交固定止損、固定目標及基礎倉位倍數。
        return Open(
            direction="long" if long_signal else "short",
            stop=stop,
            target=target["price"],
            size_factor=p["size_factor"],
            indicators=snapshot,
        )
