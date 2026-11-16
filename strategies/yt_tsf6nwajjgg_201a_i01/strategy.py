"""一目雲區突破與 ATR 固定止損止盈；規則編號對應同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "bar_minutes": 30,
    "tenkan_period": 9,
    "kijun_period": 104,
    "span_b_period": 312,
    "atr_period": 100,
    "stop_atr": 1.1,
    "reward_ratio": 2,
    "excluded_month": 12,
    "size_factor": 1,
}

# [F2] 品種交易日曆的紐約當地鐘點，以時間字串表達。
SESSION_START = "18:00"
SESSION_END = "17:00"


class Strategy:
    title = "一目雲區突破與 ATR 固定止損止盈"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float, np.integer, np.floating))
                or not math.isfinite(value)
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            p[name] = default

        self.params = p
        # [D1] [D6] 僅取規則單指定的 M15 窗口；首次初始化，隨後增量推進。
        self.lookback = 2 * max(
            max(p["tenkan_period"], p["kijun_period"], p["span_b_period"])
            + p["kijun_period"],
            p["atr_period"],
        ) + 1
        self.m15_duration = np.timedelta64(p["bar_minutes"] // 2, "m")
        self.m30_duration = np.timedelta64(p["bar_minutes"], "m")
        self.last_m15_close = None
        self.last_m30_close = None
        self.pending_open_time = None
        self.pending_close_time = None
        self.pending_prices = None

        # [D3] 每個窗口使用單調佇列，已過期的前段攤銷刪除。
        self.periods = (p["tenkan_period"], p["kijun_period"], p["span_b_period"])
        self.high_queues = [[] for period in self.periods]
        self.low_queues = [[] for period in self.periods]
        self.high_heads = [0] * len(self.periods)
        self.low_heads = [0] * len(self.periods)
        self.last_nan_index = -1
        self.n_m30 = 0

        # [D4] 循環保存恰好平移根數的原始先行帶，讀出舊值後才寫入新值。
        self.span_a_history = np.full(p["kijun_period"], np.nan)
        self.span_b_history = np.full(p["kijun_period"], np.nan)

        # [D5] ATR 種子及遞推狀態不隨回看窗口、日期或月份重設。
        self.previous_close = None
        self.tr_sum = 0.0
        self.atr_value = float("nan")

        # [D6] 僅保存最近兩根已完成 M30 的原值，供判定及獨立快照使用。
        self.current_values = None
        self.previous_values = None

    def push_extreme(self, queue, head, index, value, period, maximum):
        # [D2] [D3] 此處是指標內部的原值極值運算，不作交易條件取整。
        expiry = index - period
        while head < len(queue) and queue[head][0] <= expiry:
            head += 1
        if not math.isnan(value):
            while len(queue) > head:
                tail = queue[-1][1]
                dominated = tail <= value if maximum else tail >= value
                if not dominated:
                    break
                queue.pop()
            queue.append((index, value))
        if head >= period:
            del queue[:head]
            head = 0
        return head

    def advance_m30(self, open_px, high, low, close_px, bid_close, ask_close, close_time):
        p = self.params
        index = self.n_m30
        # [D3] 各窗口以實際完整 M30 的根數推進，缺口不補資料。
        if math.isnan(high) or math.isnan(low):
            self.last_nan_index = index
        midpoints = []
        for slot, period in enumerate(self.periods):
            high_queue = self.high_queues[slot]
            low_queue = self.low_queues[slot]
            high_head = self.push_extreme(
                high_queue, self.high_heads[slot], index, high, period, True
            )
            low_head = self.push_extreme(
                low_queue, self.low_heads[slot], index, low, period, False
            )
            self.high_heads[slot] = high_head
            self.low_heads[slot] = low_head
            if index + 1 >= period and self.last_nan_index <= index - period:
                midpoint = (high_queue[high_head][1] + low_queue[low_head][1]) / 2
            else:
                midpoint = float("nan")
            midpoints.append(midpoint)
        tenkan, kijun, raw_span_b = midpoints
        raw_span_a = (tenkan + kijun) / 2                         # [D3]

        history_slot = index % p["kijun_period"]
        if index >= p["kijun_period"]:                         # [D4]
            span_a = float(self.span_a_history[history_slot])
            span_b = float(self.span_b_history[history_slot])
        else:
            span_a = float("nan")
            span_b = float("nan")
        self.span_a_history[history_slot] = raw_span_a
        self.span_b_history[history_slot] = raw_span_b
        cloud_upper = float(np.maximum(span_a, span_b))          # [D4]
        cloud_lower = float(np.minimum(span_a, span_b))

        tr = high - low                                         # [D5] 首根沒有前收盤。
        if self.previous_close is not None:
            tr = float(np.maximum(
                tr,
                np.maximum(abs(high - self.previous_close), abs(low - self.previous_close)),
            ))
        if index < p["atr_period"]:
            self.tr_sum += tr
            if index + 1 == p["atr_period"]:
                self.atr_value = self.tr_sum / p["atr_period"]
        else:
            self.atr_value = (
                self.atr_value * (p["atr_period"] - 1) + tr
            ) / p["atr_period"]
        self.previous_close = close_px
        self.n_m30 = index + 1
        self.last_m30_close = close_time                         # [D6]
        self.previous_values = self.current_values
        self.current_values = {
            "open_px": open_px,
            "high": high,
            "low": low,
            "close": close_px,
            "tenkan": tenkan,
            "kijun": kijun,
            "raw_span_a": raw_span_a,
            "raw_span_b": raw_span_b,
            "span_a": span_a,
            "span_b": span_b,
            "cloud_upper": cloud_upper,
            "cloud_lower": cloud_lower,
            "tr": tr,
            "atr": self.atr_value,
            "bid_close": bid_close,
            "ask_close": ask_close,
        }

    def scheduled_entry(self, decision_time):
        # [F2] 只推算日曆；不取未來行情。先找不早於判定時刻的 M1 開盤。
        entry_time = decision_time.ceil("min").tz_convert("UTC")
        local = entry_time.tz_convert("America/New_York")
        weekday = local.day_name()
        clock = local.strftime("%H:%M")
        closed = (
            weekday == "Saturday"
            or (weekday == "Sunday" and clock < SESSION_START)
            or (weekday == "Friday" and clock >= SESSION_END)
            or SESSION_END <= clock < SESSION_START
        )
        if not closed:
            return entry_time

        start_hour, start_minute = (int(part) for part in SESSION_START.split(":"))
        # [F2] 先在無時區的當地日期上移日，再定位到紐約時區，正確跨越夏令時間。
        local_naive = local.tz_localize(None)
        candidate = local_naive.normalize().replace(
            hour=start_hour, minute=start_minute, second=0, microsecond=0, nanosecond=0
        )
        if candidate < local_naive:
            candidate += np.timedelta64(1, "D")
        while candidate.day_name() in ("Friday", "Saturday"):
            candidate += np.timedelta64(1, "D")
        return candidate.tz_localize("America/New_York").tz_convert("UTC")

    def snapshot(self, ctx, reference_key, entry_time):
        # [D2] [D4] [D5] [D7] 純記錄：本根與前一完整 M30 的原值及平台取整值。
        snap = {}
        for name, current in self.current_values.items():
            previous = None if self.previous_values is None else self.previous_values[name]
            snap[name] = float(current) if math.isfinite(current) else None
            snap[name + "_r"] = ctx.round_price(current) if math.isfinite(current) else None
            snap[name + "_prev"] = (
                float(previous) if previous is not None and math.isfinite(previous) else None
            )
            snap[name + "_prev_r"] = (
                ctx.round_price(previous)
                if previous is not None and math.isfinite(previous) else None
            )
        reference = self.current_values[reference_key]
        previous_reference = (
            None if self.previous_values is None else self.previous_values[reference_key]
        )
        snap["reference"] = reference
        snap["reference_r"] = ctx.round_price(reference)
        snap["reference_prev"] = (
            previous_reference
            if previous_reference is not None and math.isfinite(previous_reference) else None
        )
        snap["reference_prev_r"] = (
            ctx.round_price(previous_reference)
            if previous_reference is not None and math.isfinite(previous_reference) else None
        )
        snap["signal_time"] = str(ctx.now)
        snap["scheduled_entry_time"] = str(entry_time)            # [F1] [F2]
        snap["entry_month"] = entry_time.month
        return snap

    def on_bar(self, ctx):
        if ctx.timeframe != "M15":                               # [D1] 固定判定週期。
            raise ValueError("此策略的判定週期固定為 M15")
        p = self.params
        data = ctx.bars("M15", self.lookback)                     # [D6]
        if len(data) == 0:
            return None
        close_times = data["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.last_m15_close is None else int(
            np.searchsorted(close_times, self.last_m15_close, side="right")
        )
        if start == len(close_times):
            return None
        close_times = close_times[start:]
        open_times = data["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
        quotes = {
            side + "_" + field: data[side + "_" + field].to_numpy(dtype=float)[start:]
            for side in ("bid", "ask")
            for field in ("open", "high", "low", "close")
        }
        # [D2] 各 M15 先分別計算中間價，再合成，指標內部保留原值。
        mid = {
            field: (quotes["bid_" + field] + quotes["ask_" + field]) / 2
            for field in ("open", "high", "low", "close")
        }
        completed = False
        for row in range(len(close_times)):                     # [D6] 只走新收盤資料。
            open_time = open_times[row]
            close_time = close_times[row]
            self.last_m15_close = close_time
            if close_time - open_time != self.m15_duration:      # [D1] 完整 M15。
                self.pending_open_time = None
                self.pending_close_time = None
                self.pending_prices = None
                continue
            minute_time = open_time.astype("datetime64[m]")
            first_half = (
                open_time == minute_time
                and int(minute_time.astype("int64")) % p["bar_minutes"] == 0
            )
            if first_half:                                      # [D1] UTC 整點及半點起算。
                self.pending_open_time = open_time
                self.pending_close_time = close_time
                self.pending_prices = (
                    float(mid["open"][row]), float(mid["high"][row]), float(mid["low"][row])
                )
                continue
            first_prices = self.pending_prices
            adjacent = (
                first_prices is not None
                and open_time == self.pending_close_time
                and close_time - self.pending_open_time == self.m30_duration
            )
            self.pending_open_time = None
            self.pending_close_time = None
            self.pending_prices = None
            if not adjacent:
                continue
            self.advance_m30(                                   # [D1] [D2] [D7]
                first_prices[0],
                float(np.maximum(first_prices[1], mid["high"][row])),
                float(np.minimum(first_prices[-1], mid["low"][row])),
                float(mid["close"][row]),
                float(quotes["bid_close"][row]),
                float(quotes["ask_close"][row]),
                close_time,
            )
            completed = True

        # [D1] 只在這根完整 M30 的收盤當次判定，不補發較早信號。
        if not completed or self.last_m30_close != ctx.now.to_datetime64():
            return None
        if ctx.position is not None:
            return None                                         # [S2] [X2] 固定止損止盈管理。

        values = self.current_values
        # [F3] 平移雲區、信號 ATR 與所需價格均須已建立且有限。
        required = (
            "open_px", "high", "low", "close", "span_a", "span_b",
            "cloud_upper", "cloud_lower", "atr", "bid_close", "ask_close",
        )
        if not all(math.isfinite(values[name]) for name in required):
            return None
        r = ctx.round_price
        atr_r = r(values["atr"])                                 # [D2] [F3]
        if atr_r <= 0:
            return None
        open_r = r(values["open_px"])
        close_r = r(values["close"])
        upper_r = r(values["cloud_upper"])
        lower_r = r(values["cloud_lower"])
        inside = lower_r <= open_r <= upper_r                    # [E3] 開盤包含邊界。
        long_signal = inside and close_r > upper_r               # [E1] [E3] 收盤嚴格穿出。
        short_signal = inside and close_r < lower_r              # [E2] [E3]
        if not (long_signal or short_signal):
            return None

        entry_time = self.scheduled_entry(ctx.now)               # [F2]
        if entry_time.month == p["excluded_month"]:              # [F1] UTC 入場月份。
            return None

        direction = "long" if long_signal else "short"
        sign = 1 if long_signal else -1
        reference_key = "ask_close" if long_signal else "bid_close"
        reference = values[reference_key]                        # [D7] 信號最後 M15 報價。
        stop_distance = p["stop_atr"] * values["atr"]             # [S1]
        target_distance = p["reward_ratio"] * stop_distance      # [X1]
        stop = reference - sign * stop_distance                  # [S2] 使用原值。
        target = reference + sign * target_distance              # [X2] 使用原值。
        snap = self.snapshot(ctx, reference_key, entry_time)
        # [E4] 信號收盤提交市價指令，由引擎在隨後第一根 M1 開盤執行。
        # [P1] 由平台基礎倉位乘以固定比例，不按交易歷史調整。
        return Open(
            direction, stop=stop, target=target,
            indicators=snap, size_factor=p["size_factor"],
        )
