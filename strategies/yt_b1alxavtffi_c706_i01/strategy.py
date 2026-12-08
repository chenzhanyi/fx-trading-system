"""M15／M1 SMC 回撤反轉。"""
from dataclasses import dataclass
from math import gcd, isfinite, lcm

import numpy as np

from fx.backtest.strategy import CancelOrder, Close, Modify, PlaceOrder


DEFAULTS = {
    "swing_side": 2,
    "m15_minutes": 15,
    "bin_width": 1.0,
    "value_area_fraction": 0.7,
    "stop_buffer": 0.2,
    "first_exit_r": 5,
    "first_exit_fraction": 0.5,
    "size_factor": 1.0,
}
RANGES = {'swing_side': (1, 4), 'bin_width': (0.5, 2.0), 'value_area_fraction': (0.6, 0.8), 'stop_buffer': (0.1, 0.5), 'first_exit_r': (4, 6), 'first_exit_fraction': (0.35, 0.65), 'size_factor': (0.5, 1.0)}

PRICE_SCALE = int("100000")  # EURUSD 每單位價格的最小報價增量數
POINT_SCALE = int("10000")   # EURUSD 每單位價格的點數
DECIMAL_BASE = int("10")
PRICE_COLUMNS = (
    "open_time", "close_time", "bid_open", "ask_open", "bid_high", "ask_high",
    "bid_low", "ask_low", "bid_close", "ask_close",
)
UNPROJECTED = object()


@dataclass(slots=True)
class Bar:
    start: int
    end: int
    # 價格對為 (取整後, 原值)，同時可用於 S2 的同價排序。
    opening: tuple
    high: tuple
    low: tuple
    closing: tuple
    bid_close: float
    ask_close: float
    bid_high: float
    ask_low: float
    source: object = None
    volume: object = None
    weights: object = UNPROJECTED


def timestamp_ns(value):
    if isinstance(value, np.datetime64):
        return int(value.astype("datetime64[ns]").astype(np.int64))
    return value.value


def price_pair(value, round_price):
    return round_price(value), value


def bar_price(value, round_price, rounded_prices):
    pair = rounded_prices.get(value)
    if pair is None:
        pair = price_pair(value, round_price)
        rounded_prices[value] = pair
    return pair


def make_bar(row, columns, round_price, rounded_prices):
    # [D2]
    start, end, bid_o, ask_o, bid_h, ask_h, bid_l, ask_l, bid_c, ask_c = columns
    bid_open, ask_open = float(row[bid_o]), float(row[ask_o])
    bid_high, ask_high = float(row[bid_h]), float(row[ask_h])
    bid_low, ask_low = float(row[bid_l]), float(row[ask_l])
    bid_close, ask_close = float(row[bid_c]), float(row[ask_c])
    return Bar(
        timestamp_ns(row[start]), timestamp_ns(row[end]),
        bar_price((bid_open + ask_open) / 2, round_price, rounded_prices),
        bar_price((bid_high + ask_high) / 2, round_price, rounded_prices),
        bar_price((bid_low + ask_low) / 2, round_price, rounded_prices),
        bar_price((bid_close + ask_close) / 2, round_price, rounded_prices),
        bid_close, ask_close, bid_high, ask_low,
    )


def decimal_ratio(value):
    mantissa, _, exponent = str(value).partition("e")
    whole, _, fractional = mantissa.partition(".")
    significand = int(whole + fractional)
    power = int(exponent or "0") - len(fractional)
    if power >= 0:
        return significand * DECIMAL_BASE ** power, 1
    denominator = DECIMAL_BASE ** -power
    divisor = gcd(significand, denominator)
    return significand // divisor, denominator // divisor


