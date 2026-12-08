"""EURUSD 日線順勢價值區與雙問入場。"""
from dataclasses import dataclass
from math import isfinite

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
    "close_tail": (0.10, 0.20),
    "size_bars": (2, 3),
}

INTEGER_PARAMS = {
    "structure_bars", "swing_span", "ma_period", "atr_period",
    "ma_prior_tests", "flip_tests", "size_bars",
}
ZONE_RANK = {"horizontal": 0, "ma": 1, "trendline": 2}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


@dataclass(frozen=True)
class Band:
    line: Price
    lower: Price
    upper: Price


def band_for(ctx, line, tolerance):
    # [D1] [D5] 先用原值算兩條界線，再各自取整。
    return Band(
        line,
        price(ctx, line.raw - tolerance.raw),
        price(ctx, line.raw + tolerance.raw),
    )


@dataclass(frozen=True)
class Bar:
    index: int
    high: Price
    low: Price
    close: Price
    previous_close: Price
    atr: Price
    tolerance: Price
    ma: Band
    previous_ma: Price


@dataclass(frozen=True)
class Swing:
    center: Bar
    confirmed: Bar
    price: Price


@dataclass
class Level:
    swing: Swing
    support: bool
    role_bar: Bar


@dataclass
class Trendline:
    swings: tuple[Swing, ...]
    slope: float
    break_index: int | None

    def at(self, index):
        # [D9] 以 D1 根數外推，不按日曆時間。
        first = self.swings[0]
        return first.price.raw + (index - first.center.index) * self.slope


@dataclass(frozen=True)
class Zone:
    kind: str
    band: Band
    centers: tuple[int, ...]
    trendline: Trendline | None = None


def tests_band(bar, band, bullish):
    # [D5]
    return (
        bar.high.rounded >= band.lower.rounded
        and bar.low.rounded <= band.upper.rounded
        and (bar.close.rounded >= band.line.rounded if bullish
             else bar.close.rounded <= band.line.rounded)
    )


def ma_tests(bar):
    # [D8] 當根測試、前收與前均線、反側穿越深度。
    ma = bar.ma
    return (
        tests_band(bar, ma, True)
        and bar.previous_close.rounded >= bar.previous_ma.rounded
        and bar.low.rounded >= ma.lower.rounded,
        tests_band(bar, ma, False)
        and bar.previous_close.rounded <= bar.previous_ma.rounded
        and bar.high.rounded <= ma.upper.rounded,
    )


def add_prices(snapshot, **values):
    for name, value in values.items():
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def add_band(snapshot, name, band, suffix=""):
    add_prices(snapshot, **{
        f"{name}{suffix}": band.line,
        f"{name}_lower{suffix}": band.lower,
        f"{name}_upper{suffix}": band.upper,
    })


