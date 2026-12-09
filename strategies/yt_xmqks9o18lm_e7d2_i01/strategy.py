"""美股開盤時段首回撤順勢策略。"""

from dataclasses import dataclass
from math import isfinite, isnan

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema


DEFAULTS = {
    "ny_open_minute": 570,
    "entry_minutes": 90,
    "trend_bars": 3,
    "or_short": 1,
    "or_medium": 5,
    "or_long": 15,
    "ema_period": 9,
    "ema_warmup_periods": 5,
    "stop_buffer": 0.1,
    "rr_multiple": 2.0,
}
RANGES = {'entry_minutes': (60, 120), 'trend_bars': (3, 6), 'or_short': (1, 3), 'or_medium': (4, 8), 'or_long': (10, 20), 'ema_period': (6, 15), 'ema_warmup_periods': (3, 8), 'stop_buffer': (0.1, 0.5), 'rr_multiple': (1.5, 2.5)}

NEW_YORK = "America/New_York"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
MINUTE_NS = int(np.timedelta64(1, "m") / np.timedelta64(1, "ns"))
POINT_PRICE = float("0.0001")
OPENING_RANGES = ("or_short", "or_medium", "or_long")


@dataclass(frozen=True, slots=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True, slots=True)
class Bar:
    open_ns: int
    close_ns: int
    open_px: Price
    high: Price
    low: Price
    close_px: Price
    bid_high: float
    bid_low: float
    bid_close: float
    ask_high: float
    ask_low: float
    ask_close: float


@dataclass(frozen=True, slots=True)
class TouchCheck:
    bar: Bar
    prev: Bar
    candidates: tuple
    hits: tuple
    daily_close_ns: int | None


def price(ctx, value):
    # [D1] 計算保留原值，比較使用平台取整值。
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else float("nan"))


def timestamps(frame, column):
    return frame[column].to_numpy(dtype="datetime64[ns]").view(np.int64)


