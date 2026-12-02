"""威科夫流動性清掃與結構突破。"""

from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import atr, donchian


DEFAULTS = {
    "range_bars": 12,
    "atr_period": 14,
    "range_atr_mult": 3,
    "swing_side": 2,
    "target_bars": 96,
    "stop_buffer_pts": 0.1,
    "size_fraction": 1,
}

POINT_SIZE = float("0.0001")


class Price(NamedTuple):
    raw: float
    rounded: float


@dataclass
class Bar:
    index: int
    close_time: np.datetime64
    mid_open: Price
    high: Price
    low: Price
    close: Price
    bid_low: float
    ask_high: float
    bid_close: float
    ask_close: float
    last_swing_high: int | None = None
    last_swing_low: int | None = None
    neighbour_high: Price | None = None
    neighbour_low: Price | None = None


class Target(NamedTuple):
    price: Price
    first_edge: Price
    third_time: np.datetime64
    extreme_through_sweep: Price


@dataclass
class Setup:
    direction: str
    sweep: Bar
    structure: Price
    stop: Price
    candidates: list[Target]
    sweep_indicators: dict
    zone: Bar | None = None
    later_extreme: Price | None = None


def priced(round_price, value):
    raw = float(value)
    return Price(raw, round_price(raw))


def record_prices(indicators, **prices):
    for name, price in prices.items():
        indicators[name] = price.raw
        indicators[f"{name}_r"] = price.rounded


def record_swing(indicators, prefix, bar):
    record_prices(indicators, **{
        f"{prefix}_high": bar.high,
        f"{prefix}_low": bar.low,
        f"{prefix}_neighbour_high": bar.neighbour_high,
        f"{prefix}_neighbour_low": bar.neighbour_low,
    })
    indicators[f"{prefix}_time"] = str(bar.close_time)


