"""日線支阻與日曆價位重合的反轉波段。"""

import math
from dataclasses import dataclass, field

import numpy as np

from fx.backtest.strategy import Open, PlaceOrder
from fx.indicators import atr_series


DEFAULTS = {
    "history_bars": 732,
    "swing_span": 2,
    "atr_period": 20,
    "stop_atr_multiple": 1,
    "overlap_atr_multiple": 0.5,
    "wick_body_ratio": 2,
    "opposite_wick_body_max": 1,
    "limit_entry": False,
    "limit_offset": 3,
    "limit_days": 1,
    "target_atr_multiple": 0.15,
    "base_fraction": 1,
}

# 基本信息固定的 EURUSD 點值，用來換算 E7 的價差。
EURUSD_PIP = float("0.0001")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def as_price(ctx, value):
    # [D1] 保存公式原值，使用平台取整值作條件比較。
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if math.isfinite(raw) else float("nan"))


@dataclass
class DailyBar:
    index: int
    open_time: np.datetime64
    close_time: np.datetime64
    period: tuple[int, int]
    mid_open: Price
    high: Price
    low: Price
    close: Price
    atr: Price
    anchors: dict = field(default_factory=dict)
    touches: dict = field(default_factory=dict)


@dataclass
class Swing:
    index: int
    price: Price
    breakout: int | None = None


@dataclass(frozen=True)
class Touch:
    index: int
    swing: Swing
    breakout: int
    lower: Price
    upper: Price
    threshold: Price
    paired: tuple[str, ...]

    def priority(self):
        # [E5] 依轉換、結構擺點、觸區根的先後順序取最新。
        return self.breakout, self.swing.index, self.index


@dataclass(frozen=True)
class Setup:
    touch: Touch
    reverse_swing: Swing
    extreme: Price
    stop: Price
    target: Price
    patterns: tuple[str, ...]


