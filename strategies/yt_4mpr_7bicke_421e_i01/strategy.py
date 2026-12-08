"""日線三級回調區與 H4 結構突破。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import sma


DEFAULTS = {
    "ma_first": 20,
    "ma_second": 50,
    "ma_third": 200,
    "swing_span": 2,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}
RANGES = {'ma_first': (15, 30), 'ma_second': (40, 70), 'ma_third': (150, 250), 'swing_span': (1, 3), 'stop_buffer': (0.1, 2.0), 'size_factor': (0.5, 1.0)}
INTEGER_PARAMS = ("ma_first", "ma_second", "ma_third", "swing_span")

# [S2] 基本資訊指定的 XAUUSD 點值。
PRICE_PER_POINT = float("0.01")
# [D3] 每組由一個擺高及一個擺低構成。
STRUCTURE_PAIRS = ("a", "b", "c")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Swing:
    kind: str
    price: Price
    open_time: object
    stop_quote: float | None = None


@dataclass(frozen=True)
class Level:
    swing: Swing
    registered_at: object


@dataclass(frozen=True)
class Touch:
    close_time: object
    high: Price
    low: Price
    reference: Price


def midpoint(bars, field):
    # [D2] 均線和結構用同根 K 線的未取整中間價。
    bid = bars[f"bid_{field}"].to_numpy(dtype=float, na_value=np.nan)
    ask = bars[f"ask_{field}"].to_numpy(dtype=float, na_value=np.nan)
    return (bid + ask) / 2


def compared_price(ctx, raw):
    # [D2] 比較兩側都用平台品種精度。
    if not isfinite(raw):
        return None
    return Price(float(raw), ctx.round_price(raw))


def record_price(snapshot, key, price):
    if price is not None:
        snapshot[key] = price.raw
        snapshot[f"{key}_r"] = price.rounded


def daily_average(ctx, closes, end, period):
    # [D2] [D5] SMA 僅使用這個窗口，隔離窗口之前的缺值。
    if end < period:
        return None
    return compared_price(ctx, sma(closes[end - period:end], period)[-1])


def confirm_swing(ctx, highs, lows, span, snapshot, prefix):
    # [D3] [D5] 當前根為最末一根右側 K 線。
    if len(highs) != 2 * span + 1 or not (np.isfinite(highs).all() and np.isfinite(lows).all()):
        return None
    high_prices = [compared_price(ctx, value) for value in highs]
    low_prices = [compared_price(ctx, value) for value in lows]
    center_high = high_prices[span]
    center_low = low_prices[span]
    for index, (high, low) in enumerate(zip(high_prices, low_prices)):
        offset = index - span
        record_price(snapshot, f"{prefix}_swing_high_{offset}", high)
        record_price(snapshot, f"{prefix}_swing_low_{offset}", low)
    other_highs = high_prices[:span] + high_prices[span + 1:]
    other_lows = low_prices[:span] + low_prices[span + 1:]
    is_high = all(center_high.rounded > high.rounded for high in other_highs)
    is_low = all(center_low.rounded < low.rounded for low in other_lows)
    if is_high == is_low:
        return None
    return ("high", center_high) if is_high else ("low", center_low)


def make_touch(close_time, high, low, reference):
    # [F3] 高低區間的兩個端點均包含在內。
    if reference is not None and high is not None and low is not None:
        if low.rounded <= reference.rounded <= high.rounded:
            return Touch(close_time, high, low, reference)
    return None


def record_touch(snapshot, prefix, touch):
    if touch is not None:
        snapshot[f"{prefix}_time"] = touch.close_time.isoformat()
        record_price(snapshot, f"{prefix}_high", touch.high)
        record_price(snapshot, f"{prefix}_low", touch.low)
        record_price(snapshot, f"{prefix}_reference", touch.reference)


class Strategy:
    title = "日線三級回調區與 H4 結構突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if name in RANGES:
                allowed_types = (int,) if name in INTEGER_PARAMS else (int, float)
                if type(value) not in allowed_types:
                    raise ValueError(f"{name} 的參數型別不正確")
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須介於 {lower} 與 {upper} 之間")
            else:
                default = DEFAULTS[name]
                if type(value) is not type(default) or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
        self.params = values

        # [D1] [D5] 依已校驗的參數設定均線及回看窗口。
        self.periods = {layer: self.params[f"ma_{layer}"] for layer in ("first", "second", "third")}
        self.span = self.params["swing_span"]
        self.swing_need = 2 * self.span + 1
        self.daily_need = max(self.periods["third"], self.periods["first"] + 1, self.swing_need)
        self.stop_buffer_price = self.params["stop_buffer"] * PRICE_PER_POINT
        self.size_factor = self.params["size_factor"]
        self.last_daily_time = None
        self.daily_swings = {}
        self.levels = {}
        self.direction = None
        self.layer = None
        self.pending_downgrade = False
        self.ma_usable = False
        self.ma_touch = None
        self.level_touch = None
        self.daily_snapshot = {}
        self.h4_swings = []

    def update_daily(self, ctx):
        # [D5] 先查看最新收盤時刻。只有新日線才計算日線指標。
        latest = ctx.bars("D1", 1)
        if len(latest) == 0:
            return
        latest_time = latest["close_time"].to_numpy(dtype=object)[-1]
        if self.last_daily_time is not None and latest_time <= self.last_daily_time:
            return

        daily = ctx.bars("D1", self.daily_need)
        times = daily["close_time"].to_numpy(dtype=object)
        if self.last_daily_time is None:
            first_new = len(times) - 1
        else:
            first_new = times.searchsorted(self.last_daily_time, side="right")
            new_count = len(times) - first_new
            if new_count > 1 and len(times) == self.daily_need:
                # 為同次判定的第一根待處理日線補齊回看窗口。
                daily = ctx.bars("D1", self.daily_need + new_count - 1)
                times = daily["close_time"].to_numpy(dtype=object)
                first_new = times.searchsorted(self.last_daily_time, side="right")

        opens = daily["open_time"].to_numpy(dtype=object)
        highs = midpoint(daily, "high")
        lows = midpoint(daily, "low")
        closes = midpoint(daily, "close")
        for index in range(first_new, len(times)):
            end = index + 1
            close_time = times[index]
            snapshot = {"d1_close_time": close_time.isoformat()}
            close = compared_price(ctx, closes[index])
            prev_close = compared_price(ctx, closes[index - 1]) if index > 0 else None
            averages = {layer: daily_average(ctx, closes, end, period) for layer, period in self.periods.items()}
            prev_first = daily_average(ctx, closes, index, self.periods["first"])
            record_price(snapshot, "d1_close", close)
            record_price(snapshot, "d1_close_prev", prev_close)
            record_price(snapshot, "ma_first_prev", prev_first)
            for layer, average in averages.items():
                record_price(snapshot, f"ma_{layer}", average)

            start = max(0, end - self.swing_need)
            new_swing = confirm_swing(ctx, highs[start:end], lows[start:end], self.span, snapshot, "d1")
            swing = None
            if new_swing is not None:
                kind, price = new_swing
                swing = Swing(kind, price, opens[index - self.span])
            self.update_levels(close_time, close, prev_close, swing, averages["second"], snapshot)
            self.update_trend(close, prev_close, averages, prev_first)
            high = compared_price(ctx, highs[index])
            low = compared_price(ctx, lows[index])
            self.update_touches(close_time, high, low, averages, snapshot)
            self.last_daily_time = close_time
            self.daily_snapshot = snapshot

    def set_level(self, key, level):
        # [D4] [F3] 更換或刪除水平位時取消其觸及。
        if key == (self.direction, self.layer):
            self.level_touch = None
        if level is None:
            del self.levels[key]
        else:
            self.levels[key] = level

    def update_levels(self, close_time, close, prev_close, swing, second_ma, snapshot):
        # [D4] 三層水平位以擺點確認當日的第二層均線判定登記資格。
        if swing is not None:
            self.daily_swings[swing.kind] = swing
            if second_ma is not None:
                price = swing.price.rounded
                record_price(snapshot, "d1_third_candidate", swing.price)
                if swing.kind == "low" and price <= second_ma.rounded:
                    self.set_level(("long", "third"), Level(swing, close_time))
                elif swing.kind == "high" and price >= second_ma.rounded:
                    self.set_level(("short", "third"), Level(swing, close_time))

        # [D4] 二層水平位使用更新後最新確認的擺點。
        if close is not None and prev_close is not None:
            high = self.daily_swings.get("high")
            low = self.daily_swings.get("low")
            if high is not None:
                record_price(snapshot, "d1_second_long_candidate", high.price)
                if prev_close.rounded <= high.price.rounded < close.rounded:
                    self.set_level(("long", "second"), Level(high, close_time))
            if low is not None:
                record_price(snapshot, "d1_second_short_candidate", low.price)
                if prev_close.rounded >= low.price.rounded > close.rounded:
                    self.set_level(("short", "second"), Level(low, close_time))

        # [D4] 已登記的價位只由之後的日線收盤判定失效。
        if close is not None:
            for key, level in tuple(self.levels.items()):
                if level.registered_at >= close_time:
                    continue
                direction, layer = key
                price = level.swing.price
                record_price(snapshot, f"d1_{layer}_{direction}_level", price)
                invalid = close.rounded < price.rounded if direction == "long" else close.rounded > price.rounded
                if invalid:
                    self.set_level(key, None)

    def update_trend(self, close, prev_close, averages, prev_first):
        # [D5] [F2] 缺值暫停使用均線觸及。方向和層級變更需三條均線。
        self.ma_usable = False
        ready = all(average is not None for average in averages.values())
        if self.direction is None:
            if not ready or close is None or prev_close is None or prev_first is None:
                return
            first_ma = averages["first"]
            if close.rounded > first_ma.rounded and prev_close.rounded > prev_first.rounded:
                self.direction = "long"
            elif close.rounded < first_ma.rounded and prev_close.rounded < prev_first.rounded:
                self.direction = "short"
            else:
                return
            self.layer = "first"

        # [F1] [F2] 逐層往下，同根 D1 重新檢查接手的層級。
        while True:
            if self.pending_downgrade:
                if not ready:
                    return
                self.layer = "second" if self.layer == "first" else "third"
                self.pending_downgrade = False
            average = averages[self.layer]
            if close is None or average is None:
                return
            if self.direction == "long":
                self.ma_usable = close.rounded >= average.rounded
            else:
                self.ma_usable = close.rounded <= average.rounded
            if self.ma_usable:
                return
            self.ma_touch = None
            if self.layer != "third":
                self.level_touch = None
                self.pending_downgrade = True
                continue
            if ready and (self.direction, self.layer) not in self.levels:
                self.direction = None
                self.layer = None
                self.level_touch = None
            return

    def update_touches(self, close_time, high, low, averages, snapshot):
        # [F3] 保存兩個參考價各自的第一筆有效觸及。
        if self.direction is None or self.pending_downgrade:
            return
        record_price(snapshot, "d1_high", high)
        record_price(snapshot, "d1_low", low)
        if self.ma_usable and self.ma_touch is None:
            self.ma_touch = make_touch(close_time, high, low, averages[self.layer])
        level = self.levels.get((self.direction, self.layer))
        if self.level_touch is None and level is not None and level.registered_at < close_time:
            record_price(snapshot, "d1_horizontal_reference", level.swing.price)
            self.level_touch = make_touch(close_time, high, low, level.swing.price)

    def update_h4_swings(self, ctx, bars, snapshot):
        # [D3] 只處理本根所確認的中心擺點。
        if len(bars) < self.swing_need:
            return
        highs = midpoint(bars, "high")
        lows = midpoint(bars, "low")
        candidate = confirm_swing(ctx, highs, lows, self.span, snapshot, "h4")
        if candidate is None:
            return
        kind, price = candidate
        center = len(bars) - 1 - self.span
        center_time = bars["open_time"].to_numpy(dtype=object)[center]
        stop_field = "bid_low" if kind == "low" else "ask_high"
        stop_quote = float(bars[stop_field].to_numpy(dtype=float, na_value=np.nan)[center])
        swing = Swing(kind, price, center_time, stop_quote)
        if self.h4_swings and self.h4_swings[-1].kind == kind:
            last = self.h4_swings[-1].price
            record_price(snapshot, "h4_same_kind_previous", last)
            more_extreme = price.rounded > last.rounded if kind == "high" else price.rounded < last.rounded
            if more_extreme:
                self.h4_swings[-1] = swing
            return
        self.h4_swings.append(swing)
        if len(self.h4_swings) > 2 * len(STRUCTURE_PAIRS):
            del self.h4_swings[0]

    def breaks_structure(self, direction, close, prev_close):
        # [D5] 收盤價格和交替結構須齊備。
        if close is None or prev_close is None or len(self.h4_swings) != 2 * len(STRUCTURE_PAIRS):
            return False
        a_first, a_second, b_first, b_second, c_first, c_second = self.h4_swings
        if direction == "long":
            # [E3] 下降結構之後，丙低抬高且 H4 收盤上穿丙高。
            return (
                a_first.kind == "high"
                and b_first.price.rounded < a_first.price.rounded
                and b_second.price.rounded < a_second.price.rounded
                and c_second.price.rounded > b_second.price.rounded
                and prev_close.rounded <= c_first.price.rounded < close.rounded
            )
        # [E4] 上升結構之後，丙高下移且 H4 收盤下穿丙低。
        return (
            a_first.kind == "low"
            and b_first.price.rounded > a_first.price.rounded
            and b_second.price.rounded > a_second.price.rounded
            and c_second.price.rounded < b_second.price.rounded
            and prev_close.rounded >= c_first.price.rounded > close.rounded
        )

    def record_structure(self, snapshot, close, prev_close):
        record_price(snapshot, "h4_close", close)
        record_price(snapshot, "h4_close_prev", prev_close)
        for index, swing in enumerate(self.h4_swings):
            pair = STRUCTURE_PAIRS[index // 2]
            key = f"h4_{swing.kind}_{pair}"
            record_price(snapshot, key, swing.price)
            snapshot[f"{key}_open_time"] = swing.open_time.isoformat()

    def opening_stop(self, ctx, bars, direction, snapshot):
        # [S1] [S2] 乙、丙的外側擺點與突破根使用原始買低或賣高。
        _, _, _, swing_b, _, swing_c = self.h4_swings
        field = "bid_low" if direction == "long" else "ask_high"
        breakout_quote = float(bars[field].to_numpy(dtype=float, na_value=np.nan)[-1])
        quotes = (swing_b.stop_quote, swing_c.stop_quote, breakout_quote)
        if any(quote is None or not isfinite(quote) for quote in quotes):
            return None
        for label, quote in zip(("b", "c", "breakout"), quotes):
            record_price(snapshot, f"stop_{field}_{label}", compared_price(ctx, quote))
        if direction == "long":
            return min(quotes) - self.stop_buffer_price
        return max(quotes) + self.stop_buffer_price

    def on_bar(self, ctx):
        # [D5] 日線更新完成後，才確認 H4 擺點和評估突破。
        self.update_daily(ctx)
        bars = ctx.bars("H4", self.swing_need)
        if len(bars) < 2:
            return None
        signal_time = bars["close_time"].to_numpy(dtype=object)[-1]
        if signal_time != ctx.now:
            return None
        snapshot = {"h4_close_time": signal_time.isoformat()}
        self.update_h4_swings(ctx, bars, snapshot)

        position = ctx.position
        if position is None:
            # [E1] [E2] [F1] [F3] 只用本方向、本層級先前確認的觸及。
            direction = self.direction
            if direction is None or self.pending_downgrade:
                return None
            ma_touch = self.ma_touch if self.ma_usable else None
            level_touch = self.level_touch
            if not any(touch is not None and touch.close_time < signal_time for touch in (ma_touch, level_touch)):
                return None
        else:
            # [X1] [X2] [S3] 持倉只評估反向結構出場，沿用原止損。
            direction = "short" if position.direction == "long" else "long"

        closes = midpoint(bars, "close")
        close = compared_price(ctx, closes[-1])
        prev_close = compared_price(ctx, closes[-2])
        if not self.breaks_structure(direction, close, prev_close):
            return None
        self.record_structure(snapshot, close, prev_close)

        if position is not None:
            # [X2] 丙段的兩根中心 K 線須於入場成交後或同時開盤。
            c_first, c_second = self.h4_swings[-2:]
            if c_first.open_time >= position.entry_time and c_second.open_time >= position.entry_time:
                snapshot["entry_time"] = position.entry_time.isoformat()
                return Close("H4 反向結構突破", indicators=snapshot)
            return None

        stop = self.opening_stop(ctx, bars, direction, snapshot)
        if stop is None:
            return None
        snapshot.update(self.daily_snapshot)
        snapshot["d1_direction"] = direction
        snapshot["d1_layer"] = self.layer
        record_touch(snapshot, "d1_ma_touch", ma_touch)
        record_touch(snapshot, "d1_level_touch", level_touch)
        level = self.levels.get((direction, self.layer))
        if level_touch is not None and level is not None:
            snapshot["d1_level_registered_at"] = level.registered_at.isoformat()
            snapshot["d1_level_swing_open_time"] = level.swing.open_time.isoformat()
        snapshot["stop"] = stop

        # [E5] [P1] [X2] 市價開倉，送出即消耗觸及，倉位沿用平台基礎比例。
        instruction = Open(direction, stop=stop, indicators=snapshot, size_factor=self.size_factor)
        self.ma_touch = None
        self.level_touch = None
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