class Strategy:
    def __init__(self, **params):
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            if type(value) not in (int, float) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.range_bars = DEFAULTS["range_bars"]
        self.atr_period = DEFAULTS["atr_period"]
        self.range_atr_mult = DEFAULTS["range_atr_mult"]
        self.swing_side = DEFAULTS["swing_side"]
        self.target_bars = DEFAULTS["target_bars"]
        self.stop_buffer = DEFAULTS["stop_buffer_pts"] * POINT_SIZE  # [S1]
        self.size_fraction = DEFAULTS["size_fraction"]  # [P1]
        self.lookback = self.range_bars + max(self.target_bars, self.atr_period + 1) + 1
        self.history = []
        self.bar_count = 0
        self.last_close_time = None
        self.setup = None

    def update_history(self, ctx):
        # [D1] 首次載入所需歷史，其後用前一根收盤時間確認連續性。
        count = self.lookback if self.last_close_time is None else 2
        frame = ctx.bars("M15", count)
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        if not len(times):
            return None
        first = 0
        if self.last_close_time is not None:
            if times[-1] <= self.last_close_time:
                return None
            if len(times) < 2 or times[-2] != self.last_close_time:
                frame = ctx.bars("M15", self.lookback)
                times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
            first = times.searchsorted(self.last_close_time, side="right")

        values = {
            key: frame[key].to_numpy()[first:]
            for key in (
                "bid_open", "ask_open", "bid_high", "ask_high",
                "bid_low", "ask_low", "bid_close", "ask_close",
            )
        }
        mid_open = (values["bid_open"] + values["ask_open"]) * 0.5
        mid_high = (values["bid_high"] + values["ask_high"]) * 0.5
        mid_low = (values["bid_low"] + values["ask_low"]) * 0.5
        mid_close = (values["bid_close"] + values["ask_close"]) * 0.5
        round_price = ctx.round_price
        for offset, time in enumerate(times[first:]):
            bar = Bar(
                self.bar_count, time,
                priced(round_price, mid_open[offset]),
                priced(round_price, mid_high[offset]),
                priced(round_price, mid_low[offset]),
                priced(round_price, mid_close[offset]),
                float(values["bid_low"][offset]), float(values["ask_high"][offset]),
                float(values["bid_close"][offset]), float(values["ask_close"][offset]),
            )
            self.history.append(bar)
            self.bar_count += 1
            self.confirm_swing()
            if len(self.history) == 2 * self.lookback:
                del self.history[:self.lookback]
        self.last_close_time = times[-1]
        return self.history[-1]

    def confirm_swing(self):
        # [D2] 只確認剛收齊右側比較根的擺動，沿用此前最近的擺動索引。
        side = self.swing_side
        center = len(self.history) - 1 - side
        if center < side:
            return
        bar = self.history[center]
        previous = self.history[center - 1]
        neighbours = self.history[center - side:center] + self.history[center + 1:]
        swing_high = all(bar.high.rounded > item.high.rounded for item in neighbours)
        swing_low = all(bar.low.rounded < item.low.rounded for item in neighbours)
        bar.last_swing_high = bar.index if swing_high and not swing_low else previous.last_swing_high
        bar.last_swing_low = bar.index if swing_low and not swing_high else previous.last_swing_low
        if swing_high != swing_low:
            bar.neighbour_high = max((item.high for item in neighbours), key=lambda price: price.rounded)
            bar.neighbour_low = min((item.low for item in neighbours), key=lambda price: price.rounded)

    def window(self, start, end):
        offset = self.history[0].index
        return self.history[start - offset:end - offset]

    def bar_at(self, index):
        return self.history[index - self.history[0].index]

    def window_swings(self, start, end):
        """回傳兩側比較根均位於 [start, end) 的最後擺動高與低。"""
        latest = self.bar_at(end - 1 - self.swing_side)
        earliest = start + self.swing_side
        high, low = latest.last_swing_high, latest.last_swing_low
        return (
            high if high is not None and high >= earliest else None,
            low if low is not None and low >= earliest else None,
        )

    def find_sweep(self, round_price, current):
        # [D3] 盤整窗截至當根之前，擺動的兩側比較根均須在窗內。
        end = current.index
        start = end - self.range_bars
        swing_high, swing_low = self.window_swings(start, end)
        if swing_high is None or swing_low is None:
            return None
        window = self.window(start, end)
        upper_series, lower_series = donchian(
            np.fromiter((bar.high.raw for bar in window), dtype=float),
            np.fromiter((bar.low.raw for bar in window), dtype=float),
            self.range_bars,
        )
        upper = priced(round_price, upper_series[-1])
        lower = priced(round_price, lower_series[-1])

        # [E1] 尋找刺穿盤整邊界、收盤回到盤整內的清掃。
        if not lower.rounded <= current.close.rounded <= upper.rounded:
            return None
        swept_low = current.low.rounded < lower.rounded  # [E2]
        swept_high = current.high.rounded > upper.rounded  # [E3]
        if swept_low == swept_high:  # [E5]
            return None

        # [D4] 盤整首根之前的 ATR，另取一根以取得第一個 TR 的前收盤。
        atr_window = self.window(start - self.atr_period - 1, start)
        average = atr(
            np.fromiter((bar.high.raw for bar in atr_window), dtype=float),
            np.fromiter((bar.low.raw for bar in atr_window), dtype=float),
            np.fromiter((bar.close.raw for bar in atr_window), dtype=float),
            self.atr_period,
        )
        width = priced(round_price, upper.raw - lower.raw)
        limit = priced(round_price, average * self.range_atr_mult)
        if not width.rounded <= limit.rounded:
            return None

        high_bar, low_bar = self.bar_at(swing_high), self.bar_at(swing_low)
        if swept_low:  # [E2] [S1]
            direction, structure = "long", high_bar.high
            stop_basis = priced(round_price, current.bid_low)
            stop = priced(round_price, stop_basis.raw - self.stop_buffer)
        else:  # [E3] [S1]
            direction, structure = "short", low_bar.low
            stop_basis = priced(round_price, current.ask_high)
            stop = priced(round_price, stop_basis.raw + self.stop_buffer)

        indicators = {"sweep_time": str(current.close_time), "atr_method": "sma"}
        record_prices(
            indicators, range_upper=upper, range_lower=lower, range_width=width,
            range_width_limit=limit, atr=priced(round_price, average),
            sweep_high=current.high, sweep_low=current.low, sweep_close=current.close,
            stop_basis=stop_basis,
        )
        record_swing(indicators, "range_swing_high", high_bar)
        record_swing(indicators, "range_swing_low", low_bar)
        candidates = self.target_candidates(start, current.index, swept_low, indicators)
        return Setup(direction, current, structure, stop, candidates, indicators)

    def target_candidates(self, range_start, sweep_index, is_long, indicators):
        # [X1] 目標來自盤整前的價格波段。
        # [X2] 先選最後的終點，再查終點之前最近的反向擺動。
        search_start = range_start - self.target_bars
        high, low = self.window_swings(search_start, range_start)
        last = low if is_long else high
        if last is None:
            return []
        previous = self.bar_at(last - 1)
        first = previous.last_swing_high if is_long else previous.last_swing_low
        if first is None or first < search_start + self.swing_side:
            return []
        first_bar, last_bar = self.bar_at(first), self.bar_at(last)
        swing_high = first_bar.high if is_long else last_bar.high
        swing_low = last_bar.low if is_long else first_bar.low
        if swing_high.rounded <= swing_low.rounded:
            return []
        record_swing(indicators, "target_segment_first", first_bar)
        record_swing(indicators, "target_segment_last", last_bar)

        # [X3] 第三根之後至清掃根的極值以反向累積一次求出。
        segment_size = last - first + 1
        bars = self.window(first, sweep_index + 1)
        third_indices = slice(2, segment_size)
        if is_long:
            edges = np.asarray([bar.high for bar in bars])
            first_edges = np.asarray([bar.low.rounded for bar in bars[:segment_size]])[:-2]
            after_bar = np.maximum.accumulate(edges[::-1], axis=0)[::-1][1:]
            forms_gap = edges[third_indices, 1] < first_edges
            untouched = edges[third_indices, 1] > after_bar[third_indices, 1]
        else:
            edges = np.asarray([bar.low for bar in bars])
            first_edges = np.asarray([bar.high.rounded for bar in bars[:segment_size]])[:-2]
            after_bar = np.minimum.accumulate(edges[::-1], axis=0)[::-1][1:]
            forms_gap = edges[third_indices, 1] > first_edges
            untouched = edges[third_indices, 1] < after_bar[third_indices, 1]
        candidates = []
        for offset in np.flatnonzero(forms_gap & untouched):
            first_gap_bar, third = bars[offset], bars[offset + 2]
            price = third.high if is_long else third.low
            first_edge = first_gap_bar.low if is_long else first_gap_bar.high
            after = after_bar[offset + 2]
            candidates.append(Target(price, first_edge, third.close_time, Price(float(after[0]), float(after[1]))))
        return candidates

    def manage_order(self, round_price, order, current):
        # [E8] 只在提交後的 M15 收盤管理仍掛在引擎的回撤單。
        if current.close_time <= order.signal_time.to_datetime64():
            return None
        stop = round_price(order.stop)
        target = round_price(order.target)
        if order.direction == "long":
            if current.high.rounded >= target or round_price(current.bid_low) <= stop:
                return CancelOrder("掛單未成交，目標或止損已觸及")
        elif current.low.rounded <= target or round_price(current.ask_high) >= stop:
            return CancelOrder("掛單未成交，目標或止損已觸及")
        return None

    def place_on_breakout(self, round_price, setup, current, previous):
        # [F1] 此處只在有效清掃後的首根結構突破執行。
        zone = setup.zone
        if zone is None:  # [E6]
            return None

        # [E7] [X3] 比較以取整值進行，並列時以反向走訪優先選最新的區。
        later = setup.later_extreme
        if setup.direction == "long":
            price = zone.high
            executable_close = priced(round_price, current.ask_close)
            if not setup.stop.rounded < price.rounded < executable_close.rounded:
                return None
            floor = max(price.rounded, later.rounded)
            target = min(
                (item for item in reversed(setup.candidates) if item.price.rounded > floor),
                key=lambda item: item.price.rounded, default=None,
            )
            previous_side_close = previous.ask_close
        else:
            price = zone.low
            executable_close = priced(round_price, current.bid_close)
            if not executable_close.rounded < price.rounded < setup.stop.rounded:
                return None
            ceiling = min(price.rounded, later.rounded)
            target = max(
                (item for item in reversed(setup.candidates) if item.price.rounded < ceiling),
                key=lambda item: item.price.rounded, default=None,
            )
            previous_side_close = previous.bid_close
        if target is None:
            return None

        indicators = dict(setup.sweep_indicators)
        indicators["zone_time"] = str(zone.close_time)
        indicators["target_third_time"] = str(target.third_time)
        record_prices(
            indicators, mid_open=current.mid_open, high=current.high, low=current.low,
            close=current.close, mid_open_prev=previous.mid_open, high_prev=previous.high,
            low_prev=previous.low, close_prev=previous.close,
            structure=setup.structure, structure_prev=setup.structure,
            zone_open=zone.mid_open, zone_close=zone.close, zone_high=zone.high, zone_low=zone.low,
            entry=price, side_close=executable_close, side_close_prev=priced(round_price, previous_side_close),
            stop=setup.stop, target=target.price, target_first_edge=target.first_edge,
            target_extreme_through_sweep=target.extreme_through_sweep,
            target_extreme_after_sweep=later,
        )
        for index, candidate in enumerate(setup.candidates):
            record_prices(indicators, **{f"target_candidate_{index}": candidate.price})

        # [D1] [E7] [E8] [S1] [X3] [P1] 原價與固定倉位比例交引擎，止損止盈由引擎執行。
        return PlaceOrder(
            kind="limit", direction=setup.direction, price=price.raw,
            stop=setup.stop.raw, target=target.price.raw, size_factor=self.size_fraction,
            indicators=indicators,
        )

    def on_bar(self, ctx):
        if ctx.timeframe != "M15" or ctx.symbol != "EURUSD":  # [D1]
            return None
        current = self.update_history(ctx)
        if current is None:
            return None
        if ctx.order is not None:  # [E8]
            return self.manage_order(ctx.round_price, ctx.order, current)
        if ctx.position is not None or len(self.history) < self.lookback:  # [D1] [E8]
            return None

        previous = self.history[-2]
        setup = self.setup
        if setup is not None:  # [E5]
            is_long = setup.direction == "long"
            if is_long:
                invalid = current.low.rounded < setup.sweep.low.rounded
            else:
                invalid = current.high.rounded > setup.sweep.high.rounded
            if invalid:
                self.setup = None
            else:
                if is_long:
                    crossed = previous.close.rounded <= setup.structure.rounded < current.close.rounded
                    extreme = current.high
                else:
                    crossed = current.close.rounded < setup.structure.rounded <= previous.close.rounded
                    extreme = current.low
                # [X3] 清掃後只需累積一個極值即可判定所有候選是否已觸及。
                later = setup.later_extreme
                if later is None or (is_long and extreme.rounded > later.rounded) or (
                    not is_long and extreme.rounded < later.rounded
                ):
                    setup.later_extreme = extreme
                if crossed:  # [E4] [E5] [F1]
                    self.setup = None
                    return self.place_on_breakout(ctx.round_price, setup, current, previous)
                # [E6] 突破根與清掃根都不參與反向 K 線選擇。
                if is_long and current.close.rounded < current.mid_open.rounded:
                    setup.zone = current
                elif not is_long and current.close.rounded > current.mid_open.rounded:
                    setup.zone = current

        replacement = self.find_sweep(ctx.round_price, current)
        if replacement is not None:  # [E5]
            self.setup = replacement
        return None
