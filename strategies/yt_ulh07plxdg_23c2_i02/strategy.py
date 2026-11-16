"""按本目錄規則單實現 H4 均線回測收復與 ATR 吊燈止損。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "trend_period": 200,
    "value_period": 50,
    "atr_period": 14,
    "max_pullback_bars": 5,
    "respect_lookback": 50,
    "min_respect_count": 2,
    "initial_atr_mult": 1.0,
    "chandelier_lookback": 20,
    "chandelier_atr_mult": 5.0,
    "size_factor": 1.0,
}


class Strategy:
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
                raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            p[name] = default

        self.params = p
        # [D1] [F4] 僅取數據表指定的 H4 窗口。
        self.lookback = max(
            p["trend_period"],
            p["value_period"] + p["respect_lookback"] + p["max_pullback_bars"] + 1,
            p["atr_period"] + 1,
            p["chandelier_lookback"],
        )
        self.last_close_time = None
        self.n_seen = 0
        self.close_window = np.zeros(p["trend_period"], dtype=float)
        self.trend_total = 0.0
        self.value_total = 0.0
        self.atr_total = 0.0
        self.atr_value = None
        self.last_bar_values = None
        self.events = {"long": None, "short": None}
        self.respect_times = {
            "long": [None] * p["respect_lookback"],
            "short": [None] * p["respect_lookback"],
        }
        self.respect_counts = {"long": 0, "short": 0}
        self.last_position_entry = None
        self.last_trailing_time = None
        self.last_trailing_values = None

    def snapshot(self, ctx, current, previous):
        """只製作核對記錄，返回值不參與交易判斷。"""
        snap = {}
        for name, value in current.items():
            prev_value = None if previous is None else previous.get(name)
            snap[name] = value
            snap[f"{name}_r"] = None if value is None else ctx.round_price(value)
            snap[f"{name}_prev"] = prev_value
            snap[f"{name}_prev_r"] = (
                None if prev_value is None else ctx.round_price(prev_value)
            )
        return snap

    def on_bar(self, ctx):
        p = self.params
        # [D1] 固定 H4，首次依序處理可見窗口，其後僅處理新增收盤。
        bars = ctx.bars("H4", self.lookback)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        first_new = (
            0
            if self.last_close_time is None
            else int(np.searchsorted(close_times, self.last_close_time, side="right"))
        )
        if first_new >= len(close_times):
            return None

        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        mid_close = (bid_close + ask_close) / 2
        mid_high = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        mid_low = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        rounded = ctx.round_price

        for index in range(first_new, len(close_times)):
            previous = self.last_bar_values
            close_px = float(mid_close[index])
            high_px = float(mid_high[index])
            low_px = float(mid_low[index])

            # [D1] 兩條含本根收盤的 SMA 以環形窗口增量更新。
            slot = self.n_seen % p["trend_period"]
            trend_dropped = (
                float(self.close_window[slot])
                if self.n_seen >= p["trend_period"]
                else 0
            )
            value_dropped = (
                float(self.close_window[(self.n_seen - p["value_period"]) % p["trend_period"]])
                if self.n_seen >= p["value_period"]
                else 0
            )
            self.trend_total = math.fsum((self.trend_total, close_px, -trend_dropped))
            self.value_total = math.fsum((self.value_total, close_px, -value_dropped))
            self.close_window[slot] = close_px
            self.n_seen += 1
            trend = (
                self.trend_total / p["trend_period"]
                if self.n_seen >= p["trend_period"]
                else None
            )
            value = (
                self.value_total / p["value_period"]
                if self.n_seen >= p["value_period"]
                else None
            )

            # [D2] 首根 TR 用高減低，首批 TR 平均播種，此後僅 Wilder 遞推。
            tr = high_px - low_px
            if previous is not None:
                tr = max(tr, abs(high_px - previous["close"]), abs(low_px - previous["close"]))
            if self.n_seen <= p["atr_period"]:
                self.atr_total = math.fsum((self.atr_total, tr))
                if self.n_seen == p["atr_period"]:
                    self.atr_value = self.atr_total / p["atr_period"]
            else:
                self.atr_value = (
                    self.atr_value * (p["atr_period"] - 1) + tr
                ) / p["atr_period"]

            values = {
                "close": close_px,
                "high": high_px,
                "low": low_px,
                "bid_close": float(bid_close[index]),
                "ask_close": float(ask_close[index]),
                "value": value,
                "trend": trend,
                "tr": tr,
                "atr": self.atr_value,
                "long_respect_count": self.respect_counts["long"],
                "short_respect_count": self.respect_counts["short"],
            }
            completed = {"long": None, "short": None}
            # [D4] 此時計數恰含本根之前的指定根數，尚未登記本根事件。
            history_counts = self.respect_counts.copy()

            # [D3] 本根及前根價值線均已定義才追蹤多空事件。
            if value is not None and previous is not None and previous["value"] is not None:
                close_r = rounded(close_px)
                high_r = rounded(high_px)
                low_r = rounded(low_px)
                value_r = rounded(value)
                close_prev_r = rounded(previous["close"])
                value_prev_r = rounded(previous["value"])
                for direction in ("long", "short"):
                    if direction == "long":
                        starts = close_prev_r > value_prev_r and low_r <= value_r
                        finishes = close_r > value_r                 # [D3] [E1]
                    else:
                        starts = close_prev_r < value_prev_r and high_r >= value_r
                        finishes = close_r < value_r                 # [D3] [E2]

                    event = self.events[direction]
                    if event is None and starts:                    # [D3] 不重設待確認事件
                        event = {
                            "bars": 0,
                            "low": low_px,
                            "high": high_px,
                            "start_time": close_times[index],
                            "start_values": values,
                            "start_previous": previous,
                        }
                        self.events[direction] = event
                    if event is None:
                        continue
                    event["bars"] += 1
                    event["low"] = min(event["low"], low_px)
                    event["high"] = max(event["high"], high_px)
                    if finishes:                                    # [D3] 首次收復可在起點當根
                        completed[direction] = event
                        self.events[direction] = None
                    elif event["bars"] >= p["max_pullback_bars"]:    # [D3] 最後允許根仍失敗即取消
                        self.events[direction] = None

            # [D4] 每個槽存完成根收盤時間，覆寫前的舊槽仍計入本次歷史數。
            history_slot = (self.n_seen - 1) % p["respect_lookback"]
            for direction in ("long", "short"):
                times = self.respect_times[direction]
                if times[history_slot] is not None:
                    self.respect_counts[direction] -= 1
                if completed[direction] is None:
                    times[history_slot] = None
                else:
                    times[history_slot] = close_times[index]
                    self.respect_counts[direction] += 1
            self.last_bar_values = values
            self.last_close_time = close_times[index]

        # [E3] 上述歷史根只更新狀態，僅本次最新根的完成事件可供入場。
        pos = ctx.position
        if pos is not None:                                         # [X3] 持倉先處理出場或改止損
            if self.atr_value is None or len(mid_high) < p["chandelier_lookback"]:
                return None                                        # [D2] [X2] 線值須可計算
            # [X1] [X2] 僅對指定滾動窗口做 NumPy 極值，可包含入場前行情。
            if pos.direction == "long":
                extreme = float(np.max(mid_high[-p["chandelier_lookback"]:]))
                candidate = extreme - p["chandelier_atr_mult"] * self.atr_value
                proposed = max(pos.stop, candidate)                 # [S3] 原值取最大值
                exit_price = values["bid_close"]
                tightens = rounded(proposed) > rounded(pos.stop)    # [S3] 取整後須嚴格收緊
                crossed = rounded(proposed) >= rounded(exit_price)  # [X3] 相等也全平
            else:
                extreme = float(np.min(mid_low[-p["chandelier_lookback"]:]))
                candidate = extreme + p["chandelier_atr_mult"] * self.atr_value
                proposed = min(pos.stop, candidate)                 # [S3] 原值取最小值
                exit_price = values["ask_close"]
                tightens = rounded(proposed) < rounded(pos.stop)    # [S3]
                crossed = rounded(proposed) <= rounded(exit_price)  # [X3]

            # 保存已見持倉線值僅供下一次快照核對。
            prior_trailing = (
                self.last_trailing_values
                if self.last_position_entry == pos.entry_time
                and self.last_trailing_time == close_times[-2]
                else None
            )
            trailing = {
                "stop": float(pos.stop),
                "chandelier_extreme": extreme,
                "candidate": candidate,
                "proposed_stop": proposed,
                "exit_price": exit_price,
            }
            self.last_position_entry = pos.entry_time
            self.last_trailing_time = close_times[-1]
            self.last_trailing_values = trailing
            if not tightens:
                return None                                        # [S3] 取整相等或未收緊不改單
            if crossed:
                # 首次見持倉時，前根行情仍可還原吊燈線；尚未觀察到的持倉止損記空值。
                if prior_trailing is None:
                    if pos.direction == "long":
                        extreme_prev = float(np.max(
                            mid_high[-p["chandelier_lookback"] - 1:-1]
                        ))
                        candidate_prev = (
                            extreme_prev - p["chandelier_atr_mult"] * previous["atr"]
                        )
                        exit_price_prev = previous["bid_close"]
                    else:
                        extreme_prev = float(np.min(
                            mid_low[-p["chandelier_lookback"] - 1:-1]
                        ))
                        candidate_prev = (
                            extreme_prev + p["chandelier_atr_mult"] * previous["atr"]
                        )
                        exit_price_prev = previous["ask_close"]
                    prior_trailing = {
                        "stop": None,
                        "chandelier_extreme": extreme_prev,
                        "candidate": candidate_prev,
                        "proposed_stop": None,
                        "exit_price": exit_price_prev,
                    }
                snap = self.snapshot(ctx, values, previous)
                snap.update(self.snapshot(ctx, trailing, prior_trailing))
                return Close("吊燈止損收緊觸及出場價", indicators=snap)  # [X3] 全倉市價平倉
            return Modify(stop=proposed)                            # [S3] 未取整止損交引擎

        self.last_position_entry = None
        self.last_trailing_time = None
        self.last_trailing_values = None
        # [F4] 未達所需窗口時仍已更新指標及事件，不追補舊信號。
        if ctx.order is not None or len(bars) < self.lookback:
            return None
        required = (
            values["value"],
            None if previous is None else previous["value"],
            values["trend"],
            values["atr"],
        )
        if any(line is None or not math.isfinite(line) for line in required):
            return None
        atr_positive = rounded(values["atr"]) > 0                   # [F4] ATR 取整後高於零
        if not atr_positive:
            return None

        close_r = rounded(values["close"])
        value_r = rounded(values["value"])
        trend_r = rounded(values["trend"])
        long_signal = completed["long"] is not None and close_r > value_r   # [E1] [E3]
        short_signal = completed["short"] is not None and close_r < value_r # [E2] [E3]
        if long_signal and close_r > trend_r:                        # [F1] 嚴格高於趨勢線
            direction = "long"
        elif short_signal and close_r < trend_r:                     # [F1] 嚴格低於趨勢線
            direction = "short"
        else:
            return None
        history_ok = history_counts[direction] >= p["min_respect_count"]  # [F2] [F3]
        if not history_ok:
            return None

        event = completed[direction]
        if direction == "long":
            stop = event["low"] - p["initial_atr_mult"] * values["atr"]   # [S1] [S2]
        else:
            stop = event["high"] + p["initial_atr_mult"] * values["atr"]  # [S2]
        snap = self.snapshot(ctx, values, previous)
        start_snap = self.snapshot(ctx, event["start_values"], event["start_previous"])
        snap.update({f"event_start_{name}": value for name, value in start_snap.items()})
        snap.update({
            "event_start_time": str(event["start_time"]),
            "event_bars": event["bars"],
            "max_pullback_bars": p["max_pullback_bars"],
            "event_low": event["low"],
            "event_low_r": rounded(event["low"]),
            "event_high": event["high"],
            "event_high_r": rounded(event["high"]),
            "respect_count": history_counts[direction],
            "respect_count_r": rounded(history_counts[direction]),
            "respect_count_prev": previous[f"{direction}_respect_count"],
            "respect_count_prev_r": rounded(previous[f"{direction}_respect_count"]),
            "min_respect_count": p["min_respect_count"],
            "bars_seen": self.n_seen,
            "required_bars": self.lookback,
            "initial_stop": stop,
            "initial_stop_r": rounded(stop),
        })
        # [E3] 當次市價開倉且不重試。[X3] 無固定止盈。[P1] 使用固定基礎倉位比例。
        return Open(direction, stop=stop, size_factor=p["size_factor"], indicators=snap)
