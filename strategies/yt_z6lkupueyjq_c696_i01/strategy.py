"""EURUSD 日線順勢價值區與雙問入場。"""
from dataclasses import dataclass
from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "structure_bars": 120,
    "swing_span": 2,
    "ma_period": 50,
    "atr_period": 20,
    "touch_atr": 0.10,
    "ma_prior_tests": 2,
    "flip_tests": 3,
    "close_tail": 0.20,
    "size_bars": 3,
    "size_ratio": 1.0,
    "stop_atr": 1.0,
    "target_atr": 0.15,
}
RANGES = {
    "close_tail": (DEFAULTS["close_tail"] * 0.5, DEFAULTS["close_tail"]),
    "size_bars": (2, DEFAULTS["size_bars"]),
}


class Price(NamedTuple):
    raw: float
    rounded: float


@dataclass(frozen=True)
class Day:
    index: int
    high: Price
    low: Price
    close: Price
    bid_close: Price
    ask_close: Price
    atr: Price
    tolerance: Price
    ma: Price
    ma_lower: Price
    ma_upper: Price
    ma_tests: tuple[bool, bool]
    span: Price


@dataclass(frozen=True)
class Swing:
    center: Day
    confirmation: int
    price: Price
    initial_role: str


@dataclass
class Flip:
    lows: tuple[Swing, ...]
    slope: float
    break_day: Day | None = None
    break_line: Price | None = None

    def value_at(self, index):
        first = self.lows[0]
        return first.price.raw + (index - first.center.index) * self.slope


class Candidate(NamedTuple):
    kind: int
    lines: tuple[Price, ...]
    centers: tuple[int, ...]
    distance: Price
    overlap: Price | None = None


def price(value, rounding):
    raw = float(value)
    return Price(raw, rounding(raw))


def record(snapshot, **prices):
    for name, value in prices.items():
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


