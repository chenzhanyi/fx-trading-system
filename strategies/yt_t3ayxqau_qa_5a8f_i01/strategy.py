"""XAUUSD 長盤整突破與雙底／雙頂頸線策略。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "range_bars": 400,
    "atr_period": 14,
    "range_atr_mult": 12,
    "swing_span": 2,
    "leg_tolerance": 0.25,
    "min_reward_risk": 1.5,
    "stop_pad": 0.1,
    "stop_cap": 30,
    "target_lookback": 400,
}
RANGES = {'range_bars': (400, 600), 'atr_period': (10, 20), 'range_atr_mult': (9, 16), 'swing_span': (1, 3), 'leg_tolerance': (0.15, 0.35), 'min_reward_risk': (1.5, 2.25), 'stop_pad': (0.1, 0.5), 'stop_cap': (20, 30), 'target_lookback': (300, 600)}

# [D1] 規則單基本信息所列的點值和報價增量。
PRICE_PER_POINT = float("0.01")
PRICE_INCREMENT = float("0.001")


@dataclass(frozen=True)
class Level:
    raw: float | None
    rounded: float | None


@dataclass(frozen=True)
class Swing:
    index: int
    side: int
    price: Level
    neighbor: Level


@dataclass(frozen=True)
class Breakout:
    index: int
    direction: int
    top: Level
    bottom: Level
    width: Level
    average_range: Level
    width_limit: Level
    close: Level
    close_prev: Level


@dataclass(frozen=True)
class Pattern:
    first: Swing
    middle: Swing
    last: Swing
    extreme: Level
    depth_first: Level
    depth_last: Level
    gap: Level
    gap_limit: Level
    prior_close_extreme: Level


def price_level(ctx, value):
    # [D1] 缺價不進入比較，原值與平台取整值同時保留。
    if not isfinite(value):
        return Level(None, None)
    value = float(value)
    return Level(value, ctx.round_price(value))


def push_maximum(queue, head, oldest, index, value):
    # [D4] 隊首為尚在盤整窗口內的最大值，每筆至多入列、移除各一次。
    while head < len(queue) and queue[head][0] < oldest:
        head += 1
    if head and head * 2 >= len(queue):
        del queue[:head]
        head = 0
    if isfinite(value):
        while len(queue) > head and queue[-1][1] <= value:
            queue.pop()
        queue.append((index, value))
    return head


def record_levels(snapshot, **levels):
    for name, level in levels.items():
        snapshot[name] = level.raw
        snapshot[f"{name}_r"] = level.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        numeric_types = (int, float, np.integer, np.floating)
        for name, value in params.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                if isinstance(default, bool):
                    matches_default = value is default
                else:
                    matches_default = (not isinstance(value, (bool, np.timedelta64))
                                       and isinstance(value, numeric_types) and value == default)
                if not matches_default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            allowed_types = (int, np.integer) if integer_range else numeric_types
            if isinstance(value, (bool, np.timedelta64)) or not isinstance(value, allowed_types):
                expected = "整數" if integer_range else "數值"
                raise ValueError(f"{name} 必須是{expected}，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間，收到 {value!r}")
            self.params[name] = int(value) if integer_range else float(value)

        self.history = max(self.params["range_bars"] + 1,
                           self.params["target_lookback"] + self.params["swing_span"] + 1)
        self.last_close_time = None
        self.next_index = 0
        self.previous_close = Level(None, None)
        self.box_highs = []
        self.box_lows = []
        self.box_high_head = 0
        self.box_low_head = 0
        self.last_box_gap = -1
        self.target_swings = []
        self.target_head = 0
        self.breakout = None
        self.structure_index = None
        self.structure_highs = []
        self.structure_lows = []
        self.pattern_swings = []
        self.pattern = None

    def advance_box(self, index, high, low):
        # [D2] [D4] 本根在判定後入列，供下一根使用。
        oldest = index - self.params["range_bars"] + 1
        if not (isfinite(high) and isfinite(low)):
            self.last_box_gap = index
        self.box_high_head = push_maximum(self.box_highs, self.box_high_head, oldest, index, high)
        self.box_low_head = push_maximum(self.box_lows, self.box_low_head, oldest, index, -low)

    def detect_breakout(self, ctx, index, row, highs, lows, closes, close, compared):
        # [D2] [D4] 箱界及 ATR 均截止於當前之前的最後一根。
        oldest = index - self.params["range_bars"]
        if oldest < 0 or self.last_box_gap >= oldest or close.rounded is None:
            return None
        top = price_level(ctx, self.box_highs[self.box_high_head][1])
        bottom = price_level(ctx, -self.box_lows[self.box_low_head][1])
        compared.update(current_box_top=top, current_box_bottom=bottom)
        if close.rounded > top.rounded:
            direction = 1
        elif close.rounded < bottom.rounded:
            direction = -1
        else:
            return None

        period = self.params["atr_period"]
        window = slice(max(0, row - period - 1), row)
        average_range = atr(highs[window], lows[window], closes[window], period)
        width = price_level(ctx, top.raw - bottom.raw)
        width_limit = price_level(ctx, self.params["range_atr_mult"] * average_range)
        compared.update(current_box_width=width, current_box_width_limit=width_limit)
        if (width.rounded is None or width_limit.rounded is None
                or not 0 < width.rounded <= width_limit.rounded):
            return None
        return Breakout(index, direction, top, bottom, width, price_level(ctx, average_range),
                        width_limit, close, self.previous_close)

    def set_breakout(self, breakout):
        # [F1] [F2] 新登記的突破獨立確認結構與形態。
        self.breakout = breakout
        self.structure_index = None
        self.structure_highs.clear()
        self.structure_lows.clear()
        self.pattern_swings.clear()
        self.pattern = None

    def update_breakout(self, ctx, index, row, highs, lows, closes, close, compared):
        # [F2] 先檢查原箱界，再處理當前箱的突破。
        active = self.breakout
        if active is not None and close.rounded is not None:
            boundary = active.top if active.direction == 1 else active.bottom
            compared["active_box_boundary"] = boundary
            if active.direction * (close.rounded - boundary.rounded) < 0:
                self.set_breakout(None)
        candidate = self.detect_breakout(ctx, index, row, highs, lows, closes, close, compared)
        if candidate is not None and (self.breakout is None or candidate.direction != self.breakout.direction):
            self.set_breakout(candidate)

    def confirmed_swing(self, ctx, index, row, highs, lows, compared):
        # [D3] 檢查左右兩側中最接近成立邊界的價位。雙重擺點不予登記。
        span = self.params["swing_span"]
        if row < 2 * span:
            return None
        center = row - span
        left = slice(center - span, center)
        right = slice(center + 1, row + 1)
        high = price_level(ctx, highs[center])
        low = price_level(ctx, lows[center])
        high_window = highs[center - span:row + 1]
        low_window = lows[center - span:row + 1]
        high_neighbor = Level(None, None)
        low_neighbor = Level(None, None)
        if np.isfinite(high_window).all():
            high_neighbor = price_level(ctx, max(highs[left].max(), highs[right].max()))
        if np.isfinite(low_window).all():
            low_neighbor = price_level(ctx, min(lows[left].min(), lows[right].min()))
        compared.update(swing_center_high=high, swing_high_neighbor=high_neighbor,
                        swing_center_low=low, swing_low_neighbor=low_neighbor)
        is_high = high_neighbor.rounded is not None and high.rounded > high_neighbor.rounded
        is_low = low_neighbor.rounded is not None and low.rounded < low_neighbor.rounded
        if is_high == is_low:
            return None
        if is_high:
            return Swing(index - span, 1, high, high_neighbor)
        return Swing(index - span, -1, low, low_neighbor)

    def keep_target_swings(self, index, swing):
        # [X2] 按中心根數保留歷史擺點，僅在入場觸發時篩選價格。
        if swing is not None:
            self.target_swings.append(swing)
        oldest = index - self.params["target_lookback"]
        head = self.target_head
        while head < len(self.target_swings) and self.target_swings[head].index < oldest:
            head += 1
        if head and head * 2 >= len(self.target_swings):
            del self.target_swings[:head]
            head = 0
        self.target_head = head

    def update_structure_and_pattern(self, ctx, index, row, closes, swing, compared):
        # [F1] [F5] 結構採突破後最近兩高、兩低，確認後固定到突破失效。
        active = self.breakout
        if active is None or swing is None or swing.index <= active.index:
            return
        direction = active.direction
        if self.structure_index is None:
            swings = self.structure_highs if swing.side == 1 else self.structure_lows
            swings.append(swing)
            del swings[:-2]
            highs, lows = self.structure_highs, self.structure_lows
            if len(highs) == 2 and len(lows) == 2:
                # [F3] [F4]
                high_step = highs[-1].price.rounded - highs[-2].price.rounded
                low_step = lows[-1].price.rounded - lows[-2].price.rounded
                if direction * high_step > 0 and direction * low_step > 0:
                    self.structure_index = index
            return

        # [D5] 形態的擺點中心從結構確認之後起算。
        if swing.index <= self.structure_index:
            return
        self.pattern_swings.append(swing)
        count = 2 + 1
        del self.pattern_swings[:-count]
        if len(self.pattern_swings) < count:
            return
        first, middle, last = self.pattern_swings
        if (first.side, middle.side, last.side) != (-direction, direction, -direction):
            return
        neck = middle.price.rounded
        depth_first = price_level(ctx, direction * (neck - first.price.rounded))
        depth_last = price_level(ctx, direction * (neck - last.price.rounded))
        depth = min(depth_first.rounded, depth_last.rounded)
        gap = price_level(ctx, abs(first.price.rounded - last.price.rounded))
        limit = price_level(ctx, depth * self.params["leg_tolerance"])
        compared.update(new_shape_first=first.price, new_shape_neckline=middle.price,
                        new_shape_last=last.price, new_shape_depth_first=depth_first,
                        new_shape_depth_last=depth_last, new_shape_gap=gap, new_shape_gap_limit=limit)
        if depth <= 0 or gap.rounded > limit.rounded:
            return

        prior_closes = closes[row - self.params["swing_span"]:row]
        if not np.isfinite(prior_closes).all():
            return
        prior_side_extreme = prior_closes.max() if direction == 1 else prior_closes.min()
        prior_close = price_level(ctx, prior_side_extreme)
        compared["new_shape_prior_close"] = prior_close
        if direction * (prior_close.rounded - neck) > 0:
            return
        outer_price = min(first.price.raw, last.price.raw) if direction == 1 else max(first.price.raw, last.price.raw)
        self.pattern = Pattern(first, middle, last, price_level(ctx, outer_price),
                               depth_first, depth_last, gap, limit, prior_close)

    def crossed_pattern(self, close):
        # [E1] [E2] [E3] 穿越即消耗形態，開倉條件隨後獨立檢查。
        pattern = self.pattern
        if pattern is None or close.rounded is None:
            return None
        direction = self.breakout.direction
        if direction * (close.rounded - pattern.extreme.rounded) < 0:
            self.pattern = None
            return None
        neck = pattern.middle.price.rounded
        previous = self.previous_close.rounded
        if previous is not None and direction * (previous - neck) <= 0 < direction * (close.rounded - neck):
            self.pattern = None
            return pattern
        return None

    def select_target(self, direction, estimate, first_pattern_index, compared):
        # [X1] [X2] 只看形態左側，按最近的獲利側價位排序，等價取最新中心。
        best = None
        best_key = None
        for cursor in range(self.target_head, len(self.target_swings)):
            swing = self.target_swings[cursor]
            if swing.index >= first_pattern_index:
                break
            if swing.side != direction:
                continue
            compared[f"target_candidate_{cursor - self.target_head}"] = swing.price
            if direction * (swing.price.rounded - estimate.rounded) <= 0:
                continue
            key = (direction * swing.price.rounded, -swing.index)
            if best_key is None or key < best_key:
                best, best_key = swing, key
        return best

    def opening_instruction(self, ctx, pattern, close, quote, previous_quote, compared):
        # [E4] [X3] 持倉維持開倉時附上的固定止損與止盈。
        if ctx.position is not None or ctx.order is not None:
            return None
        active = self.breakout
        direction = active.direction
        # [S1] [S2] [S3] 原始形態極值外移，保留止損原值。
        stop = price_level(ctx, pattern.extreme.raw - direction * self.params["stop_pad"] * PRICE_PER_POINT)
        # [F7]
        estimate = price_level(ctx, quote)
        if estimate.rounded is None or stop.rounded is None:
            return None
        target = self.select_target(direction, estimate, pattern.first.index, compared)
        if target is None:
            return None
        risk = price_level(ctx, direction * (estimate.rounded - stop.rounded))
        reward = price_level(ctx, direction * (target.price.rounded - estimate.rounded))
        risk_cap = price_level(ctx, self.params["stop_cap"] * PRICE_PER_POINT)
        # [S4] [F7] 取整價位相減後仍在同一報價增量網格。
        if not 0 < risk.rounded < risk_cap.rounded or reward.rounded <= 0:
            return None

        # [F6] 用報價增量作整數交叉相乘，避免將恰等於下限的比率判成偏低。
        minimum = self.params["min_reward_risk"]
        numerator, denominator = minimum.as_integer_ratio()
        risk_units = round(risk.rounded / PRICE_INCREMENT)
        reward_units = round(reward.rounded / PRICE_INCREMENT)
        if reward_units * denominator < risk_units * numerator:
            return None

        snapshot = {
            "atr_method": "sma",
            "risk_units": risk_units,
            "reward_units": reward_units,
            "reward_risk": reward_units / risk_units,
            "min_reward_risk": minimum,
        }
        record_levels(snapshot, **compared)
        record_levels(snapshot, close=close, close_prev=self.previous_close,
                      neckline=pattern.middle.price, neckline_prev=pattern.middle.price,
                      shape_extreme=pattern.extreme, estimate=estimate,
                      estimate_prev=price_level(ctx, previous_quote), stop=stop, target=target.price,
                      risk=risk, reward=reward, risk_cap=risk_cap, depth_first=pattern.depth_first,
                      depth_last=pattern.depth_last, leg_gap=pattern.gap, leg_gap_limit=pattern.gap_limit,
                      pattern_prior_close=pattern.prior_close_extreme, breakout_close=active.close,
                      breakout_close_prev=active.close_prev, box_top=active.top, box_bottom=active.bottom,
                      box_width=active.width, box_width_limit=active.width_limit, atr=active.average_range)
        for name, swing in (("shape_first", pattern.first), ("shape_middle", pattern.middle),
                            ("shape_last", pattern.last), ("target_swing", target),
                            ("structure_high_prev", self.structure_highs[-2]),
                            ("structure_high", self.structure_highs[-1]),
                            ("structure_low_prev", self.structure_lows[-2]),
                            ("structure_low", self.structure_lows[-1])):
            record_levels(snapshot, **{name: swing.price, f"{name}_neighbor": swing.neighbor})

        # [E4] [P1] 交由平台以首根可用 M1 開盤執行，採全額基礎倉位。
        return Open("long" if direction == 1 else "short", stop=stop.raw, target=target.price.raw,
                    indicators=snapshot, size_factor=1)

    def on_bar(self, ctx):
        # [D1] 只在指定品種的 M15 收盤判定。
        if ctx.symbol != "XAUUSD" or ctx.timeframe != "M15":
            return None
        bars = ctx.bars("M15", self.history)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        initial = self.last_close_time is None
        if not initial:
            first_new = int(times.searchsorted(self.last_close_time, side="right"))
        if first_new == len(times):
            return None

        # 只計算新增根和 ATR、擺點確認需要的短前綴。
        prefix = max(2 * self.params["swing_span"], self.params["atr_period"] + 1)
        start = max(0, first_new - prefix)
        bid_close = bars["bid_close"].to_numpy()[start:]
        ask_close = bars["ask_close"].to_numpy()[start:]
        closes = (bid_close + ask_close) * 0.5
        highs = (bars["bid_high"].to_numpy()[start:] + bars["ask_high"].to_numpy()[start:]) * 0.5
        lows = (bars["bid_low"].to_numpy()[start:] + bars["ask_low"].to_numpy()[start:]) * 0.5

        instruction = None
        for row in range(first_new - start, len(closes)):
            index = self.next_index
            current = row == len(closes) - 1
            close = price_level(ctx, closes[row])
            compared = {}
            # [F2] 初次判定以前的歷史只初始化盤整窗口與歷史擺點。
            if current or not initial:
                self.update_breakout(ctx, index, row, highs, lows, closes, close, compared)
            swing = self.confirmed_swing(ctx, index, row, highs, lows, compared)
            self.keep_target_swings(index, swing)
            if current or not initial:
                self.update_structure_and_pattern(ctx, index, row, closes, swing, compared)
                pattern = self.crossed_pattern(close)
                if current and pattern is not None:
                    quotes = ask_close if self.breakout.direction == 1 else bid_close
                    instruction = self.opening_instruction(ctx, pattern, close, quotes[row], quotes[row - 1], compared)
            self.advance_box(index, highs[row], lows[row])
            self.previous_close = close
            self.next_index += 1

        self.last_close_time = times[-1]
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
