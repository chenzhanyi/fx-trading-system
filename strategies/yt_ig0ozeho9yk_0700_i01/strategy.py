"""高週期順勢 MACD 動能確認策略。"""

from __future__ import annotations

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import macd


DEFAULTS = {
    "structure_window": 120,
    "swing_width": 2,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "ema_warmup_multiple": 5,
    "stop_margin": 0.1,
    "size_fraction": 1.0,
}
RANGES = {'structure_window': (80, 180), 'swing_width': (1, 4), 'macd_fast': (9, 15), 'macd_slow': (22, 32), 'macd_signal': (6, 12), 'ema_warmup_multiple': (4, 7), 'stop_margin': (0.1, 1.0), 'size_fraction': (0.5, 1.0)}

POINT_PRICE = float("0.0001")  # [D1] 基本信息指定的 EURUSD 一點價格。


class Price(NamedTuple):
    raw: float
    rounded: float


class Candle(NamedTuple):
    time: np.datetime64
    open_mid: Price
    high: Price
    low: Price
    close: Price
    bid_low: Price
    ask_high: Price


class Swing(NamedTuple):
    side: int
    index: int
    time: np.datetime64
    confirmed_at: np.datetime64
    price: Price
    neighbors: tuple[Price, ...]


def price_pair(value, round_price):
    # [D1] 保留原值與比較值。缺值不能通過價格比較。
    raw = float(value)
    return Price(raw, round_price(raw) if isfinite(raw) else float("nan"))


class Structure:
    def __init__(self, length, width):
        self.length = length
        self.width = width
        self.index = -1
        self.last_time = None
        self.recent = []
        self.points = ([], [])

    def advance(self, time, high, low):
        # [D2] 最後一根右側 K 線收盤時，只檢查剛能確認的中心。
        self.index += 1
        self.last_time = time
        self.recent.append((time, (high, low)))
        span = self.width * 2 + 1
        if len(self.recent) > span:
            del self.recent[0]

        removed, added = [], []
        oldest_center = self.index - self.length + 1 + self.width
        for side, swings in enumerate(self.points):
            if swings and swings[0].index < oldest_center:
                removed.append(swings.pop(0))
            if len(self.recent) < span:
                continue

            center_time, center_prices = self.recent[self.width]
            center = center_prices[side]
            neighbors = tuple(prices[side] for i, (_, prices) in enumerate(self.recent)
                              if i != self.width)
            orientation = 1 if side == 0 else -1
            if all(orientation * center.rounded > orientation * neighbor.rounded
                   for neighbor in neighbors):
                swing = Swing(side, self.index - self.width, center_time, time, center, neighbors)
                swings.append(swing)
                added.append(swing)
        return removed, added


def record_price(snapshot, name, price):
    if isfinite(price.rounded):
        snapshot[name] = price.raw
        snapshot[f"{name}_r"] = price.rounded


