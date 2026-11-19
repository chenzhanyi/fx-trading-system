"""RSI 雙信號 H4 趨勢做多策略；規則編號對應同目錄的規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "rsi_period": 14,
    "rsi_ema_period": 9,
    "rsi_mid": 50,
    "rsi_retest_peak": 56,
    "rsi_retest_low": 44,
    "rsi_retest_high": 55,
    "trend_period": 200,
    "exit_fast_period": 20,
    "exit_slow_period": 50,
    "atr_period": 14,
    "atr_multiplier": 1.5,
    "position_fraction": 1,
}

QUOTE_COLUMNS = (
    "bid_open", "bid_high", "bid_low", "bid_close",
    "ask_open", "ask_high", "ask_low", "ask_close",
)


class Strategy:
    title = "RSI 雙信號 H4 趨勢做多策略"

    def __init__(self, **params):
        # 參數表：全部固定；拒絕布林值、非數值及任何非預設值。
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            p[name] = default

        self.params = p
        # [D8] 初始化窗口及所有跨 K 線狀態均在構造時建立。
        self.warmup_bars = max(
            p["trend_period"],
            p["exit_fast_period"] + 1,
            p["exit_slow_period"] + 1,
            p["rsi_period"] + p["rsi_ema_period"] + 1,
            p["atr_period"] + 1,
        )
        self.initialized = False
        self.last_close_time = None
        self.last_mid_close = None
        self.ema_periods = {
            "trend": p["trend_period"],
            "fast": p["exit_fast_period"],
            "slow": p["exit_slow_period"],
            "rsi_ema": p["rsi_ema_period"],
        }
        self.ema_counts = {"trend": 0, "fast": 0, "slow": 0, "rsi_ema": 0}
        self.ema_sums = {"trend": 0, "fast": 0, "slow": 0, "rsi_ema": 0}
        self.ema_values = {"trend": None, "fast": None, "slow": None, "rsi_ema": None}
        self.rsi_changes = 0
        self.gain_sum = 0
        self.loss_sum = 0
        self.avg_gain = None
        self.avg_loss = None
        # [D4] 公式常數一百，由固定參數表的五十乘二表示，不增加參數。
        self.rsi_ceiling = DEFAULTS["rsi_mid"] * 2
        self.atr_changes = 0
        self.tr_sum = 0
        self.atr_value = None
        # [D7] 待回踩狀態只由已處理的 H4 更新。
        self.retest_pending = False
        self.values = {
            "close": None, "trend": None, "fast": None, "slow": None,
            "rsi": None, "rsi_ema": None, "atr": None,
        }
        self.rounded_values = {
            "close": None, "trend": None, "fast": None, "slow": None,
            "rsi": None, "rsi_ema": None, "atr": None,
        }

    def advance_ema(self, name, value):
        # [D3] 只累積有效輸入；先取首批算術平均，再以原值遞推。
        if value is None or not math.isfinite(value):
            return None
        period = self.ema_periods[name]
        if self.ema_counts[name] < period:
            self.ema_sums[name] += value
            self.ema_counts[name] += 1
            if self.ema_counts[name] == period:
                self.ema_values[name] = self.ema_sums[name] / period
        else:
            previous = self.ema_values[name]
            self.ema_values[name] = previous + 2 / (period + 1) * (value - previous)
        return self.ema_values[name]

    def advance_bar(self, ctx, close_px, high_px, low_px, thresholds_r):
        # [D8] 保留相鄰兩根實際遞推結果，不以新窗口重算前值。
        p = self.params
        previous = self.values
        previous_r = self.rounded_values
        current = {
            "close": close_px,
            "trend": self.advance_ema("trend", close_px),
            "fast": self.advance_ema("fast", close_px),
            "slow": self.advance_ema("slow", close_px),
            "rsi": None,
            "rsi_ema": None,
            "atr": None,
        }

        # [D4] 第一根收盤不產生變化；Wilder 種子、遞推及公式均用原值。
        if self.last_mid_close is not None:
            change = close_px - self.last_mid_close
            gain = max(change, 0)
            loss = max(-change, 0)
            period = p["rsi_period"]
            if self.rsi_changes < period:
                self.gain_sum += gain
                self.loss_sum += loss
                self.rsi_changes += 1
                if self.rsi_changes == period:
                    self.avg_gain = self.gain_sum / period
                    self.avg_loss = self.loss_sum / period
            else:
                self.avg_gain = (self.avg_gain * (period - 1) + gain) / period
                self.avg_loss = (self.avg_loss * (period - 1) + loss) / period
            if self.avg_gain is not None and self.avg_loss is not None:
                if self.avg_loss > 0:
                    current["rsi"] = self.rsi_ceiling - self.rsi_ceiling / (
                        1 + self.avg_gain / self.avg_loss
                    )
                elif self.avg_loss == 0 and self.avg_gain > 0:
                    current["rsi"] = self.rsi_ceiling
                elif self.avg_loss == 0 and self.avg_gain == 0:
                    current["rsi"] = p["rsi_mid"]

            # [D5] 首根 TR 須有前收盤；首批均值及後續 Wilder 遞推不取整。
            tr = max(
                high_px - low_px,
                abs(high_px - self.last_mid_close),
                abs(low_px - self.last_mid_close),
            )
            period = p["atr_period"]
            if self.atr_changes < period:
                self.tr_sum += tr
                self.atr_changes += 1
                if self.atr_changes == period:
                    self.atr_value = self.tr_sum / period
            else:
                self.atr_value = (self.atr_value * (period - 1) + tr) / period
            current["atr"] = self.atr_value

        # [D3] RSI EMA 以有效 RSI 值作獨立種子。
        current["rsi_ema"] = self.advance_ema("rsi_ema", current["rsi"])
        # [D2] 條件使用平台取整；不把取整結果寫回任何指標遞推值。
        current_r = {
            name: ctx.round_price(value)
            if value is not None and math.isfinite(value) else None
            for name, value in current.items()
        }

        # [D7] 按清除、建立、觸發的順序處理；不依持倉或入場過濾延後事件。
        # [E2] RSI EMA 在等待及觸發時均須嚴格高於中軸。
        pending_before = self.retest_pending
        retest_event = False
        rsi_r = current_r["rsi"]
        ema_r = current_r["rsi_ema"]
        if rsi_r is not None and ema_r is not None:
            if ema_r <= thresholds_r["rsi_mid"] or rsi_r < thresholds_r["rsi_retest_low"]:
                self.retest_pending = False
            elif rsi_r > thresholds_r["rsi_retest_peak"]:
                self.retest_pending = True
            elif (pending_before
                  and thresholds_r["rsi_retest_low"] <= rsi_r <= thresholds_r["rsi_retest_high"]):
                retest_event = True
                self.retest_pending = False

        self.last_mid_close = close_px
        self.values = current
        self.rounded_values = current_r
        return previous, previous_r, pending_before, retest_event

    def snapshot(self, ctx, previous, previous_r, thresholds, thresholds_r,
                 quotes, pending_before, retest_event, momentum, exit_cross):
        # 僅在發指令時記錄；快照不作任何交易條件的輸入。
        snap = {}
        for name, value in self.values.items():
            snap[name] = value
            snap[name + "_r"] = self.rounded_values[name]
            snap[name + "_prev"] = previous[name]
            snap[name + "_prev_r"] = previous_r[name]
        for name, value in thresholds.items():
            snap[name] = value
            snap[name + "_r"] = thresholds_r[name]
            snap[name + "_prev"] = value
            snap[name + "_prev_r"] = thresholds_r[name]
        for name, values in quotes.items():
            value = float(values[-1])
            prev_value = float(values[-2])
            snap[name] = value
            snap[name + "_r"] = ctx.round_price(value) if math.isfinite(value) else None
            snap[name + "_prev"] = prev_value
            snap[name + "_prev_r"] = ctx.round_price(prev_value) if math.isfinite(prev_value) else None
        snap["retest_pending_before"] = pending_before
        snap["retest_pending_after"] = self.retest_pending
        snap["retest_event"] = retest_event
        snap["momentum_event"] = momentum
        snap["exit_cross"] = exit_cross
        snap["initialized"] = self.initialized
        return snap

    def on_bar(self, ctx):
        # [D1] 固定 H4，不宣告可調優週期。
        if ctx.timeframe != "H4":
            raise ValueError("本策略的判定週期固定為 H4")
        # [D8] 未滿初始化根數時完全等待；完成後只取最近兩根。
        need = 2 if self.initialized else self.warmup_bars
        bars = ctx.bars("H4", need)
        if len(bars) < need:
            return None
        close_times = bars["close_time"].to_numpy()
        if self.last_close_time is not None and close_times[-1] <= self.last_close_time:
            return None

        # [D2] 一次轉成 NumPy，指標輸入為買賣價高、低、收各自的中間價。
        quotes = {name: bars[name].to_numpy(dtype=float) for name in QUOTE_COLUMNS}
        close_px = (quotes["bid_close"] + quotes["ask_close"]) / 2
        high_px = (quotes["bid_high"] + quotes["ask_high"]) / 2
        low_px = (quotes["bid_low"] + quotes["ask_low"]) / 2
        # [F2] 只檢查報價開高低收是否有限，不讀成交量。
        finite_quotes = np.logical_and.reduce([np.isfinite(values) for values in quotes.values()])
        p = self.params
        thresholds = {
            "rsi_mid": p["rsi_mid"],
            "rsi_retest_peak": p["rsi_retest_peak"],
            "rsi_retest_low": p["rsi_retest_low"],
            "rsi_retest_high": p["rsi_retest_high"],
            "atr_floor": 0,
        }
        thresholds_r = {name: ctx.round_price(value) for name, value in thresholds.items()}

        # [D8] 僅首次重放初始化窗口；其後只推進未處理的已收盤 H4。
        latest = None
        for index in range(len(close_times)):
            close_time = close_times[index]
            if self.last_close_time is not None and close_time <= self.last_close_time:
                continue
            latest = self.advance_bar(
                ctx, float(close_px[index]), float(high_px[index]), float(low_px[index]), thresholds_r
            )
            self.last_close_time = close_time
        self.initialized = True
        if latest is None:
            return None
        # [D9] 沿用平台 UTC H4 邊界，跨日、跨週保留狀態，沒有鐘點過濾。
        # [D1] 只有本次剛收盤的最新一根可發出指令，不補歷史指令。
        if close_times[-1] != ctx.now:
            return None
        previous, previous_r, pending_before, retest_event = latest
        current_r = self.rounded_values

        # [D6] 前一根允許相等，本根必須嚴格越過；四端均已取整。
        # [E1] RSI 上穿自身 EMA，且本根 RSI EMA 嚴格高於中軸。
        momentum_ready = all(
            value is not None for value in (
                current_r["rsi"], current_r["rsi_ema"],
                previous_r["rsi"], previous_r["rsi_ema"],
            )
        )
        momentum = (
            momentum_ready
            and previous_r["rsi"] <= previous_r["rsi_ema"]
            and current_r["rsi"] > current_r["rsi_ema"]
            and current_r["rsi_ema"] > thresholds_r["rsi_mid"]
        )
        # [X1] 價格快 EMA 下穿慢 EMA；空倉時不保存出場事件。
        exit_ready = all(
            value is not None for value in (
                current_r["fast"], current_r["slow"], previous_r["fast"], previous_r["slow"],
            )
        )
        exit_cross = (
            exit_ready
            and previous_r["fast"] >= previous_r["slow"]
            and current_r["fast"] < current_r["slow"]
        )
        position = ctx.position
        # [X3] 有多單時整筆平倉優先；發出平倉後本次不開倉。
        if position is not None:
            if position.direction == "long" and exit_cross:
                snap = self.snapshot(
                    ctx, previous, previous_r, thresholds, thresholds_r,
                    quotes, pending_before, retest_event, momentum, exit_cross,
                )
                return Close("價格快 EMA 下穿慢 EMA", indicators=snap, fraction=1)
            # [S3] 未出現出場交叉時沿用初始止損，不隨 ATR 改動。
            return None

        # [E3] 僅空倉且無掛單時，將本根任一入場事件合併為一條做多指令。
        if ctx.order is not None or not (momentum or retest_event):
            return None
        # [F2] 必須存在剛收盤的 H4，且該根買賣價開高低收全部有限。
        if not bool(finite_quotes[-1]):
            return None
        # [F3] 本根所用指標及交叉所用前值均可計算；未使用前根趨勢 EMA。
        if (not self.initialized
                or not all(value is not None for value in current_r.values())
                or not all(previous_r[name] is not None for name in ("rsi", "rsi_ema", "fast", "slow"))
                or current_r["atr"] <= thresholds_r["atr_floor"]):
            return None
        # [F1] 本根中間價收盤須嚴格高於趨勢 EMA。
        if current_r["close"] <= current_r["trend"]:
            return None

        snap = self.snapshot(
            ctx, previous, previous_r, thresholds, thresholds_r,
            quotes, pending_before, retest_event, momentum, exit_cross,
        )
        # [S1] ATR 倍數決定初始止損距離。
        # [S2] 使用信號賣價收盤及 ATR 原值，止損價格不取整。
        stop = float(quotes["ask_close"][-1]) - p["atr_multiplier"] * self.values["atr"]
        snap["initial_stop"] = stop
        # [X2] 不設固定止盈。
        # [P1] 平台基礎倉位乘固定比例，策略不另行計算手數。
        return Open(
            "long", stop=stop, target=None, indicators=snap, size_factor=p["position_fraction"]
        )