class Strategy:
    title = "EURUSD 日線順勢價值區與雙問入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須介於 {lower} 和 {upper} 之間")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            if name in INTEGER_PARAMS and value != int(value):
                raise ValueError(f"{name} 必須是整數")
            values[name] = int(value) if name in INTEGER_PARAMS else float(value)

        self.params = values
        self.lookback = max(
            values["structure_bars"] + max(values["ma_period"], values["atr_period"]),
            values["size_bars"],
        ) + 1  # [D2] [F4]
        self.last_close_time = None
        self.history = []
        self.ma_hits = []
        self.ma_runs = [0, 0]
        self.high_swings = []
        self.low_swings = []
        self.levels = {}
        self.trendlines = []

    def clear_history(self):
        self.last_close_time = None
        self.history.clear()
        self.ma_hits.clear()
        self.ma_runs = [0, 0]
        self.high_swings.clear()
        self.low_swings.clear()
        self.levels.clear()
        self.trendlines.clear()

    def record_tests(self, bar, hits):
        # [D2] [D8] 只增減窗口兩端的測試段，窗首的連續測試也算一段。
        for side, passed in enumerate(hits):
            if passed and (not self.ma_hits or not self.ma_hits[-1][side]):
                self.ma_runs[side] += 1
        self.history.append(bar)
        self.ma_hits.append(hits)
        if len(self.history) > self.params["structure_bars"]:
            expired = self.ma_hits.pop(0)
            self.history.pop(0)
            for side, passed in enumerate(expired):
                if passed and not self.ma_hits[0][side]:
                    self.ma_runs[side] -= 1

    def register_trendline(self, ctx):
        # [D9] 新低點確認時，只檢查新形成的連續低點組。
        count = self.params["flip_tests"]
        if len(self.low_swings) < count:
            return
        swings = tuple(self.low_swings[-count:])
        first, second = swings[0], swings[1]
        last = swings[-1]
        if second.price.rounded <= first.price.rounded:
            return
        slope = ((second.price.raw - first.price.raw)
                 / (second.center.index - first.center.index))
        line = Trendline(swings, slope, None)
        error = price(ctx, abs(last.price.raw - line.at(last.center.index)))
        if error.rounded > last.center.tolerance.rounded:
            return

        start = first.center.index - self.history[0].index
        observed = self.history[start:]
        indices = np.arange(first.center.index, self.history[-1].index + 1)
        closes = np.fromiter((bar.close.rounded for bar in observed), dtype=float)
        projected = np.fromiter(
            (ctx.round_price(value) for value in line.at(indices)), dtype=float,
        )
        through_last = indices <= last.center.index
        below = closes < projected
        if np.any(below & through_last):
            return
        breaks = np.flatnonzero(below & ~through_last)
        if len(breaks):
            first_break = int(breaks[0])
            after = slice(first_break + 1, None)
            if np.any(closes[after] > projected[after]):
                return
            line.break_index = int(indices[first_break])
        self.trendlines.append(line)

    def advance_structures(self, ctx, bar, hits):
        self.record_tests(bar, hits)
        span = self.params["swing_span"]
        first_center = self.history[0].index + span

        # [D2] [D3] 保留兩側仍完整落在窗口內的擺點。
        for swings in (self.high_swings, self.low_swings):
            while swings and swings[0].center.index < first_center:
                swings.pop(0)

        # [D7] 只用新收盤推進既有水平位，再登記該根剛確認的擺點。
        for key, level in tuple(self.levels.items()):
            if level.swing.center.index < first_center:
                del self.levels[key]
            elif bar.close.rounded != key:
                level.support = bar.close.rounded > key
                level.role_bar = bar

        # [D9] 每條既有線只與新收盤比較一次。
        remaining = []
        for line in self.trendlines:
            if line.swings[0].center.index < first_center:
                continue
            projected = ctx.round_price(line.at(bar.index))
            if line.break_index is None:
                if bar.close.rounded < projected:
                    line.break_index = bar.index
            elif bar.close.rounded > projected:
                continue
            remaining.append(line)
        self.trendlines = remaining

        width = span * 2 + 1
        if len(self.history) < width:
            return
        window = self.history[-width:]
        center = window[span]
        neighbours = window[:span] + window[span + 1:]
        # [D3] [D7] 同根同價時，後登記的擺動低點保留。
        if all(center.high.rounded > other.high.rounded for other in neighbours):
            swing = Swing(center, bar, center.high)
            self.high_swings.append(swing)
            self.levels[swing.price.rounded] = Level(swing, False, bar)
        if all(center.low.rounded < other.low.rounded for other in neighbours):
            swing = Swing(center, bar, center.low)
            self.low_swings.append(swing)
            self.levels[swing.price.rounded] = Level(swing, True, bar)
            self.register_trendline(ctx)

    def direction(self, ctx):
        # [D4] [F1]
        highs, lows = self.high_swings, self.low_swings
        if len(highs) < 2 or len(lows) < 2:
            return None
        low_before, low_latest = (swing.price.rounded for swing in lows[-2:])
        high_before, high_latest = (swing.price.rounded for swing in highs[-2:])
        if low_latest > low_before and high_latest > high_before:
            return "long"
        if low_latest >= low_before:
            return None
        if high_latest < high_before:
            return "short"
        if len(highs) <= 2 or high_latest <= high_before:
            return None
        old, prior, latest = highs[-(2 + 1):]
        excess = price(ctx, latest.price.raw - prior.price.raw)
        if (
            old.price.rounded > high_before
            and excess.rounded <= latest.center.tolerance.rounded
            and latest.center.close.rounded < high_before
            and latest.confirmed.close.rounded < high_before
        ):
            return "short"
        return None

    def value_zone(self, ctx, bar, bullish, ma_passed):
        # [E3] [E4] 用上一根確定的水平位角色和趨勢線狀態。
        end = bar.low if bullish else bar.high
        horizontal_tests = [
            Zone("horizontal", band_for(ctx, level.swing.price, bar.tolerance),
                 (level.swing.center.index,))
            for level in self.levels.values() if level.support == bullish
        ]
        horizontal = [
            zone for zone in horizontal_tests if tests_band(bar, zone.band, bullish)
        ]
        overlaps = []
        if ma_passed:
            overlaps = [
                (zone, price(ctx, abs(zone.band.line.raw - bar.ma.line.raw)))
                for zone in horizontal
            ]
            groups = [
                zone for zone, gap in overlaps if gap.rounded <= bar.tolerance.rounded
            ]
            if groups:
                selected = min(groups, key=lambda zone: (
                    ctx.round_price(abs(zone.band.line.raw - end.raw)), -zone.centers[0],
                ))
                return (selected, Zone("ma", bar.ma, ())), horizontal_tests, overlaps

        # [D8] 歷史測試段數只限制獨立均線候選。
        candidates = list(horizontal)
        tested = list(horizontal_tests)
        side = 0 if bullish else 1
        if ma_passed and self.ma_runs[side] >= self.params["ma_prior_tests"]:
            zone = Zone("ma", bar.ma, ())
            candidates.append(zone)
            tested.append(zone)

        # [D9] 空方才檢查跌破後的互換位。
        if not bullish:
            for line in self.trendlines:
                if line.break_index is None:
                    continue
                band = band_for(ctx, price(ctx, line.at(bar.index)), bar.tolerance)
                centers = tuple(swing.center.index for swing in line.swings)
                zone = Zone("trendline", band, centers, line)
                tested.append(zone)
                if tests_band(bar, band, False):
                    candidates.append(zone)

        if not candidates:
            return (), tested, overlaps

        # [E4] 同距離先按種類，之後逐一比較由近到遠的中心根。
        def priority(zone):
            distance = price(ctx, abs(zone.band.line.raw - end.raw))
            return (distance.rounded, ZONE_RANK[zone.kind],
                    tuple(-index for index in reversed(zone.centers)))

        return (min(candidates, key=priority),), tested, overlaps

    def target_reference(self, bar, bullish):
        # [X1] [X2] 反向擺點及反向角色的水平位都可作為參考。
        swings = list(self.high_swings if bullish else self.low_swings)
        swings.extend(
            level.swing for level in self.levels.values() if level.support != bullish
        )
        sign = 1 if bullish else -1
        ahead = [
            swing for swing in swings
            if sign * swing.price.rounded > sign * bar.close.rounded
        ]
        reference = min(ahead, key=lambda swing: (
            sign * swing.price.rounded, -swing.center.index, sign * swing.price.raw,
        ), default=None)
        return reference, swings

    def snapshot(self, ctx, bar, previous, quote, quote_prev,
                 size_floor, size_floor_prev, size_now, size_prev, tail, tail_prev,
                 stop, target, extreme, reference, target_candidates,
                 zones, tested, overlaps, bullish):
        snap = {
            "bar_index": bar.index,
            "direction": "long" if bullish else "short",
            "atr_method": "sma",
            "ma_method": "sma",
            "ma_prior_runs": self.ma_runs[0 if bullish else 1],
            "ma_required_runs": self.params["ma_prior_tests"],
            "target_center": reference.center.index,
        }
        add_prices(
            snap,
            high=bar.high, high_prev=previous.high,
            low=bar.low, low_prev=previous.low,
            close=bar.close, close_prev=previous.close,
            quote_close=quote, quote_close_prev=quote_prev,
            atr=bar.atr, atr_prev=previous.atr,
            touch=bar.tolerance, touch_prev=previous.tolerance,
            candle_range=size_now, candle_range_prev=size_prev,
            size_floor=size_floor, size_floor_prev=size_floor_prev,
            tail=tail, tail_prev=tail_prev,
            stop=stop, target=target, stop_extreme=extreme,
            target_reference=reference.price,
        )
        add_band(snap, "ma", bar.ma)
        add_band(snap, "ma", previous.ma, "_prev")
        snap["target_candidates"] = [
            {"center": swing.center.index, "price": swing.price.raw,
             "price_r": swing.price.rounded}
            for swing in target_candidates
        ]

        end = bar.low if bullish else bar.high
        prev_end = previous.low if bullish else previous.high
        snap["zone_kinds"] = [zone.kind for zone in zones]
        for zone in zones:
            line = zone.band.line
            if zone.kind == "ma":
                prior_line = previous.ma.line
            elif zone.trendline is not None:
                prior_line = price(ctx, zone.trendline.at(previous.index))
            else:
                prior_line = line
            add_band(snap, f"zone_{zone.kind}", zone.band)
            add_band(snap, f"zone_{zone.kind}",
                     band_for(ctx, prior_line, previous.tolerance), "_prev")
            add_prices(snap, **{
                f"zone_{zone.kind}_distance": price(ctx, abs(line.raw - end.raw)),
                f"zone_{zone.kind}_distance_prev": price(
                    ctx, abs(prior_line.raw - prev_end.raw),
                ),
            })
        for zone, gap in overlaps:
            if zone in zones:
                add_prices(snap, overlap_gap=gap, overlap_gap_prev=price(
                    ctx, abs(zone.band.line.raw - previous.ma.line.raw),
                ))

        # 歷史核對值以根序和中心根索引連接，保留參與比較的原值與取整值。
        oldest = self.history[0]
        add_prices(snap, first_history_close_prev=oldest.previous_close,
                   first_history_ma_prev=oldest.previous_ma)
        history = []
        for sample, hits in zip(self.history, self.ma_hits):
            item = {"index": sample.index, "ma_long": hits[0], "ma_short": hits[1]}
            add_prices(item, high=sample.high, low=sample.low, close=sample.close,
                       atr=sample.atr, touch=sample.tolerance)
            add_band(item, "ma", sample.ma)
            history.append(item)
        snap["history"] = history
        snap["high_swings"] = [swing.center.index for swing in self.high_swings]
        snap["low_swings"] = [swing.center.index for swing in self.low_swings]
        prior, latest = self.high_swings[-2:]
        add_prices(snap, swing_high=latest.price, swing_high_prev=prior.price,
                   swing_low=self.low_swings[-1].price, swing_low_prev=self.low_swings[-2].price)
        if not bullish and latest.price.rounded > prior.price.rounded:
            snap["upper_spike_center"] = latest.center.index
            snap["upper_spike_confirmed"] = latest.confirmed.index
            add_prices(
                snap, swing_high_older=self.high_swings[-(2 + 1)].price,
                upper_spike=price(ctx, latest.price.raw - prior.price.raw),
                upper_spike_cap=latest.center.tolerance,
                upper_spike_close=latest.center.close,
                upper_spike_confirm_close=latest.confirmed.close,
            )
        levels = []
        for level in self.levels.values():
            item = {"center": level.swing.center.index, "support": level.support,
                    "confirmed": level.swing.confirmed.index, "role_bar": level.role_bar.index}
            add_prices(item, line=level.swing.price, role_close=level.role_bar.close)
            levels.append(item)
        snap["levels"] = levels

        gaps = {zone.centers[0]: gap for zone, gap in overlaps}
        zone_tests = []
        for zone in tested:
            item = {"kind": zone.kind, "centers": list(zone.centers)}
            add_band(item, "line", zone.band)
            add_prices(item, distance=price(ctx, abs(zone.band.line.raw - end.raw)))
            if zone.kind == "horizontal" and zone.centers[0] in gaps:
                add_prices(item, overlap_gap=gaps[zone.centers[0]])
            if zone.trendline is not None:
                line = zone.trendline
                item["break_index"] = line.break_index
                last = line.swings[-1]
                add_prices(item, last_error=price(
                    ctx, abs(last.price.raw - line.at(last.center.index)),
                ), last_tolerance=last.center.tolerance)
                start = zone.centers[0] - oldest.index
                path = []
                for sample in self.history[start:]:
                    step = {"index": sample.index}
                    add_prices(step, line=price(ctx, line.at(sample.index)))
                    path.append(step)
                item["path"] = path
            zone_tests.append(item)
        snap["zone_tests"] = zone_tests
        return snap

    def signal(self, ctx, now, previous, hits, high, low, quote_bid, quote_ask):
        # [F4] ATR 為正才可送出帶保護價的開倉指令。
        if now.atr.rounded <= 0:
            return None

        # [E1] [E2] 第一問看信號根收盤是否位於趨勢所需的一端。
        size = price(ctx, now.high.raw - now.low.raw)
        if size.rounded <= 0:
            return None
        direction = self.direction(ctx)  # [D4] [F1]
        if direction is None:
            return None
        bullish = direction == "long"
        fraction = self.params["close_tail"]
        edge = (now.high.raw - fraction * size.raw if bullish
                else now.low.raw + fraction * size.raw)
        tail = price(ctx, edge)
        if (bullish and now.close.rounded < tail.rounded
                or not bullish and now.close.rounded > tail.rounded):
            return None

        # [F2] [F3] 第二問只用信號根之前的連續 K 線。
        count = self.params["size_bars"]
        sizes = high[-count - 2:] - low[-count - 2:]
        scale = self.params["size_ratio"]
        floor = price(ctx, sizes[1:-1].mean() * scale)
        if size.rounded < floor.rounded:
            return None

        zones, tested, overlaps = self.value_zone(ctx, now, bullish, hits[0 if bullish else 1])
        if not zones:  # [E3] [E4]
            return None
        reference, target_candidates = self.target_reference(now, bullish)
        if reference is None:  # [F4] [X2]
            return None

        # [S1] [S2] [X1] [X2] 在取整相等時以原值決定外側極值。
        sign = 1 if bullish else -1
        end = now.low if bullish else now.high
        extreme = min((end, *(zone.band.line for zone in zones)), key=lambda value: (
            sign * value.rounded, sign * value.raw,
        ))
        stop_raw = extreme.raw - sign * now.atr.raw * self.params["stop_atr"]
        target_raw = reference.price.raw - sign * now.atr.raw * self.params["target_atr"]
        quotes = quote_ask if bullish else quote_bid
        if not all(isfinite(value) for value in (stop_raw, target_raw, quotes[-1])):
            return None  # [F4]
        stop, target = price(ctx, stop_raw), price(ctx, target_raw)
        quote = price(ctx, quotes[-1])
        if not sign * stop.rounded < sign * quote.rounded < sign * target.rounded:
            return None  # [F4]

        size_prev = price(ctx, sizes[-2])
        edge_prev = (previous.high.raw - fraction * size_prev.raw if bullish
                     else previous.low.raw + fraction * size_prev.raw)
        snap = self.snapshot(
            ctx, now, previous, quote, price(ctx, quotes[-2]),
            floor, price(ctx, sizes[:-2].mean() * scale), size, size_prev,
            tail, price(ctx, edge_prev), stop, target, extreme, reference, target_candidates,
            zones, tested, overlaps, bullish,
        )
        # [D1] [E5] [E6] [S3] [X3] [P1] 由引擎開倉並執行固定保護價。
        return Open(direction, stop=stop_raw, target=target_raw, size_factor=1,
                    indicators=snap)

    def on_bar(self, ctx):
        # [D2] 只在指定品種的 D1 收盤判定。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":
            return None
        bars = ctx.bars("D1", self.lookback)
        if len(bars) < self.lookback:  # [F4]
            return None

        # [D2] [E5] [E6] 平台在 D1 收盤呼叫 on_bar，收盤時間用來辨識新根。
        close_times = bars["close_time"].to_numpy()
        if self.last_close_time == close_times[-1]:
            return None

        columns = {
            f"{side}_{field}": bars[f"{side}_{field}"].to_numpy(dtype=float)
            for side in ("bid", "ask") for field in ("high", "low", "close")
        }
        # [D1]
        high, low, close = (
            (columns[f"bid_{field}"] + columns[f"ask_{field}"]) / 2
            for field in ("high", "low", "close")
        )
        last = len(bars) - 1
        window_start = last - self.params["structure_bars"]
        ma_period, atr_period = self.params["ma_period"], self.params["atr_period"]
        range_start = min(window_start - atr_period + 1, last - self.params["size_bars"])
        close_start = window_start - max(ma_period, atr_period)
        if not (
            np.isfinite(high[range_start:]).all()
            and np.isfinite(low[range_start:]).all()
            and np.isfinite(close[close_start:]).all()
        ):
            return None  # [F4]

        # [D2] 只處理尚未入庫的已收盤歷史根。無重疊時從當前窗口重建。
        start = window_start
        if self.last_close_time is not None:
            after = int(close_times.searchsorted(self.last_close_time, side="right"))
            if after >= window_start and after and close_times[after - 1] == self.last_close_time:
                start = after
            else:
                self.clear_history()

        # [D5] [D6] 每批只計算新根與提供其種子所需的前置窗口。
        ma_start, atr_start = start - ma_period, start - atr_period
        moving = sma(close[ma_start:], ma_period)
        atr_values = atr_series(
            high[atr_start:], low[atr_start:], close[atr_start:], atr_period, method="sma",
        )
        if not (np.isfinite(moving[ma_period - 1:]).all()
                and np.isfinite(atr_values[atr_period:]).all()):
            return None  # [F4]

        # [F4] [S3] [X3] 持倉或掛單時仍更新結構，保護價由引擎執行。
        can_enter = ctx.position is None and ctx.order is None
        result = None
        for offset in range(start, last + 1):
            index = self.history[-1].index + 1 if self.history else offset
            average = price(ctx, moving[offset - ma_start])
            atr = price(ctx, atr_values[offset - atr_start])
            tolerance = price(ctx, atr.raw * self.params["touch_atr"])
            # [D8] 窗首也用前一根的收盤與均線。
            if self.history:
                prior = self.history[-1]
                prev_close, prev_ma = prior.close, prior.ma.line
            else:
                prev_close = price(ctx, close[offset - 1])
                prev_ma = price(ctx, moving[offset - ma_start - 1])
            bar = Bar(
                index, price(ctx, high[offset]), price(ctx, low[offset]),
                price(ctx, close[offset]), prev_close, atr, tolerance,
                band_for(ctx, average, tolerance), prev_ma,
            )
            hits = ma_tests(bar)
            # [D2] [E5] [E6] 先以 t 之前的窗口判定，再登記 t 供下一次使用。
            if offset == last and can_enter:
                result = self.signal(
                    ctx, bar, self.history[-1], hits, high, low,
                    columns["bid_close"], columns["ask_close"],
                )
            self.advance_structures(ctx, bar, hits)
            self.last_close_time = close_times[offset]

        if result is not None:
            open_times = bars["open_time"].to_numpy()
            result.indicators.update(
                signal_time=str(ctx.now),
                bar_open_time=str(open_times[-1]), bar_open_time_prev=str(open_times[-2]),
                bar_close_time=str(close_times[-1]), bar_close_time_prev=str(close_times[-2]),
            )
        return result
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