def volume_weights(value, low, high, band_grid):
    # [D5] 用整數報價增量計算重疊長度，用分數累計權重。
    try:
        volume = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(volume) or volume < 0:
        return None
    if volume == 0:
        return ()
    band_ticks, tick_multiplier = band_grid
    low_tick = round(low * PRICE_SCALE) * tick_multiplier
    high_tick = round(high * PRICE_SCALE) * tick_multiplier
    first = low_tick // band_ticks
    last = (high_tick - 1) // band_ticks
    if isinstance(value, (int, np.integer)):
        numerator, denominator = int(value), 1
    else:
        numerator, denominator = decimal_ratio(volume)
    if high_tick == low_tick or first == last:
        return ((first, numerator, denominator),)
    denominator *= high_tick - low_tick
    whole_band = numerator * band_ticks
    lower_edge = (first + 1) * band_ticks
    upper_edge = last * band_ticks
    portions = [(first, numerator * (lower_edge - low_tick), denominator)]
    portions.extend((band, whole_band, denominator) for band in range(first + 1, last))
    portions.append((last, numerator * (high_tick - upper_edge), denominator))
    return tuple(portions)


def history_start(history, start):
    low, high = 0, len(history)
    while low < high:
        middle = (low + high) // 2
        if history[middle].start < start:
            low = middle + 1
        else:
            high = middle
    return low


