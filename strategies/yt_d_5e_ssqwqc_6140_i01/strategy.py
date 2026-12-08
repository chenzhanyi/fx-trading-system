"""日內 VWAP 回踩順勢策略。"""

from dataclasses import dataclass
from math import isfinite

from fx.backtest.strategy import Modify, Open


DEFAULTS = {"swing_width": 1, "stop_offset": 2, "reward_ratio": 1, "size_factor": 1.0}
RANGES = {'swing_width': (1, 4), 'stop_offset': (1, 3), 'reward_ratio': (1, 2), 'size_factor': (0.5, 1.0)}
BAR_SUFFIXES = ("_prev2", "_prev", "")
PRICE_FIELDS = ("high", "low", "close")


@dataclass(frozen=True, slots=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True, slots=True)
class Swing:
    opened_at: object
    price: Price


@dataclass(frozen=True, slots=True)
class SignalBar:
    opened_at: object
    closed_at: object
    high: Price
    low: Price
    mid_close: Price
    reference: Price | None
    swing_highs: tuple[Swing, ...]
    swing_lows: tuple[Swing, ...]
    structure: int
    bias: int


def trading_day(timestamp):
    # [D2] 用紐約當地鐘點將 K 線歸到交易日結束所在的日期。
    local = timestamp.tz_convert("America/New_York")
    after_cutoff = local.time().isoformat() >= "17:00:00"
    weekday = local.day_name()
    if weekday == "Saturday" or (weekday == "Sunday" and not after_cutoff):
        return None
    if weekday == "Friday" and after_cutoff:
        return None
    return local.toordinal() + after_cutoff


