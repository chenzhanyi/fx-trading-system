"""XAUUSD 前日極值 Fib 突破；只實現同目錄規則單。

快照的 *_prev 是前一根已觀察 M1 的報價及當時參考線，僅供核對。
"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "fib_long_entry": 1.0,
    "fib_short_entry": 0.0,
    "fib_long_stop": 0.9,
    "fib_short_stop": 0.1,
    "fib_long_target": 1.25,
    "fib_short_target": -0.25,
    "est_utc_offset_hours": -5,
    "blocked_start_hour": 12,
    "blocked_end_hour": 18,
    "daily_attempt_limit": 1,
    "size_factor": 1.0,
}

D1_PRICE_FIELDS = ("bid_high", "ask_high", "bid_low", "ask_low")
M1_PRICE_FIELDS = (
    "bid_open", "ask_open", "bid_high", "ask_high",
    "bid_low", "ask_low", "bid_close", "ask_close",
)
TIME_FIELDS = ("open_time", "close_time")


class Strategy:
    title = "XAUUSD 前日極值 Fib 突破策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            p[name] = default

        self.params = p
        self.est_offset = np.timedelta64(p["est_utc_offset_hours"], "h")
        self.reference_id = None
        self.reference_open_time = None
        self.reference_values = None
        self.reference_rounded = None
        self.reference_usable = False
        self.attempts = 0
        self.monitor_start = None
        self.last_m1_close_time = None
        self.previous_sample = None
        self.entry_reference_id = None
        self.entry_levels = None

    def entry_time_allowed(self, stamp):
        # [D4] [F1] 固定 UTC 偏移；含窗口起始整點，排除結束整點。
        local_hour = (stamp.tz_convert("UTC") + self.est_offset).hour
        return not (
            self.params["blocked_start_hour"] <= local_hour
            < self.params["blocked_end_hour"]
        )

    def update_reference(self, ctx):
        # [D1] [F2] 僅取最近一根已收盤 D1。
        daily = ctx.bars("D1", 1)
        if len(daily) < 1 or "close_time" not in daily.columns:
            return False
        reference_id = daily["close_time"].to_numpy()[-1]
        if reference_id is None or reference_id != reference_id:
            return False

        if reference_id != self.reference_id:
            # [D3] 以 D1 收盤時間換日；舊監控結束，機會歸零。
            self.reference_id = reference_id
            self.reference_open_time = None
            self.reference_values = None
            self.reference_rounded = None
            self.reference_usable = False
            self.attempts = 0
            self.monitor_start = None

        # [D1] [D3] 同一根已收盤 D1 的線位不重算。
        if self.reference_values is not None:
            return self.reference_usable
        if any(name not in daily.columns for name in TIME_FIELDS + D1_PRICE_FIELDS):
            return False                                             # [F2]
        reference_open = daily["open_time"].to_numpy()[-1]
        if reference_open is None or reference_open != reference_open:
            return False                                             # [F2]
        quotes = np.array(
            [daily[name].to_numpy()[-1] for name in D1_PRICE_FIELDS],
            dtype=float,
        )
        if not np.isfinite(quotes).all():
            return False                                             # [F2]
        bid_high, ask_high, bid_low, ask_low = quotes
        high = float((bid_high + ask_high) / 2)                         # [D2]
        low = float((bid_low + ask_low) / 2)                            # [D2]
        span = high - low                                             # [D1]
        p = self.params
        values = {"h": high, "l": low}
        values["long_entry"] = low + p["fib_long_entry"] * span        # [D1] [E1]
        values["short_entry"] = low + p["fib_short_entry"] * span      # [D1] [E2]
        values["long_stop"] = low + p["fib_long_stop"] * span          # [S1]
        values["short_stop"] = low + p["fib_short_stop"] * span        # [S2]
        values["long_target"] = low + p["fib_long_target"] * span      # [X1]
        values["short_target"] = low + p["fib_short_target"] * span    # [X2]
        rounded = {name: ctx.round_price(value) for name, value in values.items()}
        self.reference_open_time = reference_open
        self.reference_values = values
        self.reference_rounded = rounded
        self.reference_usable = rounded["h"] > rounded["l"]           # [D2] [F2]
        return self.reference_usable

    def on_bar(self, ctx):
        now = ctx.now
        allowed_now = self.entry_time_allowed(now)                     # [D4] [F1]
        if ctx.position is not None or not allowed_now:
            self.monitor_start = None                                 # [D5]

        reference_usable = self.update_reference(ctx)                  # [D3]
        if ctx.position is not None:
            # [S3] [X3] 引擎保留入場原值止損止盈；跨窗口、換日均不改單或平倉。
            return None
        if not allowed_now or not reference_usable:
            return None                                               # [F1] [F2]
        if self.attempts >= self.params["daily_attempt_limit"]:
            return None                                               # [E5]
        if self.monitor_start is None:
            self.monitor_start = now                                  # [D5]

        # [D5] [F2] 只取當前已收盤 M1，並一次轉出各欄數組。
        minute = ctx.bars("M1", 1)
        if len(minute) < 1 or any(
            name not in minute.columns for name in TIME_FIELDS + M1_PRICE_FIELDS
        ):
            self.previous_sample = None
            return None                                               # [F2]
        open_time = minute["open_time"].to_numpy()[-1]
        close_time = minute["close_time"].to_numpy()[-1]
        if any(value is None or value != value for value in (open_time, close_time)):
            self.previous_sample = None
            return None                                               # [F2]
        if self.last_m1_close_time is not None and close_time <= self.last_m1_close_time:
            return None                                               # [D5] 同根不重複處理
        self.last_m1_close_time = close_time
        quotes = np.array(
            [minute[name].to_numpy()[-1] for name in M1_PRICE_FIELDS],
            dtype=float,
        )
        if not np.isfinite(quotes).all():
            self.previous_sample = None
            return None                                               # [F2]

        # 快照留存不參與判斷；啟用監控當次也留存，供下一根核對前值。
        sample = dict(self.reference_values)
        sample.update((name, float(value)) for name, value in zip(M1_PRICE_FIELDS, quotes))
        previous = self.previous_sample
        self.previous_sample = sample

        if (open_time < self.reference_id or open_time < self.monitor_start
                or not self.entry_time_allowed(open_time)):
            return None                                               # [F2] [D5]

        levels_r = self.reference_rounded
        r = ctx.round_price
        long_touch = r(sample["ask_high"]) >= levels_r["long_entry"]    # [D2] [E3]
        short_touch = r(sample["bid_low"]) <= levels_r["short_entry"]   # [D2] [E4]
        if not (long_touch or short_touch):
            return None                                               # [E5]

        # [E5] 首次合資格觸價即消耗；方向不明、F3 失敗、引擎拒絕均不重試。
        attempts_before = self.attempts
        monitoring_since = self.monitor_start
        self.attempts += 1
        self.monitor_start = None                                     # [D5]

        direction = None
        if long_touch and not short_touch:
            direction = "long"                                        # [E6]
        elif short_touch and not long_touch:
            direction = "short"                                       # [E6]
        else:
            long_at_start = r(sample["ask_open"]) >= levels_r["long_entry"]   # [E6]
            short_at_start = r(sample["bid_open"]) <= levels_r["short_entry"]  # [E6]
            if long_at_start != short_at_start:
                direction = "long" if long_at_start else "short"       # [E6]
        if direction is None:
            return None                                               # [E6]

        stop_key = f"{direction}_stop"
        target_key = f"{direction}_target"
        if direction == "long":
            close_r = r(sample["ask_close"])
            inside = levels_r[stop_key] < close_r < levels_r[target_key]  # [F3]
        else:
            close_r = r(sample["bid_close"])
            inside = levels_r[target_key] < close_r < levels_r[stop_key]  # [F3]
        if not inside:
            return None                                               # [F3] [E5]

        # 僅記錄：所有價格比較的原值、取整值及前一根值。
        snapshot = {}
        for name, value in sample.items():
            snapshot[name] = value
            snapshot[f"{name}_r"] = r(value)
            prior = None if previous is None else previous[name]
            snapshot[f"{name}_prev"] = prior
            snapshot[f"{name}_prev_r"] = None if prior is None else r(prior)
        snapshot.update({
            "reference_open_time": self.reference_open_time.isoformat(),
            "reference_close_time": self.reference_id.isoformat(),
            "signal_open_time": open_time.isoformat(),
            "signal_close_time": close_time.isoformat(),
            "decision_time": now.isoformat(),
            "monitor_start": monitoring_since.isoformat(),
            "attempts_before": attempts_before,
            "attempts_after": self.attempts,
        })

        # [S3] [X3] 獨立保留提交時線位；新參考日只改新增入場的線位。
        self.entry_reference_id = self.reference_id
        self.entry_levels = dict(self.reference_values)
        return Open(
            direction=direction,                                      # [D5] [E6]
            stop=self.entry_levels[stop_key],                          # [S1] [S2] 原值
            target=self.entry_levels[target_key],                      # [X1] [X2] 原值
            indicators=snapshot,
            size_factor=self.params["size_factor"],                    # [P1]
        )