class Profile:
    def __init__(self, start):
        self.start = start
        self.last_end = None
        self.source = None
        self.valid = True
        self.weights = {}

    def extend(self, history, end, band_grid):
        # [D5] 共用逐根追加的 M1 觀測。首次從擺點開始，續算時跳過已累計的根。
        if not self.valid or (self.last_end is not None and self.last_end >= end):
            return
        start = self.start if self.last_end is None else self.last_end
        weights = self.weights
        for index in range(history_start(history, start), len(history)):
            bar = history[index]
            if bar.end > end:
                break
            source = bar.source
            if (not isinstance(source, str) or not source or source == "mixed"
                    or (self.source is not None and source != self.source)):
                self.valid = False
                return
            if bar.weights is UNPROJECTED:
                bar.weights = volume_weights(bar.volume, bar.low[0], bar.high[0], band_grid)
            if bar.weights is None:
                self.valid = False
                return
            self.source = source
            self.last_end = bar.end
            for band, numerator, denominator in bar.weights:
                previous = weights.get(band)
                if previous is None:
                    weights[band] = (numerator, denominator)
                    continue
                old_num, old_den = previous
                if old_den == denominator:
                    weights[band] = (old_num + numerator, denominator)
                    continue
                common = gcd(old_den, denominator)
                combined_num = old_num * (denominator // common) + numerator * (old_den // common)
                combined_den = old_den * (denominator // common)
                divisor = gcd(combined_num, combined_den)
                weights[band] = (combined_num // divisor, combined_den // divisor)

    def levels(self, history, end, band_grid, fraction):
        # [D5] 使用共同分母判定權重相等及是否達到價值區門檻。
        self.extend(history, end, band_grid)
        if not self.valid or not self.weights:
            return None
        denominator = 1
        for _, den in self.weights.values():
            denominator = lcm(denominator, den)
        weights = {band: num * (denominator // den) for band, (num, den) in self.weights.items()}
        peak = max(weights, key=lambda band: (weights[band], -band))
        low = high = peak
        lowest, highest = min(weights), max(weights)
        fraction_num, fraction_den = fraction
        required = sum(weights.values()) * fraction_num
        weight = weights[peak]
        while weight * fraction_den < required:
            below = weights.get(low - 1, 0)
            above = weights.get(high + 1, 0)
            if low > lowest and (high == highest or below >= above):
                low -= 1
                weight += below
            else:
                high += 1
                weight += above
        band_ticks, tick_multiplier = band_grid
        grid_scale = PRICE_SCALE * tick_multiplier
        val = low * band_ticks / grid_scale
        poc = (peak + peak + 1) * band_ticks / (2 * grid_scale)
        vah = (high + 1) * band_ticks / grid_scale
        return val, poc, vah


class Wave:
    def __init__(self, pivot, direction):
        self.direction = direction
        self.extreme = pivot.low if direction == 1 else pivot.high
        self.previous = None
        self.earlier = None
        self.fvg = None
        self.ob = None
        self.profile = Profile(pivot.start)

    def advance(self, bar):
        # [D4] 缺口可在 BOS 當根完成，訂單塊只能取 BOS 前的 K 線。
        earlier, previous = self.earlier, self.previous
        if self.direction == 1:
            if earlier is not None and bar.low[0] > earlier.high[0]:
                self.fvg = (earlier.high, bar.low)
            if previous is not None and previous.closing[0] < previous.opening[0]:
                self.ob = previous
            self.extreme = min(self.extreme, bar.low)  # [S2]
        else:
            if earlier is not None and bar.high[0] < earlier.low[0]:
                self.fvg = (bar.high, earlier.low)
            if previous is not None and previous.closing[0] > previous.opening[0]:
                self.ob = previous
            self.extreme = max(self.extreme, bar.high)  # [S2]
        self.earlier, self.previous = previous, bar


@dataclass(slots=True)
class Breakout:
    direction: int
    previous_direction: int
    pivot: Bar
    previous: Bar
    current: Bar
    wave: Wave | None


class Structure:
    def __init__(self, swing_side):
        self.swing_side = swing_side
        self.window_size = 2 * swing_side + 1
        self.window = []
        self.direction = 0
        self.swing_high = None
        self.swing_low = None
        self.high_used = False
        self.low_used = False
        self.long_wave = None
        self.short_wave = None

    def start_wave(self, pivot, direction):
        # [D4] 只補起點至目前確認根的固定短窗。
        wave = Wave(pivot, direction)
        for bar in self.window[self.swing_side:]:
            wave.advance(bar)
        return wave

    def advance(self, bar):
        # [D2] [D3]
        window = self.window
        previous = window[-1] if window else None
        window.append(bar)
        if len(window) > self.window_size:
            del window[0]
        new_high = new_low = False
        if len(window) == self.window_size:
            side = self.swing_side
            pivot = window[side]
            pivot_high, pivot_low = pivot.high[0], pivot.low[0]
            new_high = new_low = True
            for index, neighbor in enumerate(window):
                if index == side:
                    continue
                new_high = new_high and pivot_high > neighbor.high[0]
                new_low = new_low and pivot_low < neighbor.low[0]
                if not (new_high or new_low):
                    break
        if new_high:
            self.swing_high, self.high_used = pivot, False
            self.short_wave = self.start_wave(pivot, -1)
        elif self.short_wave is not None:
            self.short_wave.advance(bar)
        if new_low:
            self.swing_low, self.low_used = pivot, False
            self.long_wave = self.start_wave(pivot, 1)
        elif self.long_wave is not None:
            self.long_wave.advance(bar)
        if previous is None:
            return None
        prev_close, close = previous.closing[0], bar.closing[0]
        if self.swing_high is not None and not self.high_used and prev_close <= self.swing_high.high[0] < close:
            old_direction, self.direction = self.direction, 1
            self.high_used = True
            return Breakout(1, old_direction, self.swing_high, previous, bar, self.long_wave)
        if self.swing_low is not None and not self.low_used and prev_close >= self.swing_low.low[0] > close:
            old_direction, self.direction = self.direction, -1
            self.low_used = True
            return Breakout(-1, old_direction, self.swing_low, previous, bar, self.short_wave)
        return None


def record_price(snapshot, name, pair):
    snapshot[name] = pair[1]
    snapshot[name + "_r"] = pair[0]


def record_region(snapshot, name, region):
    record_price(snapshot, name + "_low", region[0])
    record_price(snapshot, name + "_high", region[1])


def record_breakout(snapshot, name, breakout):
    pivot = breakout.pivot.high if breakout.direction == 1 else breakout.pivot.low
    record_price(snapshot, name + "_pivot", pivot)
    record_price(snapshot, name + "_close", breakout.current.closing)
    record_price(snapshot, name + "_close_prev", breakout.previous.closing)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值，收到 {value!r}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {value!r}")

            bounds = RANGES.get(name)
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
                values[name] = default
                continue
            lower, upper = bounds
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間，收到 {value!r}")

        side = values["swing_side"]
        m15_minutes = values["m15_minutes"]
        self.swing_window = 2 * side + 1
        self.minute_lookback = max(self.swing_window, (side + 2) * m15_minutes)
        self.quarter_span = int(np.timedelta64(m15_minutes, "m") / np.timedelta64(1, "ns"))
        # 將帶寬和報價增量換成共同的整數單位，保留不足一個報價增量的帶寬。
        width_num, width_den = decimal_ratio(values["bin_width"])
        tick_num, tick_den = width_num * PRICE_SCALE, width_den * POINT_SCALE
        divisor = gcd(tick_num, tick_den)
        self.band_grid = (tick_num // divisor, tick_den // divisor)
        self.value_fraction = decimal_ratio(values["value_area_fraction"])
        self.stop_distance = values["stop_buffer"] / POINT_SCALE
        self.first_exit_r = values["first_exit_r"]
        self.first_exit_fraction = values["first_exit_fraction"]
        self.size_factor = values["size_factor"]
        self.minute = Structure(side)
        self.quarter = Structure(side)
        self.minute_columns = None
        self.quarter_columns = None
        self.volume_column = None
        self.source_column = None
        self.history = []
        self.rounded_prices = {}
        self.next_quarter_probe = None
        self.quarter_breakout = None
        self.quarter_ob = None
        self.pois = {}
        self.retest = None
        self.retest_previous = None
        self.submitted_stop = None
        self.entry_time = None
        self.initial_stop = None
        self.initial_risk = None
        self.exit_target = None
        self.exit_target_r = None
        self.first_exit_reached = False

    def minute_bar(self, row, round_price):
        bar = make_bar(row, self.minute_columns, round_price, self.rounded_prices)
        # [D5] 只保存這根觀測的來源和欄位值。需要參考價時才分攤至價格帶。
        bar.source = row[self.source_column]
        bar.volume = row[self.volume_column]
        return bar

    def update_quarter(self, ctx, minute_end):
        # [D1] [D3] 先完成同時收盤的 M15 結構更新。
        frame = ctx.bars("M15", self.swing_window)
        new_breakout = False
        if len(frame):
            window = self.quarter.window
            rows = frame.to_numpy(copy=False)
            round_price = ctx.round_price
            rounded_prices = self.rounded_prices
            if not window:
                self.quarter_columns = tuple(frame.columns.get_loc(name) for name in PRICE_COLUMNS)
                first = len(rows) - 1
                window.extend(make_bar(row, self.quarter_columns, round_price, rounded_prices)
                              for row in rows[:first])
                last_end = None
            else:
                first = 0
                last_end = window[-1].end
            for row in rows[first:]:
                if last_end is not None and timestamp_ns(row[self.quarter_columns[1]]) <= last_end:
                    continue
                bar = make_bar(row, self.quarter_columns, round_price, rounded_prices)
                breakout = self.quarter.advance(bar)
                if breakout is not None:
                    self.update_pois(round_price, breakout)
                    new_breakout = True

            # M15 由 M1 按固定週期重採樣。用已見完整根的收盤相位跳過重複查詢。
            last = window[-1]
            span = self.quarter_span
            self.next_quarter_probe = None
            if last.end - last.start == span:
                elapsed = (minute_end - last.end) // span
                self.next_quarter_probe = last.end + (elapsed + 1) * span
        if len(self.rounded_prices) >= PRICE_SCALE:
            self.rounded_prices.clear()
        self.prune_history()
        return new_breakout

    def prune_history(self):
        # [D5] 保留新擺點的補讀窗口，以及現有波段還未分攤的已收盤根。
        history = self.history
        if len(history) <= 2 * self.minute_lookback:
            return
        keep_from = history[-self.minute_lookback].start
        for wave in (self.minute.long_wave, self.minute.short_wave, self.quarter.long_wave, self.quarter.short_wave):
            if wave is not None and wave.profile.valid:
                profile = wave.profile
                needed = profile.start if profile.last_end is None else profile.last_end
                keep_from = min(keep_from, needed)
        first = history_start(history, keep_from)
        if first >= len(history) // 2:
            self.history = history[first:]

    def update_pois(self, round_price, breakout):
        # [E2] [E3] POI 固定在本次 M15 BOS，直到下一次 BOS。
        self.quarter_breakout = breakout
        self.quarter_ob = None
        pois = {}
        wave = breakout.wave
        if wave is not None:
            if wave.fvg is not None:
                pois["m15_fvg"] = wave.fvg
            if wave.ob is not None:
                self.quarter_ob = wave.ob
                pois["m15_ob"] = (wave.ob.low, wave.ob.high)
            levels = wave.profile.levels(self.history, breakout.current.end, self.band_grid, self.value_fraction)
            if levels is not None:
                for name, level in zip(("m15_val", "m15_poc", "m15_vah"), levels):
                    pair = price_pair(level, round_price)
                    pois[name] = (pair, pair)
        self.pois = pois
        self.clear_retest()  # [E5]

    def clear_retest(self):
        self.retest = None
        self.retest_previous = None

    def entry_order(self, ctx, breakout, retest, retest_previous):
        # [E6] [E7]
        wave = breakout.wave
        if wave is None or wave.fvg is None or wave.ob is None:
            return None
        fvg_low, fvg_high = wave.fvg
        ob = wave.ob
        lower, upper = max(fvg_low, ob.low), min(fvg_high, ob.high)
        if lower[0] > upper[0]:
            return None
        levels = wave.profile.levels(self.history, breakout.current.end, self.band_grid, self.value_fraction)
        if levels is None:
            return None
        round_price = ctx.round_price
        val, poc = (price_pair(level, round_price) for level in levels[:2])
        is_long = breakout.direction == 1
        bar, previous = breakout.current, breakout.previous
        quote = price_pair(bar.ask_close if is_long else bar.bid_close, round_price)
        candidates = [pair for pair in (val, poc) if lower[0] <= pair[0] <= upper[0]]
        if is_long:
            candidates = [pair for pair in candidates if pair[0] < quote[0]]
        else:
            candidates = [pair for pair in candidates if pair[0] > quote[0]]
        if not candidates:
            return None

        # [S1] [S2] 同一取整價上的極值按原價決定，送出原價止損。
        if is_long:
            price = max(candidates)
            basis = min(wave.extreme, fvg_low, ob.low)
            stop = price_pair(basis[1] - self.stop_distance, round_price)
            if stop[0] >= price[0]:
                return None
        else:
            price = min(candidates)
            basis = max(wave.extreme, fvg_high, ob.high)
            stop = price_pair(basis[1] + self.stop_distance, round_price)
            if stop[0] <= price[0]:
                return None

        snapshot = {"volume_profile_method": "rounded_mid_range_overlap"}
        record_breakout(snapshot, "m15_bos", self.quarter_breakout)
        record_breakout(snapshot, "m1_choch", breakout)
        for name, region in self.pois.items():
            record_region(snapshot, name, region)
        if self.quarter_ob is not None:
            record_price(snapshot, "m15_ob_open", self.quarter_ob.opening)
            record_price(snapshot, "m15_ob_close", self.quarter_ob.closing)
        for name, pair in (
            ("retest_low", retest.low), ("retest_high", retest.high),
            ("retest_low_prev", retest_previous.low), ("retest_high_prev", retest_previous.high),
            ("m1_ob_open", ob.opening), ("m1_ob_close", ob.closing),
            ("m1_val", val), ("m1_poc", poc), ("entry_quote", quote),
            ("entry_quote_prev", price_pair(previous.ask_close if is_long else previous.bid_close, round_price)),
            ("wave_extreme", wave.extreme), ("stop_basis", basis), ("entry", price), ("stop", stop),
        ):
            record_price(snapshot, name, pair)
        record_region(snapshot, "m1_fvg", wave.fvg)
        record_region(snapshot, "m1_ob", (ob.low, ob.high))
        record_region(snapshot, "m1_overlap", (lower, upper))
        # [P1] [E8]
        order = PlaceOrder("limit", "long" if is_long else "short", price[1], stop[1],
                           size_factor=self.size_factor, indicators=snapshot)
        self.submitted_stop = stop[1]  # [S2] [X2]
        return order

    def manage_position(self, ctx, bar, previous, position):
        # [X1] [X2] M1 每根收盤判定，首次看見持倉的 K 線就是成交根。
        round_price = ctx.round_price
        is_long = position.direction == "long"
        entry_bar = self.entry_time != position.entry_time
        if entry_bar:
            self.entry_time = position.entry_time
            self.initial_stop = self.submitted_stop if self.submitted_stop is not None else position.stop
            self.initial_risk = abs(position.entry_price - self.initial_stop)
            distance = self.first_exit_r * self.initial_risk
            self.exit_target = position.entry_price + distance if is_long else position.entry_price - distance
            self.exit_target_r = round_price(self.exit_target)
            self.first_exit_reached = False

        if self.first_exit_reached:
            # [S3] [S4] 已送出減倉，下一根開始追蹤同一筆持倉。
            if is_long and self.minute.swing_low is not None:
                stop = self.minute.swing_low.low[1] - self.stop_distance
                if round_price(position.stop) < round_price(stop) < round_price(bar.bid_close):
                    return Modify(stop=stop)
            if not is_long and self.minute.swing_high is not None:
                stop = self.minute.swing_high.high[1] + self.stop_distance
                if round_price(position.stop) > round_price(stop) > round_price(bar.ask_close):
                    return Modify(stop=stop)
            return None

        if is_long:
            metric = "bid_close" if entry_bar else "bid_high"
            value = bar.bid_close if entry_bar else bar.bid_high
        else:
            metric = "ask_close" if entry_bar else "ask_low"
            value = bar.ask_close if entry_bar else bar.ask_low
        value_r = round_price(value)
        reached = value_r >= self.exit_target_r if is_long else value_r <= self.exit_target_r
        if not reached:
            return None
        self.first_exit_reached = True
        snapshot = {"exit_basis": metric, "initial_risk": self.initial_risk}
        record_price(snapshot, metric, (value_r, value))
        if previous is not None:
            if is_long:
                previous_value = previous.bid_close if entry_bar else previous.bid_high
            else:
                previous_value = previous.ask_close if entry_bar else previous.ask_low
            record_price(snapshot, metric + "_prev", price_pair(previous_value, round_price))
        record_price(snapshot, "first_exit_target", (self.exit_target_r, self.exit_target))
        record_price(snapshot, "entry", price_pair(position.entry_price, round_price))
        record_price(snapshot, "initial_stop", price_pair(self.initial_stop, round_price))
        return Close("首次達到初始風險倍數", indicators=snapshot, fraction=self.first_exit_fraction)

    def on_bar(self, ctx):
        # [D1] [D3] 首次只判定最新已收盤根，其餘資料供擺點與波段補讀。
        window = self.minute.window
        frame = ctx.bars("M1", 1 if window else self.minute_lookback)
        if not len(frame):
            return None
        round_price = ctx.round_price
        rows = frame.to_numpy(copy=False)
        if not window:
            self.minute_columns = tuple(frame.columns.get_loc(name) for name in PRICE_COLUMNS)
            self.volume_column = frame.columns.get_loc("volume")
            self.source_column = frame.columns.get_loc("source")
            self.history = [self.minute_bar(row, round_price) for row in rows]
            window.extend(self.history[-self.swing_window:-1])
            bar = self.history[-1]
        else:
            row = rows[-1]
            if timestamp_ns(row[self.minute_columns[1]]) <= window[-1].end:
                return None
            bar = self.minute_bar(row, round_price)
            self.history.append(bar)

        previous = window[-1] if window else None
        new_quarter_breakout = False
        if self.next_quarter_probe is None or bar.end >= self.next_quarter_probe:
            new_quarter_breakout = self.update_quarter(ctx, bar.end)
        breakout = self.minute.advance(bar)

        # [F1] [E5] [E8]
        position, order = ctx.position, ctx.order
        if position is not None:
            self.clear_retest()
            return self.manage_position(ctx, bar, previous, position)
        self.entry_time = None
        if order is not None:
            self.clear_retest()
            if new_quarter_breakout:
                return CancelOrder("M15 出現下一次結構突破")
            return None
        self.submitted_stop = None

        # [E1] [E2] [E3] [E4] [E5]
        direction = self.quarter.direction
        if not self.pois or bar.end <= self.quarter_breakout.current.end:
            return None
        if self.minute.direction == -direction and any(
            bar.low[0] <= high[0] and bar.high[0] >= low[0] for low, high in self.pois.values()
        ):
            self.retest, self.retest_previous = bar, previous
        if (self.retest is not None and bar.end > self.retest.end and breakout is not None
                and breakout.direction == direction and breakout.previous_direction == -direction):
            retest, retest_previous = self.retest, self.retest_previous
            self.clear_retest()
            return self.entry_order(ctx, breakout, retest, retest_previous)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