def snapshot_price(snapshot, key, price):
    snapshot[key] = None if price is None else price.raw
    snapshot[f"{key}_r"] = None if price is None else price.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義參數 {sorted(unknown)}")

        values = DEFAULTS | params
        for name, value in values.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            if type(default) is bool:
                allowed_types = (bool,)
            elif bounds is not None and all(type(limit) is int for limit in bounds):
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types:
                raise ValueError(f"{name} 的參數型別無效")

            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
            else:
                lower, upper = bounds
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")

        self.swing_width = values["swing_width"]
        self.swing_window = 2 * self.swing_width + 1
        self.stop_offset = values["stop_offset"]
        self.reward_ratio = values["reward_ratio"]
        self.size_factor = values["size_factor"]
        self.lookback = max(self.swing_window, self.stop_offset + 1, len(BAR_SUFFIXES))
        self.last_close_time = None
        self.segment = None
        self.weight_sum = 0.0
        self.price_weight_sum = 0.0
        self.recent_bars = ()
        self.swing_highs = ()
        self.swing_lows = ()
        self.initial_stops = {}
        self.target_references = {}
        self.closed_count = 0
        self.time_columns = None
        self.weight_columns = None
        self.bid_columns = None
        self.ask_columns = None

    def reference_line(self, high, low, mid_close, volume, round_price):
        # [D3] 累計保留原值。無效權重只略過本根，零權重保留此前的參考線。
        try:
            weight = float(volume)
        except (TypeError, ValueError):
            return None
        if not isfinite(weight) or weight < 0:
            return None
        if weight > 0:
            typical = (high.raw + low.raw + mid_close.raw) / len(PRICE_FIELDS)
            self.weight_sum += weight
            self.price_weight_sum += typical * weight
        if self.weight_sum == 0:
            return None
        line = self.price_weight_sum / self.weight_sum
        return Price(line, round_price(line))

    def update_structure(self, high, low):
        # [D4] 只確認當前收盤時右側窗口剛湊齊的轉折根。
        prior_count = self.swing_window - 1
        if len(self.recent_bars) >= prior_count:
            prior_bars = self.recent_bars[-prior_count:]
            pivot = prior_bars[self.swing_width]
            neighbors = prior_bars[:self.swing_width] + prior_bars[self.swing_width + 1:]
            if (pivot.high.rounded > high.rounded
                    and all(pivot.high.rounded > bar.high.rounded for bar in neighbors)):
                self.swing_highs = self.swing_highs[-1:] + (Swing(pivot.opened_at, pivot.high),)
            if (pivot.low.rounded < low.rounded
                    and all(pivot.low.rounded < bar.low.rounded for bar in neighbors)):
                self.swing_lows = self.swing_lows[-1:] + (Swing(pivot.opened_at, pivot.low),)

        if len(self.swing_highs) == len(self.swing_lows) == 2:
            first_high, last_high = self.swing_highs
            first_low, last_low = self.swing_lows
            if last_high.price.rounded > first_high.price.rounded and last_low.price.rounded > first_low.price.rounded:
                return 1
            if last_high.price.rounded < first_high.price.rounded and last_low.price.rounded < first_low.price.rounded:
                return -1
        return 0

    def advance_bar(self, opened_at, closed_at, source, volume, mid_prices, round_price):
        day = trading_day(opened_at)  # [D2]
        # [D1] [D3] [D4] 日界、來源切換或無單一來源時清空累計段與日內結構。
        segment = (day, source) if day is not None and isinstance(source, str) and source and source != "mixed" else None
        if segment != self.segment:
            self.segment = segment
            self.weight_sum = 0.0
            self.price_weight_sum = 0.0
            self.recent_bars = ()
            self.swing_highs = ()
            self.swing_lows = ()
        if segment is None:
            return

        high, low, mid_close = (Price(float(value), round_price(value)) for value in mid_prices)
        reference = self.reference_line(high, low, mid_close, volume, round_price)  # [D3]
        structure = self.update_structure(high, low)  # [D4]

        bias = 0
        if reference is not None:
            if structure == 1 and mid_close.rounded > reference.rounded:  # [F1]
                bias = 1
            elif structure == -1 and mid_close.rounded < reference.rounded:  # [F2]
                bias = -1
        # [F4] 保存該根收盤時的結構及偏向，以供後續確認。
        bar = SignalBar(opened_at, closed_at, high, low, mid_close, reference,
                        self.swing_highs, self.swing_lows, structure, bias)
        self.recent_bars = self.recent_bars[-(self.lookback - 1):] + (bar,)

    def entry_direction(self):
        # [E3] 段內只保留最近的已收盤 K 線。
        if len(self.recent_bars) < len(BAR_SUFFIXES):
            return None
        approach, pullback, confirm = self.recent_bars[-len(BAR_SUFFIXES):]
        if pullback.reference is None:
            return None
        line_r = pullback.reference.rounded
        if not pullback.low.rounded <= line_r <= pullback.high.rounded:
            return None

        # [F4] 兩次偏向必須同方向。
        direction = None
        if approach.bias == confirm.bias == 1:
            invalidated = pullback.mid_close.rounded < line_r and pullback.structure != 1  # [F3]
            if not invalidated and approach.mid_close.rounded > line_r:  # [E1] [E3]
                if confirm.mid_close.rounded > pullback.high.rounded:  # [E4]
                    direction = "long"
        elif approach.bias == confirm.bias == -1:
            invalidated = pullback.mid_close.rounded > line_r and pullback.structure != -1  # [F3]
            if not invalidated and approach.mid_close.rounded < line_r:  # [E2] [E3]
                if confirm.mid_close.rounded < pullback.low.rounded:  # [E4]
                    direction = "short"
        if direction is not None and trading_day(confirm.closed_at) == self.segment[0]:  # [E3]
            return direction
        return None

    def entry_snapshot(self, stop, stop_side_close):
        snapshot = {"reference_seed": "zero_at_segment_start", "source": self.segment[1]}
        for suffix, bar in zip(BAR_SUFFIXES, self.recent_bars[-len(BAR_SUFFIXES):]):
            snapshot[f"open_time{suffix}"] = bar.opened_at.isoformat()
            snapshot[f"close_time{suffix}"] = bar.closed_at.isoformat()
            snapshot_price(snapshot, f"mid_high{suffix}", bar.high)
            snapshot_price(snapshot, f"mid_low{suffix}", bar.low)
            snapshot_price(snapshot, f"mid_close{suffix}", bar.mid_close)
            snapshot_price(snapshot, f"reference{suffix}", bar.reference)
            for side, swings in (("high", bar.swing_highs), ("low", bar.swing_lows)):
                for age, swing in zip(("latest", "prior"), reversed(swings)):
                    key = f"swing_{side}_{age}{suffix}"
                    snapshot_price(snapshot, key, swing.price)
                    snapshot[f"{key}_time"] = swing.opened_at.isoformat()
        snapshot_price(snapshot, "initial_stop", stop)
        snapshot_price(snapshot, "stop_side_close", stop_side_close)
        return snapshot

    def record_target(self, direction, entry_time, entry_price, initial_stop):
        # [X1] [X3] 以實際成交價計算參考位，僅記錄在策略物件內。
        distance = abs(entry_price - initial_stop) * self.reward_ratio
        self.target_references[entry_time] = entry_price + distance if direction == "long" else entry_price - distance

    def record_fills(self, position, closed_trades):
        # [X3] 入場當根即止損的成交可由已平倉紀錄補記。
        for index in range(self.closed_count, len(closed_trades)):
            trade = closed_trades[index]
            initial_stop = self.initial_stops.pop(trade.signal_time, None)
            if initial_stop is not None and trade.entry_time not in self.target_references:
                self.record_target(trade.direction, trade.entry_time, trade.entry_price, initial_stop)
        self.closed_count = len(closed_trades)
        if position is not None and position.entry_time not in self.target_references:
            self.record_target(position.direction, position.entry_time, position.entry_price, position.stop)

    def on_bar(self, ctx):
        frame = ctx.bars("M1", self.lookback)  # [D2]
        if frame.empty:
            return None
        if self.time_columns is None:
            column = frame.columns.get_loc
            self.time_columns = column("open_time"), column("close_time")
            self.weight_columns = column("source"), column("volume")
            self.bid_columns = tuple(column(f"bid_{field}") for field in PRICE_FIELDS)
            self.ask_columns = tuple(column(f"ask_{field}") for field in PRICE_FIELDS)

        data = frame.to_numpy()
        opened_at_col, closed_at_col = self.time_columns
        closed_at = data[-1, closed_at_col]
        previous_close = self.last_close_time
        if previous_close is not None and closed_at <= previous_close:
            return None
        start = len(data) - 1
        while start > 0 and (previous_close is None or data[start - 1, closed_at_col] > previous_close):
            start -= 1
        new_rows = data[start:]
        mids = (new_rows[:, self.bid_columns] + new_rows[:, self.ask_columns]) / 2
        source_col, volume_col = self.weight_columns
        round_price = ctx.round_price
        for row, mid_prices in zip(new_rows, mids):
            self.advance_bar(row[opened_at_col], row[closed_at_col], row[source_col], row[volume_col], mid_prices, round_price)
        self.last_close_time = closed_at

        position = ctx.position
        self.record_fills(position, ctx.closed_trades)  # [X3]
        if len(data) <= self.stop_offset:
            return None

        # [X2] 成交後由引擎按出場側報價觸發保護止損。
        if position is None:
            if ctx.order is not None:  # [E5]
                return None
            direction = self.entry_direction()
            if direction is None:
                return None
        else:
            direction = position.direction  # [S5] 持倉跨日、跨來源仍照常追蹤。

        # [S1] [S2] 初始和追蹤使用同一根位與出場側報價。
        # [S3] 多單追蹤取買價低點。
        # [S4] 空單追蹤取賣價高點。
        high_col, low_col, close_col = self.bid_columns if direction == "long" else self.ask_columns
        stop_col = low_col if direction == "long" else high_col
        candidate = float(data[-1 - self.stop_offset, stop_col])
        side_close = float(data[-1, close_col])
        if not (isfinite(candidate) and isfinite(side_close)):  # [S2] [S5]
            return None
        candidate_r = round_price(candidate)
        side_close_r = round_price(side_close)
        valid_stop = candidate_r < side_close_r if direction == "long" else candidate_r > side_close_r
        if not valid_stop:  # [S2] [S5]
            return None

        if position is not None:
            existing_r = round_price(position.stop)
            if direction == "long" and candidate_r > existing_r:  # [S5]
                return Modify(stop=candidate)
            if direction == "short" and candidate_r < existing_r:  # [S5]
                return Modify(stop=candidate)
            return None

        snapshot = self.entry_snapshot(Price(candidate, candidate_r), Price(side_close, side_close_r))
        self.initial_stops[ctx.now] = candidate  # [X3]
        return Open(  # [E5] [X3]
            direction, stop=candidate, indicators=snapshot,
            size_factor=self.size_factor,  # [P1]
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
