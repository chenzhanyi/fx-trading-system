"""RSI 轉向與前週極值突破掛單；僅實現同目錄規則單。"""

import numpy as np

from fx.backtest.strategy import CancelOrder, Close, PlaceOrder


DEFAULTS = {
    "signal_minutes": 30,
    "rsi_period": 14,
    "atr_period": 14,
    "entry_offset": 0.1,
    "stop_atr_mult": 2.9,
    "target_atr_mult": 4.8,
    "order_lifetime_minutes": 270,
    "week_start_hour": 18,
    "friday_close_hour": 15,
    "position_fraction": 1,
}

# [D2] [E4] 十進制的百分比尺度與基本信息的一點價格，均非可調參數。
DECIMAL_BASE = len("0123456789")
RSI_SCALE = DECIMAL_BASE ** 2
POINT_PRICE = DECIMAL_BASE ** -2
LOCAL_ZONE = "America/New_York"


class Strategy:
    title = "RSI 轉向與前週極值突破掛單"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            p[name] = default
        self.params = p

        # [D1] 僅保存已見的 M15、待合成首半段及最近訊號 K 線。
        self.signal_span = np.timedelta64(p["signal_minutes"], "m")
        self.m15_span = self.signal_span / 2
        self.last_m15_close_time = None
        self.latest_m15 = None
        self.previous_m15 = None
        self.partial_signal = None
        self.latest_signal = None
        self.previous_signal = None

        # [D2] Wilder RSI 的首次種子及其後的遞推狀態。
        self.rsi_changes = 0
        self.gain_sum = 0.0
        self.loss_sum = 0.0
        self.average_gain = None
        self.average_loss = None
        self.rsi_value = None
        self.rsi_prev = None
        self.rsi_prev2 = None

        # [D3] Wilder ATR；首根 TR 也計入種子。
        self.tr_count = 0
        self.tr_sum = 0.0
        self.atr_value = None
        self.atr_prev = None

        # [D4] [D5] 當週逐根累積，前週封存；首個不完整觀測週不可用。
        self.week_start = None
        self.week_end = None
        self.week_complete = False
        self.week_high = None
        self.week_low = None
        self.prior_high = None
        self.prior_low = None
        self.prior_high_prev = None
        self.prior_low_prev = None

        # [F5] 判定時鐘的交易週邊界，與按 M15 開盤時刻歸週的狀態分開。
        self.clock_week_start = None
        self.clock_week_end = None
        self.clock_week_cutoff = None
        self.decision_time = None
        self.decision_time_prev = None

        # [F3] [F5] [S2] [X2] 本張掛單的原始時間、絕對到期及鎖定價位。
        self.order_created_at = None
        self.order_original_expire_at = None
        self.order_expire_at = None
        self.order_week_cutoff = None
        self.order_basis = None
        self.order_atr = None
        self.order_stop = None
        self.order_target = None

        # [X4] 成交後延續原交易週截止義務，不隨日曆換日或跨週解除。
        self.position_entry_time = None
        self.position_week_cutoff = None

    def week_bounds(self, stamp):
        # [D5] [F5] [X4] 先在紐約的無時區日曆上算邊界，再各自本地化，保留夏令時間。
        local_wall = stamp.tz_convert(LOCAL_ZONE).tz_localize(None)
        sunday = local_wall.to_period("W-SAT").start_time.replace(
            hour=self.params["week_start_hour"]
        )
        if local_wall < sunday:
            sunday = sunday - np.timedelta64(1, "W")
        next_sunday = sunday + np.timedelta64(1, "W")
        friday = sunday.to_period("W-FRI").end_time.normalize().replace(
            hour=self.params["friday_close_hour"]
        )
        return (
            sunday.tz_localize(LOCAL_ZONE).tz_convert("UTC"),
            next_sunday.tz_localize(LOCAL_ZONE).tz_convert("UTC"),
            friday.tz_localize(LOCAL_ZONE).tz_convert("UTC"),
        )

    def roll_week(self, stamp):
        # [D4] [D5] 只封存緊接本週之前的一週；空週保持 None，不補虛構資料。
        start, end, cutoff = self.week_bounds(stamp)
        if (self.week_start is not None
                and start == self.week_end
                and self.week_complete):
            self.prior_high = self.week_high
            self.prior_low = self.week_low
        else:
            self.prior_high = None
            self.prior_low = None
        complete = self.week_start is not None or stamp == start
        self.week_start = start
        self.week_end = end
        self.week_complete = complete
        self.week_high = None
        self.week_low = None

    def accumulate_week(self, bar):
        # [D4] [D5] 所有極值只由已收盤 M15 更新，持倉或掛單時也不停止。
        stamp = bar["open_time"]
        self.prior_high_prev = self.prior_high
        self.prior_low_prev = self.prior_low
        if (self.week_start is None
                or stamp < self.week_start
                or stamp >= self.week_end):
            self.roll_week(stamp)
        if self.week_high is None:
            self.week_high = bar["high"]
            self.week_low = bar["low"]
        else:
            # [D6] 極值累積使用原值，取整不回寫。
            self.week_high = max(self.week_high, bar["high"])
            self.week_low = min(self.week_low, bar["low"])

    def collect_signal(self, bar):
        # [D1] UTC 午夜錨定；僅接受恰好覆蓋一整段的連續兩根 M15。
        start = bar["open_time"].tz_convert("UTC").floor(
            f"{self.params['signal_minutes']}min"
        )
        middle = start + self.m15_span
        end = start + self.signal_span
        if bar["open_time"] == start and bar["close_time"] == middle:
            self.partial_signal = bar
            return None
        first = self.partial_signal
        self.partial_signal = None
        if (first is None
                or first["open_time"] != start
                or first["close_time"] != middle
                or bar["open_time"] != middle
                or bar["close_time"] != end):
            return None
        return {
            "open_time": start,
            "close_time": end,
            "open_px": first["open_px"],
            "high": max(first["high"], bar["high"]),
            "low": min(first["low"], bar["low"]),
            "close": bar["close"],
        }

    def advance_indicators(self, signal):
        p = self.params
        previous = self.latest_signal
        close_px = signal["close"]

        # [D3] TR 及 Wilder ATR 初始化、遞推，跨休市沿用上一根實際訊號收盤。
        tr = signal["high"] - signal["low"]
        if previous is not None:
            tr = max(tr, abs(signal["high"] - previous["close"]),
                     abs(signal["low"] - previous["close"]))
        self.atr_prev = self.atr_value
        if self.tr_count < p["atr_period"]:
            self.tr_sum += tr
            self.tr_count += 1
            if self.tr_count == p["atr_period"]:
                self.atr_value = self.tr_sum / p["atr_period"]
        else:
            self.atr_value = (
                (p["atr_period"] - 1) * self.atr_value + tr
            ) / p["atr_period"]

        # [D2] 首次以指定個數的變化量平均初始化；此後只處理新訊號。
        if previous is not None:
            delta = close_px - previous["close"]
            gain = max(delta, 0)
            loss = max(-delta, 0)
            if self.rsi_changes < p["rsi_period"]:
                self.gain_sum += gain
                self.loss_sum += loss
                self.rsi_changes += 1
                if self.rsi_changes == p["rsi_period"]:
                    self.average_gain = self.gain_sum / p["rsi_period"]
                    self.average_loss = self.loss_sum / p["rsi_period"]
            else:
                self.average_gain = (
                    (p["rsi_period"] - 1) * self.average_gain + gain
                ) / p["rsi_period"]
                self.average_loss = (
                    (p["rsi_period"] - 1) * self.average_loss + loss
                ) / p["rsi_period"]
            if self.average_gain is not None:
                # [D2] 零漲跌邊界屬指標原值計算，不把取整值寫回平滑狀態。
                if self.average_loss == 0:
                    rsi = RSI_SCALE / 2 if self.average_gain == 0 else RSI_SCALE
                elif self.average_gain == 0:
                    rsi = 0.0
                else:
                    rsi = RSI_SCALE - RSI_SCALE / (
                        1 + self.average_gain / self.average_loss
                    )
                self.rsi_prev2 = self.rsi_prev
                self.rsi_prev = self.rsi_value
                self.rsi_value = rsi

        # [D1] [D2] [D3] 記錄原值，只保留遞推所需的最近訊號。
        self.previous_signal = previous
        self.latest_signal = signal

    def snapshot(self, ctx):
        # [D6] 核對快照獨立產生；判斷不讀取快照內的數值。
        raw = {
            "rsi": self.rsi_value,
            "rsi_prev": self.rsi_prev,
            "rsi_prev2": self.rsi_prev2,
            "atr": self.atr_value,
            "atr_prev": self.atr_prev,
            "week_high": self.prior_high,
            "week_high_prev": self.prior_high_prev,
            "week_low": self.prior_low,
            "week_low_prev": self.prior_low_prev,
            "zero": 0,
        }
        for suffix, bar in (("", self.latest_m15), ("_prev", self.previous_m15)):
            raw[f"bid_close{suffix}"] = None if bar is None else bar["bid_close"]
            raw[f"ask_close{suffix}"] = None if bar is None else bar["ask_close"]
        for suffix, signal in (("", self.latest_signal), ("_prev", self.previous_signal)):
            raw[f"signal_close{suffix}"] = None if signal is None else signal["close"]
        # [E4] 除前週極值外，也記錄兩個方向實際計算的障礙價及前一根的障礙價。
        offset = self.params["entry_offset"] * POINT_PRICE
        for suffix, high_px, low_px in (
            ("", self.prior_high, self.prior_low),
            ("_prev", self.prior_high_prev, self.prior_low_prev),
        ):
            raw[f"buy_price{suffix}"] = (
                None if high_px is None else ctx.round_price(high_px) + offset
            )
            raw[f"sell_price{suffix}"] = (
                None if low_px is None else ctx.round_price(low_px) - offset
            )
        snap = {}
        for name, value in raw.items():
            snap[name] = value
            snap[f"{name}_r"] = None if value is None else ctx.round_price(value)
        # [F3] [F5] [X4] 時間條件保留含時區的完整時刻，無價格取整。
        for name, stamp in (
            ("decision_time", self.decision_time),
            ("decision_time_prev", self.decision_time_prev),
            ("week_start", self.clock_week_start),
            ("week_cutoff", self.clock_week_cutoff),
            ("order_created_at", self.order_created_at),
            ("order_original_expire_at", self.order_original_expire_at),
            ("order_expire_at", self.order_expire_at),
            ("order_week_cutoff", self.order_week_cutoff),
            ("position_week_cutoff", self.position_week_cutoff),
        ):
            snap[name] = None if stamp is None else stamp.isoformat()
        # [S2] [X2] 鎖定的原值供核對；不以取整值替代引擎價位。
        snap["entry_basis"] = self.order_basis
        snap["locked_atr"] = self.order_atr
        snap["stop"] = self.order_stop
        snap["target"] = self.order_target
        return snap

    def on_bar(self, ctx):
        p = self.params
        now = ctx.now
        self.decision_time_prev = self.decision_time
        self.decision_time = now
        completed_now = False

        # [D1] 僅取規則單的兩根 M15；一次轉成數組，只推進新收盤資料。
        bars = ctx.bars("M15", 2)
        if len(bars):
            quotes = {
                f"{side}_{field}": bars[f"{side}_{field}"].to_numpy()
                for side in ("bid", "ask")
                for field in ("open", "high", "low", "close")
            }
            mid = {
                field: (quotes[f"bid_{field}"] + quotes[f"ask_{field}"]) / 2
                for field in ("open", "high", "low", "close")
            }
            open_times = bars["open_time"].to_numpy()
            close_times = bars["close_time"].to_numpy()
            for index in range(len(bars)):
                close_time = close_times[index]
                if (self.last_m15_close_time is not None
                        and close_time <= self.last_m15_close_time):
                    continue
                bar = {
                    "open_time": open_times[index],
                    "close_time": close_time,
                    "open_px": float(mid["open"][index]),
                    "high": float(mid["high"][index]),
                    "low": float(mid["low"][index]),
                    "close": float(mid["close"][index]),
                    "bid_close": float(quotes["bid_close"][index]),
                    "ask_close": float(quotes["ask_close"][index]),
                }
                self.accumulate_week(bar)                           # [D4] [D5]
                signal = self.collect_signal(bar)                    # [D1]
                if signal is not None:
                    self.advance_indicators(signal)                  # [D2] [D3]
                    completed_now = signal["close_time"] == now      # [E3]
                self.previous_m15 = self.latest_m15
                self.latest_m15 = bar
                self.last_m15_close_time = close_time

        # [F5] 跨週時才重算日曆邊界；週五至週日起點全程禁止建單。
        if (self.clock_week_start is None
                or now < self.clock_week_start
                or now >= self.clock_week_end):
            (self.clock_week_start, self.clock_week_end,
             self.clock_week_cutoff) = self.week_bounds(now)
        # [D5] 最末一根 M15 恰在週界收盤時，先依開盤歸入舊週，再封存舊週。
        if self.week_start is not None and now >= self.week_end:
            self.roll_week(now)
        allowed = self.clock_week_start <= now < self.clock_week_cutoff

        position = ctx.position
        order = ctx.order
        if position is None:
            self.position_entry_time = None
            self.position_week_cutoff = None
        elif self.position_entry_time != position.entry_time:
            # [X4] 先承接建單時的截止；只以已見入場時刻補足初始視圖的狀態。
            self.position_entry_time = position.entry_time
            self.position_week_cutoff = self.order_week_cutoff
            if self.position_week_cutoff is None:
                start, end, self.position_week_cutoff = self.week_bounds(position.entry_time)

        # [X3] [X4] 清倉義務優先於新訊號，暖機或缺資料也不能阻止。
        if position is not None:
            if now >= self.position_week_cutoff or not allowed:
                return Close("紐約週五截止清倉", indicators=self.snapshot(ctx), fraction=1)
            # [S3] 保留原止損，不追蹤、不推保本。
            # [X2] 保留原止盈，不因 RSI 轉向出場，不分批或每日清倉。
            return None                                             # [F1] [S3] [X2]

        if order is not None:
            cutoff = self.order_week_cutoff
            if cutoff is None:
                start, end, cutoff = self.week_bounds(order.signal_time)
            if now >= cutoff or not allowed:
                return CancelOrder("紐約週五截止撤單")              # [F5] [X4]
            if order.expire_at is not None and now >= order.expire_at:
                return CancelOrder("掛單存活時間屆滿")              # [F3] [F5]
            return None                                             # [F2] 不替換、不改價、不續期。

        # [E3] 訊號只在完成時使用一次；任何跳過均不保留待下次重試。
        # [F4] 新訊號、三個 RSI、初始化 ATR 及可用前週極值缺一不可。
        if (not completed_now or not allowed
                or self.rsi_value is None or self.rsi_prev is None or self.rsi_prev2 is None
                or self.atr_value is None
                or self.prior_high is None or self.prior_low is None):
            return None
        rounding = ctx.round_price
        atr_r = rounding(self.atr_value)                              # [D6] [F4]
        if atr_r <= rounding(0):
            return None
        r0 = rounding(self.rsi_value)                                # [D6] [E3]
        r1 = rounding(self.rsi_prev)
        r2 = rounding(self.rsi_prev2)
        if r0 > r1 and r1 < r2:
            direction = "long"                                     # [E1] [E3]
            basis = rounding(self.prior_high) + p["entry_offset"] * POINT_PRICE
            if rounding(self.latest_m15["ask_close"]) >= rounding(basis):
                return None                                         # [E4] 相等或越過即跳過。
            sign = 1
        elif r0 < r1 and r1 > r2:
            direction = "short"                                    # [E2] [E3]
            basis = rounding(self.prior_low) - p["entry_offset"] * POINT_PRICE
            if rounding(self.latest_m15["bid_close"]) <= rounding(basis):
                return None                                         # [E4]
            sign = -1
        else:
            return None                                             # [E3] 相等不構成轉向。

        # [S1] [S2] [X1] [X2] 以 B 與未取整 A 計算；等待、成交後都不搬移。
        locked_atr = self.atr_value
        stop = basis - sign * p["stop_atr_mult"] * locked_atr
        target = basis + sign * p["target_atr_mult"] * locked_atr       # [X1]

        # [F3] [F5] 真實經過時間的絕對有效期；M1 包含邊界的觸發交由引擎。
        original_expiry = now + np.timedelta64(p["order_lifetime_minutes"], "m")
        expiry = min(original_expiry, self.clock_week_cutoff)
        self.order_created_at = now
        self.order_original_expire_at = original_expiry
        self.order_expire_at = expiry
        self.order_week_cutoff = self.clock_week_cutoff
        self.order_basis = basis
        self.order_atr = locked_atr
        self.order_stop = stop
        self.order_target = target
        # [P1] 只使用固定的基礎倉位比例，不依方向、RSI 或盈虧調倉。
        return PlaceOrder(                                          # [E1] [E2] [E4] [P1]
            kind="stop", direction=direction, price=basis,
            stop=stop, target=target, size_factor=p["position_fraction"],
            expire_at=expiry, indicators=self.snapshot(ctx),
        )
