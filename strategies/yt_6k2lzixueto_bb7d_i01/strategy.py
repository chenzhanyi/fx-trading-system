"""ICT Unicorn 破壞塊與 FVG 重疊策略。"""

from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {
    "pivot_side": 2,
    "stop_buffer": 0.1,
    "reward_risk": 2.0,
    "size_factor": 1.0,
}

# 可調參數的上下限獨立於預設值。
RANGES = {'pivot_side': (1, 3), 'stop_buffer': (0.1, 0.5), 'reward_risk': (1.5, 3.0), 'size_factor': (0.5, 1.0)}

POINT_SIZE = 0.0001  # [S2] EURUSD 一點對應的價格。
SWING_COUNT = 2 + 1
FVG_WINDOW = 2 + 1


class Price(NamedTuple):
    raw: float
    rounded: float


class Candle(NamedTuple):
    close_time: np.datetime64
    open_px: Price
    high: Price
    low: Price
    close: Price


class ObservedCandle(NamedTuple):
    bar: Candle
    last_up: Candle | None
    last_down: Candle | None


class Pivot(NamedTuple):
    is_high: bool
    center: ObservedCandle
    neighbors: tuple[Candle, ...]

    @property
    def price(self):
        return self.center.bar.high if self.is_high else self.center.bar.low


class Setup(NamedTuple):
    direction: str
    pivots: tuple[Pivot, ...]
    block: Candle
    level: Price


class Breakout(NamedTuple):
    setup: Setup
    bar: Candle
    previous: Candle


class Shape(NamedTuple):
    breakout: Breakout
    low: Price
    high: Price


def add_prices(snapshot, **prices):
    for name, price in prices.items():
        snapshot[name] = price.raw
        snapshot[f"{name}_r"] = price.rounded