class SwingBook:
    def __init__(self):
        self.by_index = {}
        self.by_price = []
        self.levels = np.empty(0, dtype=float)

    def add(self, swing):
        # [D3] 保留擺點時間順序，另外按價位索引轉換區間。
        slot = int(self.levels.searchsorted(swing.price.rounded))
        self.by_index[swing.index] = swing
        self.by_price.insert(slot, swing)
        self.levels = np.insert(self.levels, slot, swing.price.rounded)

    def expire(self, first_center):
        # [D3] 擺點的左翼也須留在窗口內。
        while self.by_index:
            index = next(iter(self.by_index))
            if index >= first_center:
                break
            swing = self.by_index.pop(index)
            left = int(self.levels.searchsorted(swing.price.rounded))
            slot = self.by_price.index(swing, left)
            self.by_price.pop(slot)
            self.levels = np.delete(self.levels, slot)

    def between(self, lower, upper, lower_side, upper_side):
        left = self.levels.searchsorted(lower, side=lower_side)
        right = self.levels.searchsorted(upper, side=upper_side)
        return self.by_price[left:right]


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if name == "limit_entry":
                if not isinstance(value, bool):
                    raise ValueError("limit_entry 只接受布林值")
            elif (isinstance(value, bool) or not isinstance(value, (int, float))
                  or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.params = dict(DEFAULTS)
        self.params["limit_entry"] = params.get("limit_entry", DEFAULTS["limit_entry"])
        self.bars = {}
        self.last_index = -1
        self.last_close_time = None
        self.high_swings = SwingBook()
        self.low_swings = SwingBook()
        self.calendar_period = None
        self.quarter_open = None
        self.year_open = None
        self.year_high = None
        self.year_low = None
        self.previous_year_range = None

    def update_calendar(self, ctx, bar, first_bar):
        # [D4] 日曆錨取季開盤、年開盤及上年高低價。
        # [D5] 累計公曆區間。窗口內仍有期首之前的 D1 才能引用該期。
        year, quarter = bar.period
        if self.calendar_period != bar.period:
            self.quarter_open = bar.mid_open
        old_year = None if self.calendar_period is None else self.calendar_period[0]
        if old_year != year:
            self.previous_year_range = None
            if old_year == year - 1:
                self.previous_year_range = {
                    "prior_year_high": as_price(ctx, self.year_high),
                    "prior_year_low": as_price(ctx, self.year_low),
                }
            self.year_open = bar.mid_open
            self.year_high, self.year_low = bar.high.raw, bar.low.raw
        else:
            self.year_high = np.maximum(self.year_high, bar.high.raw)
            self.year_low = np.minimum(self.year_low, bar.low.raw)
        self.calendar_period = (year, quarter)

        anchors = {}
        if first_bar.period < bar.period:
            anchors["quarter_open"] = self.quarter_open
        if first_bar.period[0] < year:
            anchors["year_open"] = self.year_open
        if first_bar.period[0] < year - 1 and self.previous_year_range is not None:
            anchors.update(self.previous_year_range)
        bar.anchors = {name: value for name, value in anchors.items() if math.isfinite(value.raw)}

    def update_breakouts(self, bar, previous):
        # [D8] 擺動高點突破轉支撐，擺動低點跌破轉阻力。
        # [D9] 只更新本次收盤穿越的價位。先處理當根收盤，再登記新確認的擺點。
        if previous is None:
            return
        before, current = previous.close.rounded, bar.close.rounded
        if not math.isfinite(current):
            for book in (self.high_swings, self.low_swings):
                for swing in book.by_index.values():
                    swing.breakout = None
        elif current > before:
            for swing in self.high_swings.between(before, current, "left", "left"):
                swing.breakout = bar.index
            for swing in self.low_swings.between(before, current, "left", "left"):
                swing.breakout = None
        elif current < before:
            for swing in self.low_swings.between(current, before, "right", "right"):
                swing.breakout = bar.index
            for swing in self.high_swings.between(current, before, "right", "right"):
                swing.breakout = None

    def confirm_swings(self, bar, first_center):
        # [D3] 右側最後一根收盤後才確認，平頂、平底均不成立。
        span = self.params["swing_span"]
        index = bar.index - span
        if index < first_center:
            return
        center = self.bars[index]
        neighbors = [self.bars[i] for i in range(index - span, bar.index + 1) if i != index]
        if all(center.high.rounded > other.high.rounded for other in neighbors):
            self.high_swings.add(Swing(index, center.high))
        if all(center.low.rounded < other.low.rounded for other in neighbors):
            self.low_swings.add(Swing(index, center.low))

    def find_touches(self, ctx, bar, book, threshold):
        # [D9] 只用在本根之前已突破或跌破、且回測到前收仍站穩的結構。
        # [D10] 至少有一條日曆錨與結構價配對才形成區域。
        # [D11] 價位索引的預選放寬一點以涵蓋取整誤差，再按精確門檻配對。
        width = threshold.rounded + EURUSD_PIP
        matches = {}
        for name, anchor in bar.anchors.items():
            window_low = ctx.round_price(anchor.raw - width)
            window_high = ctx.round_price(anchor.raw + width)
            nearby = book.between(window_low, window_high, "left", "right")
            for swing in nearby:
                if swing.breakout is None:
                    continue
                distance = as_price(ctx, abs(swing.price.raw - anchor.raw))
                if distance.rounded <= threshold.rounded:
                    matches.setdefault(swing.index, (swing, []))[1].append(name)

        touches = []
        for swing, names in matches.values():
            values = [swing.price.raw, *(bar.anchors[name].raw for name in names)]
            lower, upper = as_price(ctx, min(values)), as_price(ctx, max(values))
            # [E5] 觸區用本根高低價，包含區間邊界。
            if bar.high.rounded >= lower.rounded and bar.low.rounded <= upper.rounded:
                touches.append(Touch(bar.index, swing, swing.breakout, lower, upper, threshold, tuple(names)))
        return touches

    def collect_new(self, ctx, data):
        if data.empty:
            return False
        close_times = data["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        if self.last_close_time is not None:
            first_new = int(close_times.searchsorted(self.last_close_time, side="right"))
        if first_new == len(data):
            return False

        # [D5] 先移到收盤前一分鐘，再按紐約本地日期取得年、季。
        opens = data["open_time"].to_numpy(dtype="datetime64[ns]")
        close_before = data["close_time"].iloc[first_new:] - np.timedelta64(1, "m")
        labels = close_before.dt.tz_convert("America/New_York").dt
        years, quarters = labels.year.to_numpy(), labels.quarter.to_numpy()

        # [D1] 使用各欄位的買賣中間價。
        # [D6] 波動尺度採日線 SMA ATR。
        # [D7] SMA ATR 使用含前收的完整 TR，供當前與前一根各自取值。
        period = self.params["atr_period"]
        atr_start = max(0, first_new - period)
        mid = {}
        for name in ("high", "low", "close"):
            bid = data[f"bid_{name}"].to_numpy()[atr_start:]
            ask = data[f"ask_{name}"].to_numpy()[atr_start:]
            mid[name] = (bid + ask) * 0.5
        bid_open = data["bid_open"].to_numpy()[first_new:]
        ask_open = data["ask_open"].to_numpy()[first_new:]
        mid_open = (bid_open + ask_open) * 0.5
        atr_values = atr_series(mid["high"], mid["low"], mid["close"], period, method="sma")

        history, span = self.params["history_bars"], self.params["swing_span"]
        for row in range(first_new, len(data)):
            index = self.last_index + 1
            newest, atr_row = row - first_new, row - atr_start
            bar = DailyBar(
                index, opens[row], close_times[row], (int(years[newest]), int(quarters[newest])),
                as_price(ctx, mid_open[newest]), as_price(ctx, mid["high"][atr_row]),
                as_price(ctx, mid["low"][atr_row]), as_price(ctx, mid["close"][atr_row]),
                as_price(ctx, atr_values[atr_row]),
            )
            self.bars[index] = bar
            first = max(0, index - history + 1)
            self.bars.pop(first - 1, None)
            older = self.bars.get(index - 2)
            if older is not None:
                older.anchors.clear()
                older.touches.clear()
            self.high_swings.expire(first + span)
            self.low_swings.expire(first + span)
            self.update_calendar(ctx, bar, self.bars[first])

            # [E5] 保留這根的觸區候選，下一根只能用這次已建立的價位和 ATR。
            # [F1] 無可用的正 ATR 或日曆錨時不建立觸區。
            if row >= len(data) - 2 and bar.atr.rounded > 0 and bar.anchors:
                threshold = as_price(ctx, bar.atr.raw * self.params["overlap_atr_multiple"])
                bar.touches["long"] = self.find_touches(ctx, bar, self.high_swings, threshold)
                bar.touches["short"] = self.find_touches(ctx, bar, self.low_swings, threshold)

            self.update_breakouts(bar, self.bars.get(index - 1))
            self.confirm_swings(bar, first + span)
            self.last_index = index

        self.last_close_time = close_times[-1]
        return True

    def reversal_patterns(self, ctx, bar, previous, is_long):
        # [E3] 原值計算實體、中值、影線及長度門檻，取整後才比較。
        o, c = bar.mid_open, bar.close
        op, cp = previous.mid_open, previous.close
        body = as_price(ctx, abs(c.raw - o.raw))
        upper = as_price(ctx, bar.high.raw - max(o.raw, c.raw))
        lower = as_price(ctx, min(o.raw, c.raw) - bar.low.raw)
        required_wick = as_price(ctx, body.raw * self.params["wick_body_ratio"])
        allowed_wick = as_price(ctx, body.raw * self.params["opposite_wick_body_max"])
        previous_mid = as_price(ctx, (op.raw + cp.raw) * 0.5)
        diagnostics = {
            "body": body, "upper_wick": upper, "lower_wick": lower,
            "required_wick": required_wick, "allowed_wick": allowed_wick,
            "body_mid_prev": previous_mid,
        }

        single, double = (), ()
        if is_long:
            if (body.rounded > 0 and lower.rounded >= required_wick.rounded
                    and upper.rounded <= allowed_wick.rounded):
                single = ("hammer",)
            if cp.rounded < op.rounded and c.rounded > o.rounded and o.rounded <= cp.rounded:
                if c.rounded >= op.rounded and (o.rounded < cp.rounded or c.rounded > op.rounded):
                    double += ("bullish_engulfing",)
                if previous_mid.rounded < c.rounded < op.rounded:
                    double += ("piercing",)
        else:
            if (body.rounded > 0 and upper.rounded >= required_wick.rounded
                    and lower.rounded <= allowed_wick.rounded):
                single = ("shooting_star",)
            if cp.rounded > op.rounded and c.rounded < o.rounded and o.rounded >= cp.rounded:
                if c.rounded <= op.rounded and (o.rounded > cp.rounded or c.rounded < op.rounded):
                    double += ("bearish_engulfing",)
                if op.rounded < c.rounded < previous_mid.rounded:
                    double += ("dark_cloud_cover",)
        return single, double, diagnostics

    def select_setup(self, ctx, data, bar, touch_bar, book, direction, patterns, limit):
        is_long = direction == "long"
        allow_false_break = (is_long and touch_bar.index == bar.index - 1
                             and bar.close.rounded > bar.mid_open.rounded)
        touches = touch_bar.touches.get(direction, ())
        if not touches or not (patterns or allow_false_break):
            return None

        # [X1] 止盈設在反向擺點內側。
        # [X2] 先取信號時已確認、且位於觸區根之前的最新反向擺點。
        reverse = next((swing for swing in reversed(book.by_index.values()) if swing.index < touch_bar.index), None)
        if reverse is None:
            return None

        best, best_patterns = None, ()
        for touch in touches:
            if touch.swing.index not in book.by_index or reverse.index < touch.breakout:
                continue  # [D3] [X2] [F2]
            if is_long and not bar.close.rounded >= touch.lower.rounded:
                continue  # [E5]
            if not is_long and not bar.close.rounded <= touch.upper.rounded:
                continue  # [E5]
            names = patterns
            # [E3] 假跌破只用前根，兩根收盤都須收回同一結構價。
            level = touch.swing.price.rounded
            if (allow_false_break and touch_bar.low.rounded < level <= touch_bar.close.rounded
                    and bar.close.rounded >= level):
                names += ("false_breakdown",)
            if names and (best is None or touch.priority() > best.priority()):  # [E4] [E5]
                best, best_patterns = touch, names
        if best is None:
            return None

        # [S3] 同一觸區根的合格配對共用最新反向擺點，止損止盈也相同。
        first_index = bar.index + 1 - len(data)
        start = reverse.index + 1 - first_index
        name = "low" if is_long else "high"
        values = (data[f"bid_{name}"].to_numpy()[start:] + data[f"ask_{name}"].to_numpy()[start:]) * 0.5
        extreme = as_price(ctx, np.min(values) if is_long else np.max(values))
        sign = 1 if is_long else -1
        if is_long:
            stop = as_price(ctx, extreme.raw - bar.atr.raw * self.params["stop_atr_multiple"])  # [S1]
        else:
            stop = as_price(ctx, extreme.raw + bar.atr.raw * self.params["stop_atr_multiple"])  # [S2]
        target_distance = bar.atr.raw * self.params["target_atr_multiple"]
        target = as_price(ctx, reverse.price.raw - sign * target_distance)  # [X3]
        if not sign * stop.rounded < sign * target.rounded:  # [F2]
            return None
        if limit is not None and not sign * stop.rounded < sign * limit.rounded < sign * target.rounded:  # [F2]
            return None
        return Setup(best, reverse, extreme, stop, target, best_patterns)

    def snapshot(self, ctx, bar, previous, setup, highs, lows, diagnostics, direction):
        touch = setup.touch
        touched = self.bars[touch.index]
        turn = self.bars[touch.breakout]
        prior_turn = self.bars[touch.breakout - 1]
        prices = dict(diagnostics)
        for suffix, candle in (("", bar), ("_prev", previous), ("_touch", touched)):
            prices.update({
                f"mid_open{suffix}": candle.mid_open, f"high{suffix}": candle.high,
                f"low{suffix}": candle.low, f"close{suffix}": candle.close,
                f"atr{suffix}": candle.atr,
            })
        prices.update({
            "breakout_close": turn.close, "breakout_close_prev": prior_turn.close,
            "zone_lower": touch.lower, "zone_upper": touch.upper,
            "overlap_threshold": touch.threshold, "pullback_extreme": setup.extreme,
            "stop": setup.stop, "target": setup.target,
        })
        details = {
            "atr_method": "sma", "patterns": ", ".join(setup.patterns),
            "paired_anchors": ", ".join(touch.paired),
            "signal_close_time": str(bar.close_time), "touch_close_time": str(touched.close_time),
            "breakout_close_time": str(turn.close_time),
        }
        for name, anchor in touched.anchors.items():
            prices[name] = anchor
            prices[f"{name}_distance"] = as_price(ctx, abs(touch.swing.price.raw - anchor.raw))

        swing_operands = (
            ("swing_high", highs[0], "high"), ("swing_high_prev", highs[1], "high"),
            ("swing_low", lows[0], "low"), ("swing_low_prev", lows[1], "low"),
        )
        kind = "high" if direction == "long" else "low"
        swing_operands += (("structure", touch.swing, kind), ("target_swing", setup.reverse_swing, kind))
        span = self.params["swing_span"]
        for name, swing, side in swing_operands:
            prices[name] = swing.price
            details[f"{name}_time"] = str(self.bars[swing.index].open_time)
            for offset in range(1, span + 1):
                left, right = self.bars[swing.index - offset], self.bars[swing.index + offset]
                prices[f"{name}_left_{offset}"] = left.high if side == "high" else left.low
                prices[f"{name}_right_{offset}"] = right.high if side == "high" else right.low

        for index in range(touch.breakout + 1, touch.index):
            prices[f"hold_close_{index - touch.breakout}"] = self.bars[index].close
        for name, value in prices.items():
            details[name] = value.raw if math.isfinite(value.raw) else None
            details[f"{name}_r"] = value.rounded if math.isfinite(value.rounded) else None
        return details

    def on_bar(self, ctx):
        # [D1] 規則單固定 EURUSD 日線。
        if ctx.timeframe != "D1" or ctx.symbol != "EURUSD":
            return None
        data = ctx.bars("D1", self.params["history_bars"])
        if not self.collect_new(ctx, data):
            return None

        # [F1] [X3] 持倉交給原來的保護單，掛單由引擎先處理到期。
        if ctx.position is not None or ctx.order is not None or self.last_index < 1:
            return None
        bar, previous = self.bars[self.last_index], self.bars[self.last_index - 1]
        if not bar.atr.rounded > 0:  # [F1]
            return None

        # [D2] [E1] [E2] 兩側最近擺點必須同向嚴格抬升或下降。
        if len(self.high_swings.by_index) < 2 or len(self.low_swings.by_index) < 2:
            return None
        recent_highs = reversed(self.high_swings.by_index.values())
        recent_lows = reversed(self.low_swings.by_index.values())
        highs = next(recent_highs), next(recent_highs)
        lows = next(recent_lows), next(recent_lows)
        high_now, high_prev = (swing.price.rounded for swing in highs)
        low_now, low_prev = (swing.price.rounded for swing in lows)
        if high_now > high_prev and low_now > low_prev:
            direction, book, quote_side, offset_sign = "long", self.high_swings, "ask", -1
        elif high_now < high_prev and low_now < low_prev:
            direction, book, quote_side, offset_sign = "short", self.low_swings, "bid", 1
        else:
            return None

        single, double, diagnostics = self.reversal_patterns(ctx, bar, previous, direction == "long")
        # [E7] 回撤限價取信號根可成交側的收盤原值。
        limit = None
        if self.params["limit_entry"]:
            quotes = data[f"{quote_side}_close"].to_numpy()
            limit = as_price(ctx, quotes[-1] + offset_sign * self.params["limit_offset"] * EURUSD_PIP)

        # [E4] [E5] 單根只檢查當前根，雙根可以檢查兩根。
        current_setup = self.select_setup(ctx, data, bar, bar, book, direction, single + double, limit)
        previous_setup = self.select_setup(ctx, data, bar, previous, book, direction, double, limit)
        setups = [setup for setup in (current_setup, previous_setup) if setup is not None]
        if not setups:  # [E8] 未觸區不追單。
            return None
        setup = max(setups, key=lambda candidate: candidate.touch.priority())  # [E5]
        indicators = self.snapshot(ctx, bar, previous, setup, highs, lows, diagnostics, direction)
        size_factor = self.params["base_fraction"]  # [P1]
        if limit is not None:
            reference, reference_prev = as_price(ctx, quotes[-1]), as_price(ctx, quotes[-2])
            indicators.update({
                "limit_reference": reference.raw, "limit_reference_r": reference.rounded,
                "limit_reference_prev": reference_prev.raw, "limit_reference_prev_r": reference_prev.rounded,
                "limit": limit.raw, "limit_r": limit.rounded,
            })
            # [E6] [E7] [E8] 按判定次數讓引擎撤銷未成交的回撤單。
            return PlaceOrder("limit", direction, limit.raw, setup.stop.raw, setup.target.raw,
                              size_factor=size_factor, expire_bars=self.params["limit_days"], indicators=indicators)
        # [E6] [E7] [X3] 保留保護價原值。引擎於可成交的 M1 開盤處理。
        return Open(direction, stop=setup.stop.raw, target=setup.target.raw,
                    size_factor=size_factor, indicators=indicators)