# [D5] 當根價位測試，所有邊界均包含等號。
def touches(is_long, high, low, close, level, lower, upper):
    on_side = close.rounded >= level.rounded if is_long else close.rounded <= level.rounded
    return high.rounded >= lower.rounded and low.rounded <= upper.rounded and on_side


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            lower, upper = RANGES.get(name, (default, default))
            if (not isinstance(value, (int, float, np.integer, np.floating))
                    or isinstance(value, (bool, np.timedelta64)) or not lower <= value <= upper):
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            if isinstance(default, int) and value != int(value):
                raise ValueError(f"{name} 必須是整數")
            values[name] = type(default)(value)
        self.params = values
        self.last_close_time = None
        self.signal = None
        self.days = {}
        self.swing_highs = []
        self.swing_lows = []
        self.levels = {}
        self.different_close = None
        self.ma_starts = ([], [])
        self.flips = []

    def reset_history(self):
        self.last_close_time = None
        self.signal = None
        self.days.clear()
        self.swing_highs.clear()
        self.swing_lows.clear()
        self.levels.clear()
        self.different_close = None
        for starts in self.ma_starts:
            starts.clear()
        self.flips.clear()

    def add_day(self, rounding, high, low, close, bid, ask, ma, previous_ma, previous_close, atr):
        # [D1] [D5] [D6] 公式以原值求值，比大小用各自的取整值。
        tolerance = price(atr * self.params["touch_atr"], rounding)
        high, low, close = (price(value, rounding) for value in (high, low, close))
        average = price(ma, rounding)
        lower = price(ma - tolerance.raw, rounding)
        upper = price(ma + tolerance.raw, rounding)
        previous = self.signal
        if previous is None:
            prev_ma_r = rounding(float(previous_ma))
            prev_close_r = rounding(float(previous_close))
        else:
            prev_ma_r = previous.ma.rounded
            prev_close_r = previous.close.rounded
        # [D8] 均線多空測試及前一根收盤位置。
        long_test = (touches(True, high, low, close, average, lower, upper)
                     and prev_close_r >= prev_ma_r and low.rounded >= lower.rounded)
        short_test = (touches(False, high, low, close, average, lower, upper)
                      and prev_close_r <= prev_ma_r and high.rounded <= upper.rounded)
        index = 0 if previous is None else previous.index + 1
        if previous is not None:
            self.advance_history(index - self.params["structure_bars"], rounding)
        self.signal = Day(index, high, low, close, price(bid, rounding), price(ask, rounding),
                          price(atr, rounding), tolerance, average, lower, upper,
                          (long_test, short_test), price(high.raw - low.raw, rounding))
        self.days[index] = self.signal

    def advance_history(self, floor, rounding):
        # [D2] 當根信號進入歷史窗時才更新歷史結構。
        day = self.signal
        previous = self.days.get(day.index - 1)
        self.days.pop(floor - 1, None)
        # [D7] 相等時可用最近一次不同的收盤判定角色。
        if previous is not None and previous.close.rounded != day.close.rounded:
            self.different_close = previous
        # [D8] 記錄測試段的起點。窗首的那段在入場判定時計數。
        for side, starts in enumerate(self.ma_starts):
            if day.ma_tests[side] and (previous is None or not previous.ma_tests[side]):
                starts.append(day.index)
            if starts and starts[0] <= floor:
                starts.pop(0)

        # [D3] 左右兩側須全部在歷史窗內，過期擺點按中心根移除。
        span = self.params["swing_span"]
        earliest_center = floor + span
        for swings in (self.swing_highs, self.swing_lows):
            if swings and swings[0].center.index < earliest_center:
                expired = swings.pop(0)
                key = expired.price.rounded
                if self.levels.get(key) is expired:
                    self.levels.pop(key)  # [D7]

        # [D9] 已確認的組合只以本次進窗的收盤推進跌破或失效。
        self.flips = [flip for flip in self.flips
                      if flip.lows[0].center.index >= earliest_center
                      and self.advance_flip(flip, day, rounding)]

        left_edge = day.index - 2 * span
        if left_edge < max(0, floor):
            return
        center = self.days[day.index - span]
        neighbors = [self.days[index] for index in range(left_edge, day.index + 1)
                     if index != center.index]
        # [D3] [D7] 先登記高點，讓同根同取整價的低點覆蓋它。
        if all(center.high.rounded > other.high.rounded for other in neighbors):
            swing = Swing(center, day.index, center.high, "resistance")
            self.swing_highs.append(swing)
            self.levels[swing.price.rounded] = swing
        if all(center.low.rounded < other.low.rounded for other in neighbors):
            swing = Swing(center, day.index, center.low, "support")
            self.swing_lows.append(swing)
            self.levels[swing.price.rounded] = swing
            self.confirm_flip(day.index, rounding)

    def advance_flip(self, flip, day, rounding):
        # [D9] 首次向下穿越後，只在嚴格向上穿越時失效。
        line = price(flip.value_at(day.index), rounding)
        if flip.break_day is not None:
            return day.close.rounded <= line.rounded
        if day.close.rounded < line.rounded:
            flip.break_day = day
            flip.break_line = line
        return True

    def confirm_flip(self, confirmation, rounding):
        # [D9] 每組連續低點僅在末點確認時核對一次既有歷史。
        count = self.params["flip_tests"]
        if len(self.swing_lows) < count:
            return
        lows = tuple(self.swing_lows[-count:])
        first, second, last = lows[0], lows[1], lows[-1]
        if second.price.rounded <= first.price.rounded:
            return
        start, end = first.center.index, last.center.index
        slope = (second.price.raw - first.price.raw) / (second.center.index - start)
        flip = Flip(lows, slope)
        error = abs(last.price.raw - flip.value_at(end))
        if rounding(error) > last.center.tolerance.rounded:
            return
        for index in range(start, end + 1):
            if self.days[index].close.rounded < rounding(flip.value_at(index)):
                return
        for index in range(end + 1, confirmation + 1):
            if not self.advance_flip(flip, self.days[index], rounding):
                return
        self.flips.append(flip)

    def level_role(self, swing, previous):
        # [D7] 確認根先登記初始角色，之後取最近一次不等於位價的收盤。
        reference = previous if previous.close.rounded != swing.price.rounded else self.different_close
        if reference is None or reference.index <= swing.confirmation:
            return swing.initial_role
        return "support" if reference.close.rounded > swing.price.rounded else "resistance"

    def trend(self, rounding, snapshot):
        # [D4] [F1] 最近的高、低點嚴格遞移，另允許指定的空方上刺。
        if min(len(self.swing_highs), len(self.swing_lows)) < 2:
            return None
        old_high, new_high = self.swing_highs[-2:]
        old_low, new_low = self.swing_lows[-2:]
        record(snapshot, swing_high=new_high.price, swing_high_prev=old_high.price,
               swing_low=new_low.price, swing_low_prev=old_low.price)
        if new_high.price.rounded > old_high.price.rounded and new_low.price.rounded > old_low.price.rounded:
            return "long"
        if new_low.price.rounded >= old_low.price.rounded:
            return None
        if new_high.price.rounded < old_high.price.rounded:
            return "short"
        if new_high.price.rounded == old_high.price.rounded or len(self.swing_highs) <= 2:
            return None
        first_high = self.swing_highs[-2 - 1]
        rise = price(new_high.price.raw - old_high.price.raw, rounding)
        center = new_high.center
        confirmed = self.days[new_high.confirmation]
        record(snapshot, swing_high_first=first_high.price, upthrust=rise, upthrust_limit=center.tolerance,
               upthrust_close=center.close, upthrust_confirmation_close=confirmed.close)
        if (first_high.price.rounded > old_high.price.rounded and rise.rounded <= center.tolerance.rounded
                and center.close.rounded < old_high.price.rounded
                and confirmed.close.rounded < old_high.price.rounded):
            return "short"
        return None

    def level_test(self, day, is_long, level, rounding, snapshot, label):
        # [D5] 使用各線原值與當根容差形成測試邊界。
        lower = price(level.raw - day.tolerance.raw, rounding)
        upper = price(level.raw + day.tolerance.raw, rounding)
        record(snapshot, **{label: level, f"{label}_lower": lower, f"{label}_upper": upper})
        return touches(is_long, day.high, day.low, day.close, level, lower, upper)

    def select_zone(self, day, previous, is_long, roles, rounding, snapshot):
        # [E3] [E4] 先比疊合，再比距離、類型及中心根次序。
        side = 0 if is_long else 1
        edge = day.low if is_long else day.high
        role = "support" if is_long else "resistance"
        ma_test = day.ma_tests[side]
        candidates = []
        for key, swing in self.levels.items():
            label = f"horizontal_{swing.center.index}_{swing.initial_role}"
            record(snapshot, **{label: swing.price})
            if roles[key] != role or not self.level_test(day, is_long, swing.price, rounding, snapshot, label):
                continue
            distance = price(abs(swing.price.raw - edge.raw), rounding)
            record(snapshot, **{f"{label}_distance": distance})
            lines, overlap = (swing.price,), None
            if ma_test:
                gap = price(abs(swing.price.raw - day.ma.raw), rounding)
                record(snapshot, **{f"{label}_ma_gap": gap})
                if gap.rounded <= day.tolerance.rounded:
                    lines, overlap = (swing.price, day.ma), gap
            candidates.append(Candidate(0, lines, (swing.center.index,), distance, overlap))

        # [D8] 歷史窗邊界截斷的測試段仍算一段，信號根獨立核對。
        first = self.days[day.index - self.params["structure_bars"]]
        prior_tests = len(self.ma_starts[side]) + int(first.ma_tests[side])
        snapshot["ma_prior_tests"] = prior_tests
        snapshot["ma_prior_tests_required"] = self.params["ma_prior_tests"]
        if ma_test and prior_tests >= self.params["ma_prior_tests"]:
            distance = price(abs(day.ma.raw - edge.raw), rounding)
            record(snapshot, ma_distance=distance)
            candidates.append(Candidate(1, (day.ma,), (), distance))

        # [D9] 跌破發生於歷史窗時，信號根才可作空方回測。
        if not is_long:
            for flip in self.flips:
                if flip.break_day is None:
                    continue
                line = price(flip.value_at(day.index), rounding)
                centers = tuple(swing.center.index for swing in reversed(flip.lows))
                label = f"flip_{centers[0]}"
                prev_line = price(flip.value_at(previous.index), rounding)
                last = flip.lows[-1]
                last_line = price(flip.value_at(last.center.index), rounding)
                record(snapshot, **{f"{label}_prev": prev_line, f"{label}_break_line": flip.break_line,
                                    f"{label}_break_close": flip.break_day.close,
                                    f"{label}_last_line": last_line,
                                    f"{label}_last_tolerance": last.center.tolerance,
                                    f"{label}_last_error": price(abs(last.price.raw - last_line.raw), rounding)})
                for swing in flip.lows:
                    record(snapshot, **{f"{label}_low_{swing.center.index}": swing.price})
                if self.level_test(day, False, line, rounding, snapshot, label):
                    distance = price(abs(line.raw - edge.raw), rounding)
                    record(snapshot, **{f"{label}_distance": distance})
                    candidates.append(Candidate(2, (line,), centers, distance))

        return min(candidates, default=None,
                   key=lambda item: (item.overlap is None, item.distance.rounded, item.kind,
                                     tuple(-index for index in item.centers)))

    def target_reference(self, day, is_long, roles, snapshot):
        # [X1] [X2] 同時考慮反向擺點與角色相符的水平位。
        swings = self.swing_highs if is_long else self.swing_lows
        role = "resistance" if is_long else "support"
        levels = [swing for key, swing in self.levels.items() if roles[key] == role]
        sign = 1 if is_long else -1
        references = []
        for label, group in (("swing", swings), ("level", levels)):
            for swing in group:
                record(snapshot, **{f"target_{label}_{swing.center.index}_{swing.initial_role}": swing.price})
                if (swing.price.rounded - day.close.rounded) * sign > 0:
                    references.append(swing)
        return min(references, default=None,
                   key=lambda swing: (swing.price.rounded * sign, -swing.center.index, swing.price.raw * sign))

    def size_threshold(self, index, rounding):
        # [F2] [F3] 判定根之前的振幅算術平均。
        count = self.params["size_bars"]
        average = sum(self.days[prior].span.raw for prior in range(index - count, index)) / count
        return price(average * self.params["size_ratio"], rounding)

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":
            return None
        p = self.params
        # [D2] [F4] 僅讀規則表要求的已收盤日線。
        need = max(p["structure_bars"] + max(p["ma_period"], p["atr_period"]), p["size_bars"]) + 1
        bars = ctx.bars("D1", need)
        if len(bars) < need:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        floor = len(times) - p["structure_bars"] - 1
        first = floor
        if self.last_close_time is not None:
            after_last = int(times.searchsorted(self.last_close_time, side="right"))
            if after_last >= floor and after_last > 0 and times[after_last - 1] == self.last_close_time:
                first = after_last
            else:
                self.reset_history()
        if first == len(times):
            return None

        # [D1] [F4] 均線預熱只使用收盤，ATR 預熱的高低價由首個 TR 開始。
        bid_close = bars["bid_close"].to_numpy(dtype=float)
        ask_close = bars["ask_close"].to_numpy(dtype=float)
        close = (bid_close + ask_close) * 0.5
        high, low = ((bars[f"bid_{field}"].to_numpy(dtype=float)
                      + bars[f"ask_{field}"].to_numpy(dtype=float)) * 0.5 for field in ("high", "low"))
        first_tr = floor - p["atr_period"] + 1
        if not (np.isfinite(close).all() and np.isfinite(high[first_tr:]).all()
                and np.isfinite(low[first_tr:]).all()):
            self.reset_history()
            return None

        # [D5] [D6] 首次建立窗口，以後只算新收盤根及其所需的指標預熱。
        ma_start = first - p["ma_period"]
        atr_start = first - p["atr_period"]
        averages = sma(close[ma_start:], p["ma_period"])
        atrs = atr_series(high[atr_start:], low[atr_start:], close[atr_start:], p["atr_period"], method="sma")
        if not (np.isfinite(averages[p["ma_period"] - 1:]).all()
                and np.isfinite(atrs[p["atr_period"]:]).all()):  # [F4]
            self.reset_history()
            return None
        rounding = ctx.round_price
        for index in range(first, len(times)):
            ma_index, atr_index = index - ma_start, index - atr_start
            self.add_day(rounding, high[index], low[index], close[index], bid_close[index], ask_close[index],
                         averages[ma_index], averages[ma_index - 1], close[index - 1], atrs[atr_index])
        self.last_close_time = times[-1]

        # [F4] [S3] [X3] 只在空倉且無掛單時開倉，保護價格交由引擎執行。
        day = self.signal
        if ctx.position is not None or ctx.order is not None or day.atr.rounded <= 0:
            return None

        threshold = self.size_threshold(day.index, rounding)  # [F2] [F3]
        if day.span.rounded <= 0 or day.span.rounded < threshold.rounded:  # [E2]
            return None
        snapshot = {}
        direction = self.trend(rounding, snapshot)
        if direction is None:
            return None

        # [E1] [E2] 第一問只比較收盤位置，不看 K 線顏色。
        is_long = direction == "long"
        sign = 1 if is_long else -1
        edge = day.high if is_long else day.low
        tail = price(edge.raw - sign * p["close_tail"] * day.span.raw, rounding)
        if (day.close.rounded - tail.rounded) * sign < 0:
            return None

        previous = self.days[day.index - 1]
        roles = {key: self.level_role(swing, previous) for key, swing in self.levels.items()}
        chosen = self.select_zone(day, previous, is_long, roles, rounding, snapshot)
        if chosen is None:
            return None

        # [S1] [S2] 同一取整價位選原值中更外側的極值。
        extreme = day.low if is_long else day.high
        base = min((extreme, *chosen.lines), key=lambda value: (sign * value.rounded, sign * value.raw))
        stop_raw = base.raw - sign * day.atr.raw * p["stop_atr"]
        reference = self.target_reference(day, is_long, roles, snapshot)
        if reference is None:
            return None  # [F4] [X2]
        target_raw = reference.price.raw - sign * day.atr.raw * p["target_atr"]  # [X2]

        # [F4] 多單按賣價收盤核對，空單按買價收盤核對。
        quote = day.ask_close if is_long else day.bid_close
        if not (isfinite(stop_raw) and isfinite(target_raw)):
            return None
        stop, target = price(stop_raw, rounding), price(target_raw, rounding)
        if (quote.rounded - stop.rounded) * sign <= 0 or (target.rounded - quote.rounded) * sign <= 0:
            return None

        for suffix, candle in (("", day), ("_prev", previous)):
            record(snapshot, **{f"{name}{suffix}": value for name, value in (
                ("high", candle.high), ("low", candle.low), ("close", candle.close),
                ("bid_close", candle.bid_close), ("ask_close", candle.ask_close),
                ("span", candle.span), ("atr", candle.atr), ("tolerance", candle.tolerance),
                ("ma", candle.ma), ("ma_lower", candle.ma_lower), ("ma_upper", candle.ma_upper),
            )})
        if self.different_close is not None:
            record(snapshot, level_last_distinct_close=self.different_close.close)
        prev_edge = previous.high if is_long else previous.low
        prev_tail = price(prev_edge.raw - sign * p["close_tail"] * previous.span.raw, rounding)
        record(snapshot, size_threshold=threshold, close_tail=tail, zone_distance=chosen.distance,
               size_threshold_prev=self.size_threshold(previous.index, rounding), close_tail_prev=prev_tail,
               stop_base=base, target_reference=reference.price, stop=stop, target=target, protection_quote=quote,
               protection_quote_prev=previous.ask_close if is_long else previous.bid_close)
        if chosen.overlap is not None:
            record(snapshot, zone_overlap=chosen.overlap)
        for index, line in enumerate(chosen.lines, start=1):
            record(snapshot, **{f"zone_line_{index}": line})
        snapshot["atr_method"] = "sma"
        snapshot["signal_time"] = str(ctx.now)
        snapshot["signal_open_time"] = str(bars["open_time"].to_numpy()[-1])

        # [E5] [E6] [P1] 次根可用行情市價成交，保護價保留原值，全額使用基礎倉位。
        return Open(direction, stop=stop.raw, target=target.raw, size_factor=1, indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