class Strategy:
    title = "ICT Unicorn 破壞塊與 FVG 重疊策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif isinstance(value, (bool, np.bool_)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if (
                isinstance(lower, int) and isinstance(upper, int)
                and not isinstance(value, (int, np.integer))
            ):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間（含端點）")

        self.pivot_side = int(values["pivot_side"])
        self.window_size = self.pivot_side * 2 + 1
        self.stop_distance = float(values["stop_buffer"]) * POINT_SIZE  # [S2]
        self.reward_risk = float(values["reward_risk"])
        self.size_factor = float(values["size_factor"])

        # [D1] 從首次可見的已收盤 H1 開始建立狀態。
        self.last_close_time = None
        self.window = []
        self.last_up = None
        self.last_down = None
        self.pivots = []
        self.setup = None
        self.pending_breakout = None

    def confirm_pivot(self):
        # [D2] 窗口末根收盤時，只需檢查剛獲確認資格的中心根。
        if len(self.window) < self.window_size:
            return None
        center = self.window[self.pivot_side]
        neighbors = tuple(
            observed.bar for index, observed in enumerate(self.window)
            if index != self.pivot_side
        )
        is_high = all(center.bar.high.rounded > bar.high.rounded for bar in neighbors)
        is_low = all(center.bar.low.rounded < bar.low.rounded for bar in neighbors)
        if is_high == is_low:
            return None
        return Pivot(is_high, center, neighbors)

    def update_pivots(self):
        pivot = self.confirm_pivot()
        if pivot is None:
            return

        # [D2] 同類擺點保留較極端者，同價換成較晚確認者。
        if self.pivots and pivot.is_high == self.pivots[-1].is_high:
            new_price = pivot.price.rounded
            last_price = self.pivots[-1].price.rounded
            if (pivot.is_high and new_price < last_price) or (
                not pivot.is_high and new_price > last_price
            ):
                return
            self.pivots[-1] = pivot
        else:
            self.pivots.append(pivot)
            if len(self.pivots) > SWING_COUNT:
                del self.pivots[0]

        # [D5] 末端 A、B、C 改變後，才建立新的突破候選。
        self.setup = self.current_setup()

    def current_setup(self):
        if len(self.pivots) < SWING_COUNT:
            return None
        a, b, c = self.pivots

        # [D5] B 記住了它收盤時最近的兩種方向 K 線，直接核對 A 至 B。
        if c.is_high:
            if c.price.rounded <= a.price.rounded:
                return None
            direction = "short"
            block = b.center.last_down
        else:
            if c.price.rounded >= a.price.rounded:
                return None
            direction = "long"
            block = b.center.last_up

        if block is None or not a.center.bar.close_time <= block.close_time <= b.center.bar.close_time:
            return None
        if block.high.rounded <= block.low.rounded:
            return None

        if direction == "long":
            level = max(b.price, block.high, key=lambda price: price.rounded)
        else:
            level = min(b.price, block.low, key=lambda price: price.rounded)
        return Setup(direction, tuple(self.pivots), block, level)

    def detect_breakout(self, candle, previous):
        setup = self.setup
        if setup is None:
            return None

        # [D5] 收盤跨越突破價，前收盤可等於突破價。
        level = setup.level.rounded
        if setup.direction == "long":
            # [D3] 空頭訂單塊向上突破，翻轉為多頭破壞塊。
            crossed = candle.close.rounded > level >= previous.close.rounded
        else:
            # [D4] 多頭訂單塊向下突破，翻轉為空頭破壞塊。
            crossed = candle.close.rounded < level <= previous.close.rounded
        if not crossed:
            return None

        # [D5] 此組擺點的首次突破已記錄。
        self.setup = None
        return Breakout(setup, candle, previous)

    def contained_fvg(self, breakout, first, last):
        if breakout is None:
            return None

        # [D6] 候選突破只會是三根窗口的末根或中間根。
        if breakout.setup.direction == "long":
            low, high = first.high, last.low
        else:
            low, high = last.high, first.low
        if not low.rounded < high.rounded:
            return None

        # [F1] 缺口必須完整位於本次同向突破的破壞塊內。
        # [F2] 比較取整後的兩沿，含相等，回傳未取整的缺口兩沿。
        block = breakout.setup.block
        if low.rounded >= block.low.rounded and high.rounded <= block.high.rounded:
            return Shape(breakout, low, high)
        return None

    def advance(self, candle):
        # [D5] 在各根收盤時更新方向 K 線，供日後確認的 B 取用。
        if candle.close.rounded > candle.open_px.rounded:
            self.last_up = candle
        elif candle.close.rounded < candle.open_px.rounded:
            self.last_down = candle

        self.window.append(ObservedCandle(candle, self.last_up, self.last_down))
        if len(self.window) > self.window_size:
            del self.window[0]
        self.update_pivots()

        if len(self.window) < FVG_WINDOW:  # [D6]
            return None
        first = self.window[-FVG_WINDOW].bar
        previous = self.window[-2].bar
        older_breakout = self.pending_breakout
        self.pending_breakout = self.detect_breakout(candle, previous)

        # [E4] 同根優先採最新突破，並在首個合格缺口確認時消耗突破。
        # [D5] 上一根突破在本根完成最後一次缺口檢查。
        shape = self.contained_fvg(self.pending_breakout, first, candle)
        if shape is not None:
            self.pending_breakout = None
            return shape
        return self.contained_fvg(older_breakout, first, candle)

    def order_snapshot(self, shape):
        breakout = shape.breakout
        setup = breakout.setup
        block = setup.block
        first = self.window[-FVG_WINDOW].bar
        previous = self.window[-2].bar
        current = self.window[-1].bar
        snapshot = {
            "fvg_first_time": str(first.close_time),
            "fvg_middle_time": str(previous.close_time),
            "fvg_last_time": str(current.close_time),
            "breakout_time": str(breakout.bar.close_time),
            "block_time": str(block.close_time),
        }
        add_prices(
            snapshot,
            open_px=current.open_px, open_px_prev=previous.open_px,
            close=current.close, close_prev=previous.close,
            high=current.high, high_prev=previous.high,
            low=current.low, low_prev=previous.low,
            fvg_first_high=first.high, fvg_first_low=first.low,
            fvg_low=shape.low, fvg_high=shape.high,
            break_close=breakout.bar.close, break_close_prev=breakout.previous.close,
            break_level=setup.level,
            block_open=block.open_px, block_close=block.close,
            block_low=block.low, block_high=block.high,
        )
        for label, pivot in zip(("a", "b", "c"), setup.pivots):
            prefix = f"pivot_{label}"
            center = pivot.center.bar
            snapshot[f"{prefix}_time"] = str(center.close_time)
            snapshot[f"{prefix}_confirmed_at"] = str(pivot.neighbors[-1].close_time)
            add_prices(snapshot, **{prefix: pivot.price})
            for index, neighbor in enumerate(pivot.neighbors):
                name = f"{prefix}_neighbor_{index}"
                add_prices(snapshot, **{f"{name}_high": neighbor.high, f"{name}_low": neighbor.low})
            add_prices(snapshot, **{f"{prefix}_high": center.high, f"{prefix}_low": center.low})
        return snapshot

    def place_order(self, shape):
        direction = shape.breakout.setup.direction
        if direction == "long":
            price = shape.high.raw  # [E1] 回踩上沿，賣價觸發。
            stop = shape.low.raw - self.stop_distance  # [S1] [S2]
            sign = 1
        else:
            price = shape.low.raw  # [E2] 回踩下沿，買價觸發。
            stop = shape.high.raw + self.stop_distance  # [S2]
            sign = -1

        # [X1] 以固定風險回報比計算止盈。
        # [X2] 以掛價和初始止損的距離計算，持倉交由初始止損止盈出場。
        target = price + sign * self.reward_risk * abs(price - stop)

        # [E3] M1 觸價撮合採回測設定的零穿價門檻。
        # [E4] 不設有效期，由引擎以新掛單替換舊掛單。
        return PlaceOrder(
            kind="limit", direction=direction, price=price, stop=stop, target=target,
            size_factor=self.size_factor,  # [P1]
            indicators=self.order_snapshot(shape),
        )

    def on_bar(self, ctx):
        # [D1] 首次按時序納入可見窗口，之後只納入新收盤的 H1。
        bars = ctx.bars("H1", self.window_size)
        if bars.empty:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.last_close_time is None else times.searchsorted(self.last_close_time, side="right")
        if start == len(times):
            return None

        mid = tuple(
            (bars[bid].to_numpy()[start:] + bars[ask].to_numpy()[start:]) / 2
            for bid, ask in (
                ("bid_open", "ask_open"), ("bid_high", "ask_high"),
                ("bid_low", "ask_low"), ("bid_close", "ask_close"),
            )
        )
        now = ctx.now.to_datetime64()
        for close_time, *values in zip(times[start:], *mid):
            prices = [Price(float(value), ctx.round_price(value)) for value in values]
            candle = Candle(close_time, *prices)
            self.last_close_time = close_time
            shape = self.advance(candle)
            # [E4] 確認時已消耗形態，僅在該根嘗試發單。
            # [E3] 空倉時才送出掛單。
            if shape is not None and close_time == now and ctx.position is None:
                return self.place_order(shape)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