def swing_snapshot(swing):
    return {
        "time": str(swing.time),
        "confirmed_at": str(swing.confirmed_at),
        "price": swing.price.raw,
        "price_r": swing.price.rounded,
        "neighbors": [price.raw for price in swing.neighbors],
        "neighbors_r": [price.rounded for price in swing.neighbors],
    }


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if name not in RANGES:
                if isinstance(default, bool):
                    valid = value is default
                else:
                    valid = (isinstance(value, (int, float)) and not isinstance(value, bool)
                             and value == default)
                if not valid:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 須為布林值，收到 {value!r}")
            else:
                lower, upper = RANGES[name]
                integer_only = isinstance(lower, int) and isinstance(upper, int)
                allowed_type = int if integer_only else (int, float)
                if isinstance(value, bool) or not isinstance(value, allowed_type) or not lower <= value <= upper:
                    expected = "整數" if integer_only else "數值"
                    raise ValueError(f"{name} 須為 {lower}–{upper} 之間的{expected}，收到 {value!r}")

            self.params[name] = value

        length = self.params["structure_window"]
        width = self.params["swing_width"]
        slowest = max(self.params["macd_fast"], self.params["macd_slow"])
        self.macd_length = slowest * self.params["ema_warmup_multiple"] + self.params["macd_signal"] + 1  # [D3]
        self.h1_length = max(length + 1, self.macd_length)  # [D1] [D2] [D3]
        self.h1 = Structure(length, width)
        self.h4 = Structure(length, width)
        self.h1_recent = []
        # [F4] 兩列各對應擺動高點與低點，欄位用中心 K 線序號循環定位。
        self.levels = np.full((2, length), np.nan)
        self.test_indices = np.full((2, length), -1, dtype=int)
        self.test_directions = np.zeros((2, length), dtype=int)

    def on_bar(self, ctx):
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":  # [D1]
            return None
        bars = ctx.bars("H1", self.h1_length)
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.h1.last_time is None else times.searchsorted(self.h1.last_time, side="right")
        if start == len(times):
            return None

        bid_low = bars["bid_low"].to_numpy()[start:]
        ask_high = bars["ask_high"].to_numpy()[start:]
        close_quotes = (bars["bid_close"].to_numpy(), bars["ask_close"].to_numpy())
        bid_close, ask_close = close_quotes
        # [D1] 中間價的各欄分別取該根 bid 與 ask 的平均。
        highs = (bars["bid_high"].to_numpy()[start:] + ask_high) / 2
        lows = (bid_low + bars["ask_low"].to_numpy()[start:]) / 2
        opens = (bars["bid_open"].to_numpy()[start:] + bars["ask_open"].to_numpy()[start:]) / 2
        closes = (bid_close[start:] + ask_close[start:]) / 2
        round_price = ctx.round_price
        now = ctx.now.to_datetime64()
        instruction = None
        for i, time in enumerate(times[start:]):
            candle = Candle(time, price_pair(opens[i], round_price), price_pair(highs[i], round_price),
                            price_pair(lows[i], round_price), price_pair(closes[i], round_price),
                            price_pair(bid_low[i], round_price), price_pair(ask_high[i], round_price))
            previous = self.h1_recent[-1] if self.h1_recent else None
            self.h1_recent.append(candle)
            if len(self.h1_recent) > self.h1.length + 1:
                del self.h1_recent[0]

            signal_index = self.h1.index + 1
            if previous is not None:
                self.update_tests(candle, previous, signal_index)  # [F4] 更新至當前 H1。
                if candle.time == now:
                    instruction = self.decide(ctx, candle, previous, signal_index, close_quotes)

            # [D2] 當前 H1 確認的擺點從下一次判定起才可用。
            removed, added = self.h1.advance(candle.time, candle.high, candle.low)
            for point in removed:
                self.set_level(point, np.nan)
            for point in added:
                self.set_level(point, point.price.rounded)
        return instruction

    def set_level(self, point, level):
        # [D2] [F4] 隨結構窗口移入或移出候選價位與其測試狀態。
        slot = (point.side, point.index % self.h1.length)
        self.levels[slot] = level
        self.test_indices[slot] = -1
        self.test_directions[slot] = 0

    def update_tests(self, candle, previous, index):
        # [F3] [F4] 未失效的測試須持續收在同一側，兩類擺點皆可測試為支撐或阻力。
        above = candle.close.rounded > self.levels
        below = candle.close.rounded < self.levels
        still_valid = (above & (self.test_directions == 1)) | (below & (self.test_directions == -1))
        self.test_indices[~still_valid] = -1
        self.test_directions[~still_valid] = 0

        support = above & (previous.close.rounded > self.levels) & (candle.low.rounded <= self.levels)
        resistance = below & (previous.close.rounded < self.levels) & (candle.high.rounded >= self.levels)
        self.test_indices[support | resistance] = index
        self.test_directions[support] = 1
        self.test_directions[resistance] = -1

    def trend(self, ctx):
        # [D1] [D2] H4 使用截至此刻已收盤的窗口，包含同一時刻收盤的 H4。
        bars = ctx.bars("H4", self.h4.length)
        if len(bars) < self.h4.length:
            return 0
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.h4.last_time is None else times.searchsorted(self.h4.last_time, side="right")
        if start < len(times):
            highs = (bars["bid_high"].to_numpy()[start:] + bars["ask_high"].to_numpy()[start:]) / 2
            lows = (bars["bid_low"].to_numpy()[start:] + bars["ask_low"].to_numpy()[start:]) / 2
            round_price = ctx.round_price
            for time, high, low in zip(times[start:], highs, lows):
                self.h4.advance(time, price_pair(high, round_price), price_pair(low, round_price))

        # [F2] 最近兩組高低點都須嚴格同向。
        highs, lows = self.h4.points
        if len(highs) < 2 or len(lows) < 2:
            return 0
        high, high_prev = highs[-1].price.rounded, highs[-2].price.rounded
        low, low_prev = lows[-1].price.rounded, lows[-2].price.rounded
        if high > high_prev and low > low_prev:
            return 1
        if high < high_prev and low < low_prev:
            return -1
        return 0

    def decide(self, ctx, candle, previous, index, close_quotes):
        # [E7] [S2] [X2] 成交後由原先的止損及止盈全數出場。
        if ctx.position is not None:
            return None
        order = ctx.order
        if order is not None:
            # [E7] [F2] 撤單只由掛單方向失去同向趨勢觸發。
            order_direction = 1 if order.direction == "long" else -1
            if self.trend(ctx) != order_direction:
                return CancelOrder(reason="H4 結構失去同向趨勢")
            return None
        bid_close, ask_close = close_quotes
        if len(bid_close) < self.macd_length or index < self.h1.length:  # [D1] [D2] [D3]
            return None

        direction = self.trend(ctx)  # [F1] [F2]
        if direction == 0:
            return None
        is_long = direction == 1
        same_side = self.h1.points[0 if is_long else 1]
        latest = same_side[-1] if same_side else None
        pattern_level = previous.high if is_long else previous.low
        close_r = candle.close.rounded
        prev_r = previous.close.rounded

        # [E4] [E5] 收盤破位與吞沒破位分別判斷；優先採用擺點破位價。
        swing_break = (latest is not None and direction * prev_r <= direction * latest.price.rounded
                       and direction * close_r > direction * latest.price.rounded)
        engulf_break = (direction * prev_r < direction * previous.open_mid.rounded
                        and direction * candle.open_mid.rounded <= direction * prev_r
                        and direction * close_r > direction * pattern_level.rounded)
        if not (swing_break or engulf_break):
            return None
        entry = latest.price if swing_break else pattern_level  # [E4] [E5] [E6] [E7]

        # [D3] 每次從指定固定窗口的首個完整週期，以 SMA 為 EMA 種子。
        p = self.params
        window = (bid_close[-self.macd_length:] + ask_close[-self.macd_length:]) / 2
        line, signal, hist = macd(window, p["macd_fast"], p["macd_slow"], p["macd_signal"])
        round_price = ctx.round_price
        momentum = {
            name: (price_pair(series[-1], round_price), price_pair(series[-2], round_price))
            for name, series in (("macd", line), ("signal", signal), ("hist", hist), ("abs_hist", np.abs(hist[-2:])))
        }
        if not all(isfinite(value.rounded) for pair in momentum.values() for value in pair):
            return None
        line_now, line_prev = momentum["macd"]
        signal_now, signal_prev = momentum["signal"]
        hist_now, _ = momentum["hist"]
        abs_now, abs_prev = momentum["abs_hist"]
        zero = price_pair(0, round_price)
        # [E1] [E2] [E3] 形態確認、同向交叉與柱值擴張須同時成立。
        if not (direction * line_prev.rounded <= direction * signal_prev.rounded
                and direction * line_now.rounded > direction * signal_now.rounded
                and direction * hist_now.rounded > zero.rounded and abs_now.rounded > abs_prev.rounded):
            return None

        # [F3] [F4] 同方向先取最近測試，再取取整後最靠近的一側，同價取最新擺點。
        tests = []
        swing_highs, swing_lows = self.h1.points
        test_levels = swing_highs + swing_lows
        for point in test_levels:
            slot = (point.side, point.index % self.h1.length)
            if self.test_directions[slot] == direction:
                tests.append((int(self.test_indices[slot]), point))
        if not tests:
            return None
        test_index, tested = max(tests, key=lambda item: (item[0], direction * item[1].price.rounded,
                                                          item[1].index))

        # [S1] [S2] 訊號與測試首尾都計入，取整後同價採最後一根的原始報價。
        segment = self.h1_recent[-(index - test_index + 1):]
        stop_quotes = [bar.bid_low if is_long else bar.ask_high for bar in segment]
        if not all(isfinite(price.rounded) for price in stop_quotes):
            return None
        extreme_offset, extreme = min(enumerate(stop_quotes),
                                      key=lambda item: (direction * item[1].rounded, -item[0]))
        stop = price_pair(extreme.raw - direction * p["stop_margin"] * POINT_PRICE, round_price)

        # [X1] [X2] 目標在訊號收盤和掛單價之外，取最近價，同價取最新擺點。
        targets = [point for point in same_side if direction * point.price.rounded > direction * close_r
                   and direction * point.price.rounded > direction * entry.rounded]
        if not targets:
            return None
        target = min(targets, key=lambda point: (direction * point.price.rounded, -point.index))
        if not (direction * stop.rounded < direction * entry.rounded < direction * target.price.rounded):  # [E7]
            return None

        # 快照只記錄本次比較及其報價、時點與取整口徑。
        test_bar = segment[0]
        test_prev = self.h1_recent[-len(segment) - 1]
        snapshot = {
            "ema_seed": "sma",
            "signal_time": str(candle.time),
            "test_time": str(test_bar.time),
            "stop_extreme_time": str(segment[extreme_offset].time),
            "tested_swing": swing_snapshot(tested),
            "target_swing": swing_snapshot(target),
            "windows": {
                "target_levels": [point.price.raw for point in same_side],
                "target_levels_r": [point.price.rounded for point in same_side],
                "target_confirmed_at": [str(point.confirmed_at) for point in same_side],
                "test_levels": [point.price.raw for point in test_levels],
                "test_levels_r": [point.price.rounded for point in test_levels],
                "tested_levels": [point.price.raw for _, point in tests],
                "tested_levels_r": [point.price.rounded for _, point in tests],
                "tested_confirmed_at": [str(point.confirmed_at) for _, point in tests],
                "test_times": [str(self.h1_recent[-(index - tested_at + 1)].time) for tested_at, _ in tests],
                "stop_quotes": [price.raw for price in stop_quotes],
                "stop_quotes_r": [price.rounded for price in stop_quotes],
                "closes_after_test": [bar.close.raw for bar in segment[1:]],
                "closes_after_test_r": [bar.close.rounded for bar in segment[1:]],
            },
        }
        for name, (current, prior) in momentum.items():
            record_price(snapshot, name, current)
            record_price(snapshot, f"{name}_prev", prior)
        for name, current, prior in (("open_mid", candle.open_mid, previous.open_mid),
                                     ("high", candle.high, previous.high),
                                     ("low", candle.low, previous.low),
                                     ("close", candle.close, previous.close),
                                     ("bid_low", candle.bid_low, previous.bid_low),
                                     ("ask_high", candle.ask_high, previous.ask_high)):
            record_price(snapshot, name, current)
            record_price(snapshot, f"{name}_prev", prior)
        for name, swings in zip(("h4_swing_high", "h4_swing_low"), self.h4.points):
            record_price(snapshot, name, swings[-1].price)
            record_price(snapshot, f"{name}_prev", swings[-2].price)
            snapshot[f"{name}_swings"] = [swing_snapshot(point) for point in swings[-2:]]
        if latest is not None:
            record_price(snapshot, "breakout_swing_price", latest.price)
            snapshot["breakout_swing"] = swing_snapshot(latest)
        for name, price in (("hist_zero", zero), ("test_level", tested.price), ("test_close", test_bar.close),
                            ("test_close_prev", test_prev.close),
                            ("test_touch", test_bar.low if is_long else test_bar.high),
                            ("stop_extreme", extreme), ("stop", stop), ("entry", entry), ("target", target.price)):
            record_price(snapshot, name, price)
        if len(segment) > 1:
            weakest_close = min((bar.close for bar in segment[1:]), key=lambda price: direction * price.rounded)
            record_price(snapshot, "weakest_close_after_test", weakest_close)

        # [E6] [E7] [S2] [X2] [P1] 向引擎交付原始價、固定保護價與基礎倉位比例。
        return PlaceOrder(kind="limit", direction="long" if is_long else "short", price=entry.raw,
                          stop=stop.raw, target=target.price.raw, size_factor=p["size_fraction"],
                          indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