def record_price(snapshot, name, value):
    snapshot[name] = value.raw if isfinite(value.raw) else None
    snapshot[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None


def record_touch(snapshot, prefix, check):
    snapshot[f"{prefix}_close_ns"] = check.bar.close_ns
    snapshot[f"{prefix}_prev_close_ns"] = check.prev.close_ns
    snapshot[f"{prefix}_hits"] = ",".join(check.hits)
    snapshot[f"{prefix}_d1_close_ns"] = check.daily_close_ns
    record_price(snapshot, f"{prefix}_high", check.bar.high)
    record_price(snapshot, f"{prefix}_low", check.bar.low)
    record_price(snapshot, f"{prefix}_close_prev", check.prev.close_px)
    for name, lower, upper in check.candidates:
        record_price(snapshot, f"{prefix}_{name}_lower", lower)
        record_price(snapshot, f"{prefix}_{name}_upper", upper)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif (
                isinstance(value, (bool, np.bool_))
                or not isinstance(value, (int, float, np.integer, np.floating))
            ):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(value, (np.integer, np.floating)):
                value = value.item()
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            self.params[name] = value
        self.warmup_count = self.params["ema_period"] * self.params["ema_warmup_periods"]
        self.lookback = self.params["entry_minutes"] + self.warmup_count
        self.ema_alpha = 2 / (self.params["ema_period"] + 1)
        self.stop_offset = self.params["stop_buffer"] * POINT_PRICE

        self.day_end_ns = None
        self.window_start_ns = None
        self.window_end_ns = None
        self.range_end_ns = ()
        self.opening_ranges = [None for name in OPENING_RANGES]
        self.day_high = None
        self.day_low = None
        self.ema_value = None
        self.ema_pending = []
        self.prev_bar = None
        self.prev_bear_before = None
        self.prev_bull_before = None
        self.last_bear = None
        self.last_bull = None
        self.run_direction = 0
        self.run_bars = []
        self.trend_direction = 0
        self.trend_origin = None
        self.zone_bar = None
        self.pullback_start = None
        self.pullback_finished = False
        self.first_touch = None

    def clear_trend(self):
        # [D3] [D4] 失效時清除原趨勢及首回撤。
        self.run_direction = 0
        self.run_bars = []
        self.trend_direction = 0
        self.trend_origin = None
        self.zone_bar = None
        self.pullback_start = None
        self.pullback_finished = False
        self.first_touch = None

    def clear_window(self):
        # [F2] 觀察窗狀態只在本窗有效。
        self.clear_trend()
        self.opening_ranges = [None for name in OPENING_RANGES]
        self.day_high = None
        self.day_low = None
        self.ema_value = None
        self.ema_pending = []
        self.prev_bar = None
        self.prev_bear_before = None
        self.prev_bull_before = None
        self.last_bear = None
        self.last_bull = None

    def set_day(self, timestamp):
        # [F1] [F2] 以紐約當地日期建窗，日界與起點各自依當地時區換算。
        self.clear_window()
        local_day = timestamp.tz_convert(NEW_YORK).tz_localize(None).normalize()
        next_day = local_day + np.timedelta64(1, "D")
        self.day_end_ns = next_day.tz_localize(NEW_YORK).value
        self.window_start_ns = None
        self.window_end_ns = None
        self.range_end_ns = ()
        if local_day.day_name() in WEEKDAYS:
            start = local_day + np.timedelta64(self.params["ny_open_minute"], "m")
            self.window_start_ns = start.tz_localize(NEW_YORK).value
            self.window_end_ns = self.window_start_ns + self.params["entry_minutes"] * MINUTE_NS
            self.range_end_ns = tuple(
                self.window_start_ns + self.params[name] * MINUTE_NS for name in OPENING_RANGES
            )

    def warm_ema(self, bid_close, ask_close, stop_index):
        # [D7] 每窗從指定的窗前根數開始，以庫函數預熱及處理缺值。
        start_index = max(0, stop_index - self.warmup_count)
        closes = (bid_close[start_index:stop_index] + ask_close[start_index:stop_index]) / 2
        if not len(closes):
            return
        values = ema(closes, self.params["ema_period"])
        if not isnan(values[-1]):
            self.ema_value = float(values[-1])
        else:
            missing = np.flatnonzero(np.isnan(closes))
            valid_start = int(missing[-1]) + 1 if len(missing) else 0
            self.ema_pending = closes[valid_start:].tolist()

    def advance_ema(self, close_px):
        # [D7] 先判定觸位，再把剛收盤的輸入加入 EMA。
        if isnan(close_px):
            self.ema_value = None
            self.ema_pending = []
        elif self.ema_value is not None:
            self.ema_value = self.ema_alpha * close_px + (1 - self.ema_alpha) * self.ema_value
        else:
            self.ema_pending.append(close_px)
            if len(self.ema_pending) == self.params["ema_period"]:
                self.ema_value = float(ema(self.ema_pending, self.params["ema_period"])[-1])
                self.ema_pending = []

    def update_levels(self, bar):
        # [D5] [D6] 更新開盤區間的原值極值。
        for index, end_ns in enumerate(self.range_end_ns):
            if bar.close_ns <= end_ns:
                bounds = self.opening_ranges[index]
                high, low = bounds if bounds is not None else (None, None)
                if isfinite(bar.high.raw):
                    high = bar.high.raw if high is None else max(high, bar.high.raw)
                if isfinite(bar.low.raw):
                    low = bar.low.raw if low is None else min(low, bar.low.raw)
                self.opening_ranges[index] = (high, low)

        # [X1] [X2] 止盈候選用可平倉側的日內極值，包含訊號根。
        if isfinite(bar.bid_high):
            self.day_high = bar.bid_high if self.day_high is None else max(self.day_high, bar.bid_high)
        if isfinite(bar.ask_low):
            self.day_low = bar.ask_low if self.day_low is None else min(self.day_low, bar.ask_low)

    def update_trend(self, bar, prev):
        # [D3] 先檢查已確認趨勢是否失效。失效根可成為下一段序列的第一根。
        if self.trend_direction:
            if bar.close_px.rounded * self.trend_direction < self.trend_origin.rounded * self.trend_direction:
                self.clear_trend()
                return False
            return True

        # [D2] [D3] 高低點同向移動才延長序列。
        direction = 0
        if prev is not None and prev.close_ns == bar.open_ns:
            if bar.high.rounded > prev.high.rounded and bar.low.rounded > prev.low.rounded:
                direction = 1
            elif bar.high.rounded < prev.high.rounded and bar.low.rounded < prev.low.rounded:
                direction = -1
        if not direction:
            self.run_direction = 0
            self.run_bars = []
            return False

        if direction != self.run_direction:
            self.run_direction = direction
            self.run_bars = [prev]
            # [D8] 只用序列第一根之前的反向實體。
            self.zone_bar = self.prev_bear_before if direction == 1 else self.prev_bull_before
        self.run_bars.append(bar)
        if len(self.run_bars) == self.params["trend_bars"]:
            self.trend_direction = direction
            first = self.run_bars[0]
            self.trend_origin = first.low if direction == 1 else first.high
        return False

    def check_touch(self, ctx, bar, prev):
        # [D5] [D6] 開盤區間終點不晚於本根開盤才可使用。
        candidates = []
        for name, end_ns, bounds in zip(OPENING_RANGES, self.range_end_ns, self.opening_ranges):
            if bounds is not None and end_ns <= bar.open_ns:
                value = bounds[0] if self.trend_direction == 1 else bounds[1]
                if value is not None:
                    boundary = price(ctx, value)
                    candidates.append((name, boundary, boundary))

        # [D6] 選本根開盤時已完成的最近一根 D1。
        daily = ctx.bars("D1", 2)
        daily_close_ns = None
        if len(daily):
            closed_at = timestamps(daily, "close_time")
            index = int(closed_at.searchsorted(bar.open_ns, side="right")) - 1
            if index >= 0:
                daily_close_ns = int(closed_at[index])
                for field in ("high", "low"):
                    bid = daily[f"bid_{field}"].to_numpy()[index]
                    ask = daily[f"ask_{field}"].to_numpy()[index]
                    boundary = price(ctx, (bid + ask) / 2)
                    candidates.append((f"d1_{field}", boundary, boundary))

        # [D7] [D8] 均線取前一根，單根區域沿用趨勢確認時的邊界。
        if self.ema_value is not None:
            boundary = price(ctx, self.ema_value)
            candidates.append(("ema", boundary, boundary))
        if self.zone_bar is not None:
            candidates.append(("candle_zone", self.zone_bar.low, self.zone_bar.high))

        # [E6] 先確認來向，再檢查本根高低是否與區域相交。
        hits = []
        for name, lower, upper in candidates:
            if self.trend_direction == 1:
                approached = prev.close_px.rounded >= upper.rounded
            else:
                approached = prev.close_px.rounded <= lower.rounded
            if approached and bar.low.rounded <= upper.rounded and bar.high.rounded >= lower.rounded:
                hits.append(name)
        return TouchCheck(bar, prev, tuple(candidates), tuple(hits), daily_close_ns)

    def update_pullback(self, ctx, bar, prev, may_signal):
        # [D4] [E1] [E2] 僅追蹤有效趨勢的第一段回撤。
        is_long = self.trend_direction == 1
        if self.pullback_start is None:
            if is_long:
                started = bar.low.rounded < prev.low.rounded
            else:
                started = bar.high.rounded > prev.high.rounded
            if not started:
                return None
            self.pullback_start = (bar, prev)

        # [E6] 回撤開始根及結束根都計入。
        check = self.check_touch(ctx, bar, prev)
        if check.hits and self.first_touch is None:
            self.first_touch = check

        # [D4] [E4] [E5] 等待收盤嚴格越過前一根極值。
        if is_long:
            confirmed = bar.close_px.rounded > prev.high.rounded
        else:
            confirmed = bar.close_px.rounded < prev.low.rounded
        if not confirmed:
            return None
        self.pullback_finished = True

        # [E3] [F3] 觸位與空倉條件只限制發單，首回撤仍然結束。
        if self.first_touch is None or not may_signal or ctx.position is not None or ctx.order is not None:
            return None
        return self.make_entry(ctx, bar, prev, check, is_long)

    def make_entry(self, ctx, bar, prev, check, is_long):
        # [S1] [S2] [E7] 用訊號根的可平倉側極值設止損及可開倉側收盤作參考。
        if is_long:
            direction = "long"
            side = 1
            reference = price(ctx, bar.ask_close)
            stop = price(ctx, bar.bid_low - self.stop_offset)
            extreme = self.day_high
        else:
            direction = "short"
            side = -1
            reference = price(ctx, bar.bid_close)
            stop = price(ctx, bar.ask_high + self.stop_offset)
            extreme = self.day_low

        # [X1] [X2] 日內極值位於獲利側才用，否則用原值風險價差計算目標。
        day_extreme = price(ctx, extreme if extreme is not None else float("nan"))
        use_extreme = day_extreme.rounded * side > reference.rounded * side
        if use_extreme:
            target = day_extreme
        else:
            target = price(ctx, reference.raw + self.params["rr_multiple"] * (reference.raw - stop.raw))

        # [E7] 嚴格夾住參考價才送出市價開倉，價格送原值。
        if not stop.rounded * side < reference.rounded * side < target.rounded * side:
            return None

        snapshot = {
            "window_start_ns": self.window_start_ns,
            "window_end_ns": self.window_end_ns,
            "signal_open_ns": bar.open_ns,
            "signal_close_ns": bar.close_ns,
            "ema_seed": "sma",
            "target_basis": "day_extreme" if use_extreme else "risk_multiple",
        }
        for name, value, previous in (
            ("mid_open", bar.open_px, prev.open_px),
            ("mid_high", bar.high, prev.high),
            ("mid_low", bar.low, prev.low),
            ("mid_close", bar.close_px, prev.close_px),
        ):
            record_price(snapshot, name, value)
            record_price(snapshot, f"{name}_prev", previous)
        record_price(snapshot, "trend_origin", self.trend_origin)
        for index, trend_bar in enumerate(self.run_bars):
            snapshot[f"trend_{index}_open_ns"] = trend_bar.open_ns
            record_price(snapshot, f"trend_{index}_high", trend_bar.high)
            record_price(snapshot, f"trend_{index}_low", trend_bar.low)
        if self.zone_bar is not None:
            snapshot["zone_open_ns"] = self.zone_bar.open_ns
            record_price(snapshot, "zone_mid_open", self.zone_bar.open_px)
            record_price(snapshot, "zone_mid_close", self.zone_bar.close_px)

        start, start_prev = self.pullback_start
        snapshot["pullback_start_close_ns"] = start.close_ns
        record_price(snapshot, "pullback_start_extreme", start.low if is_long else start.high)
        record_price(snapshot, "pullback_start_extreme_prev", start_prev.low if is_long else start_prev.high)
        record_touch(snapshot, "touch", self.first_touch)
        if self.first_touch is not check:
            record_touch(snapshot, "signal_touch", check)
        record_price(snapshot, "entry_reference", reference)
        record_price(snapshot, "day_extreme", day_extreme)
        record_price(snapshot, "stop", stop)
        record_price(snapshot, "target", target)

        # [X3] 固定止損、止盈由引擎管理，可跨日。
        # [P1] 使用全部平台基礎倉位。
        return Open(direction, stop=stop.raw, target=target.raw, indicators=snapshot, size_factor=1)

    def process_bar(self, ctx, bar, may_signal):
        prev = self.prev_bar
        self.update_levels(bar)
        active = self.update_trend(bar, prev)
        instruction = None
        if active and not self.pullback_finished:
            instruction = self.update_pullback(ctx, bar, prev, may_signal)

        # [D8] 保存上一根之前的反向 K 線候選供下一段序列使用。
        self.prev_bear_before = self.last_bear
        self.prev_bull_before = self.last_bull
        if bar.close_px.rounded < bar.open_px.rounded:
            self.last_bear = bar
        elif bar.close_px.rounded > bar.open_px.rounded:
            self.last_bull = bar
        self.prev_bar = bar
        self.advance_ema(bar.close_px.raw)
        return instruction

    def on_bar(self, ctx):
        now = ctx.now
        now_ns = now.value
        if self.day_end_ns is None or now_ns >= self.day_end_ns:
            self.set_day(now)

        # [F1] [F2] 窗外無新訊號，已有持倉仍由引擎管理。
        if self.window_start_ns is None or now_ns <= self.window_start_ns or now_ns >= self.window_end_ns:
            if self.prev_bar is not None:
                self.clear_window()
            return None

        if self.prev_bar is None:
            need = self.lookback
        else:
            elapsed = now_ns - self.prev_bar.close_ns
            if elapsed <= 0:
                return None
            need = min(self.lookback, (elapsed + MINUTE_NS - 1) // MINUTE_NS)

        frame = ctx.bars("M1", need)
        if not len(frame):
            return None
        # [D1] 只處理窗內新收盤根。價格欄一次取出供個別新根使用。
        opened_at = timestamps(frame, "open_time")
        closed_at = timestamps(frame, "close_time")
        if closed_at[-1] != now_ns:
            return None
        first = int(opened_at.searchsorted(self.window_start_ns))
        if self.prev_bar is not None:
            first = max(first, int(closed_at.searchsorted(self.prev_bar.close_ns, side="right")))
        if first == len(frame):
            return None

        bid_open = frame["bid_open"].to_numpy()
        bid_high = frame["bid_high"].to_numpy()
        bid_low = frame["bid_low"].to_numpy()
        bid_close = frame["bid_close"].to_numpy()
        ask_open = frame["ask_open"].to_numpy()
        ask_high = frame["ask_high"].to_numpy()
        ask_low = frame["ask_low"].to_numpy()
        ask_close = frame["ask_close"].to_numpy()
        if self.prev_bar is None:
            warmup_end = int(closed_at.searchsorted(self.window_start_ns, side="right"))
            self.warm_ema(bid_close, ask_close, warmup_end)

        new_bars = slice(first, None)
        mid_open = (bid_open[new_bars] + ask_open[new_bars]) / 2
        mid_high = (bid_high[new_bars] + ask_high[new_bars]) / 2
        mid_low = (bid_low[new_bars] + ask_low[new_bars]) / 2
        mid_close = (bid_close[new_bars] + ask_close[new_bars]) / 2
        instruction = None
        for offset, index in enumerate(range(first, len(frame))):
            bar = Bar(
                int(opened_at[index]), int(closed_at[index]),
                price(ctx, mid_open[offset]),
                price(ctx, mid_high[offset]),
                price(ctx, mid_low[offset]),
                price(ctx, mid_close[offset]),
                float(bid_high[index]), float(bid_low[index]), float(bid_close[index]),
                float(ask_high[index]), float(ask_low[index]), float(ask_close[index]),
            )
            instruction = self.process_bar(ctx, bar, may_signal=bar.close_ns == now_ns)
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
