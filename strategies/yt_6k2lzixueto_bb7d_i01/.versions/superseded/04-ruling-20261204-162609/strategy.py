"""ICT Unicorn 破壞塊與 FVG 重疊策略。"""

from dataclasses import dataclass

from fx.backtest.strategy import Context, PlaceOrder


DEFAULTS = {
    "pivot_side": 2,
    "stop_buffer": 0.1,
    "reward_risk": 2,
    "size_factor": 1,
}

POINT_SIZE = float("0.0001")  # [S2] 規則單指定的 EURUSD 點值。
SETUP_PIVOTS = 2 + 1  # [D5] A、B、C。
FVG_BARS = 2 + 1  # [D6] 當前根與其前兩根。


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    close_time: object
    open_px: Price
    high: Price
    low: Price
    close: Price


@dataclass(frozen=True)
class DirectionHistory:
    bar: Bar
    last_bullish: Bar | None
    last_bearish: Bar | None


@dataclass(frozen=True)
class Pivot:
    is_high: bool
    price: Price
    center: DirectionHistory
    confirmed_at: object
    neighbors: tuple[Bar, ...]


@dataclass(frozen=True)
class Breakout:
    direction: str
    pivots: tuple[Pivot, ...]
    block: Bar
    bar: Bar
    previous: Bar
    level_rounded: float


@dataclass(frozen=True)
class FvgMatch:
    breakout: Breakout
    first: Bar
    lower: Price
    upper: Price


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")

        self.pivot_side = DEFAULTS["pivot_side"]
        self.lookback = self.pivot_side * 2 + 1
        self.stop_buffer_price = DEFAULTS["stop_buffer"] * POINT_SIZE
        self.reward_risk = DEFAULTS["reward_risk"]
        self.size_factor = DEFAULTS["size_factor"]
        self.last_close_time = None  # [D1]
        self.recent_bars = []  # [D1]
        self.last_bullish = None  # [D5]
        self.last_bearish = None  # [D5]
        self.pivots = []  # [D2]
        self.broke_current_setup = False  # [D5]
        self.pending_breakout = None  # [D5]

    def on_bar(self, ctx: Context) -> PlaceOrder | None:
        # [D1] 首次重放可見窗口，後續只納入新收盤的 H1。
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("H1", self.lookback)
        close_times = bars["close_time"].to_numpy()
        start = 0
        if self.last_close_time is not None:
            start = close_times.searchsorted(self.last_close_time, side="right")
        if start == len(close_times):
            return None

        mid = [
            (bars[bid].to_numpy()[start:] + bars[ask].to_numpy()[start:]) / 2
            for bid, ask in (
                ("bid_open", "ask_open"),
                ("bid_high", "ask_high"),
                ("bid_low", "ask_low"),
                ("bid_close", "ask_close"),
            )
        ]
        match = None
        for index, close_time in enumerate(close_times[start:]):
            prices = [float(column[index]) for column in mid]
            mid_prices = [Price(price, ctx.round_price(price)) for price in prices]
            match = self.advance(Bar(close_time, *mid_prices))

        # [E3] [E4] 只在合格缺口的確認根收盤且空倉時發單。
        if match is None or self.last_close_time != ctx.now or ctx.position is not None:
            return None
        return self.place_order(match)

    def advance(self, bar: Bar) -> FvgMatch | None:
        self.last_close_time = bar.close_time  # [D1]

        # [D5] 保存截至每根收盤的最後一根陽線、陰線，供 B 回查。
        if bar.close.rounded > bar.open_px.rounded:
            self.last_bullish = bar
        elif bar.close.rounded < bar.open_px.rounded:
            self.last_bearish = bar
        self.recent_bars.append(DirectionHistory(bar, self.last_bullish, self.last_bearish))
        if len(self.recent_bars) > self.lookback:
            self.recent_bars.pop(0)

        self.confirm_pivot()  # [D2] 當前收盤新確認的擺點可用於這次突破。
        previous_breakout = self.pending_breakout
        self.pending_breakout = self.detect_breakout()  # [D5]

        # [D6] [E4] 先檢查當前突破，再檢查上一根突破。上一根的機會到此為止。
        match = self.match_fvg(self.pending_breakout)
        if match is not None:
            self.pending_breakout = None
            return match
        return self.match_fvg(previous_breakout)

    def confirm_pivot(self) -> None:
        # [D2] 右側最後一根收盤才能確認中心，兩側比較都排除中心根。
        if len(self.recent_bars) < self.lookback:
            return
        side = self.pivot_side
        center = self.recent_bars[side]
        neighbors = tuple(item.bar for item in self.recent_bars[:side] + self.recent_bars[side + 1:])
        is_high = all(center.bar.high.rounded > neighbor.high.rounded for neighbor in neighbors)
        is_low = all(center.bar.low.rounded < neighbor.low.rounded for neighbor in neighbors)
        if is_high == is_low:
            return

        price = center.bar.high if is_high else center.bar.low
        pivot = Pivot(is_high, price, center, self.last_close_time, neighbors)
        if self.pivots and self.pivots[-1].is_high == is_high:
            last_price = self.pivots[-1].price.rounded
            if is_high and price.rounded < last_price:
                return
            if is_low and price.rounded > last_price:
                return
            self.pivots[-1] = pivot  # [D2] 同類保留極值，同價取後確認者。
        else:
            self.pivots.append(pivot)
            if len(self.pivots) > SETUP_PIVOTS:
                self.pivots.pop(0)
        self.broke_current_setup = False  # [D5] 序列末端已換為新組合。

    def detect_breakout(self) -> Breakout | None:
        # [D5] 只使用交替序列末端三點，同一組合只記第一次穿越。
        if self.broke_current_setup or len(self.pivots) < SETUP_PIVOTS:
            return None
        a, b, c = self.pivots
        bar = self.recent_bars[-1].bar
        previous = self.recent_bars[-2].bar

        if c.is_high:
            # [D4] [D5] 高、低、高向下突破多頭訂單塊。
            if c.price.rounded <= a.price.rounded:
                return None
            direction = "short"
            block = b.center.last_bearish
        else:
            # [D3] [D5] 低、高、低向上突破空頭訂單塊。
            if c.price.rounded >= a.price.rounded:
                return None
            direction = "long"
            block = b.center.last_bullish

        # [D5] 訂單塊須來自 A 至 B（含首尾），且區間有正寬度。
        if block is None or not a.center.bar.close_time <= block.close_time <= b.center.bar.close_time:
            return None
        if not (block.high.rounded > block.low.rounded):
            return None

        if direction == "long":
            level = max(b.price.rounded, block.high.rounded)  # [D3] [D5]
            crossed = previous.close.rounded <= level < bar.close.rounded
        else:
            level = min(b.price.rounded, block.low.rounded)  # [D4] [D5]
            crossed = previous.close.rounded >= level > bar.close.rounded
        if not crossed:
            return None

        self.broke_current_setup = True  # [D5] 鎖定突破根及區塊原始端點。
        return Breakout(direction, (a, b, c), block, bar, previous, level)

    def match_fvg(self, breakout: Breakout | None) -> FvgMatch | None:
        # [D6] 突破根須在這次 FVG 窗口的中間或末端。
        if breakout is None or len(self.recent_bars) < FVG_BARS:
            return None
        first, middle, last = (item.bar for item in self.recent_bars[-FVG_BARS:])
        if breakout.bar.close_time not in (middle.close_time, last.close_time):
            return None
        if breakout.direction == "long":
            lower, upper = first.high, last.low  # [D6]
        else:
            lower, upper = last.high, first.low  # [D6]
        if not (upper.rounded > lower.rounded):
            return None

        # [F1] [F2] 同方向 FVG 全部落在同一區塊，取整後的等端點通過。
        if not (lower.rounded >= breakout.block.low.rounded and upper.rounded <= breakout.block.high.rounded):
            return None
        return FvgMatch(breakout, first, lower, upper)

    def place_order(self, match: FvgMatch) -> PlaceOrder:
        direction = match.breakout.direction
        if direction == "long":
            entry = match.upper.raw  # [E1] [E3] 自上方回踩 FVG 上沿。
            stop = match.lower.raw - self.stop_buffer_price  # [S1] [S2]
            risk = abs(entry - stop)  # [X2]
            target = entry + self.reward_risk * risk  # [X1] [X2]
        else:
            entry = match.lower.raw  # [E2] [E3] 自下方回踩 FVG 下沿。
            stop = match.upper.raw + self.stop_buffer_price  # [S2]
            risk = abs(entry - stop)  # [X2]
            target = entry - self.reward_risk * risk  # [X1] [X2]

        snapshot = self.snapshot(match)
        snapshot.update(entry_price=entry, stop=stop, target=target, initial_risk=risk)

        # [E3] 平台將 trade_through_pips 設為零，按 M1 可成交側報價觸價撮合。
        # [E4] 無有效期，新掛單由引擎替換舊單，形態只在確認根發送。
        # [S2] [X2] 止損與止盈保留原價，由引擎執行出場。
        return PlaceOrder(
            kind="limit",
            direction=direction,
            price=entry,
            stop=stop,
            target=target,
            size_factor=self.size_factor,  # [P1]
            indicators=snapshot,
        )

    def snapshot(self, match: FvgMatch) -> dict:
        breakout = match.breakout
        block = breakout.block
        signal = self.recent_bars[-1].bar
        previous = self.recent_bars[-2].bar
        snap = {
            "breakout_close_time": str(breakout.bar.close_time),
            "block_close_time": str(block.close_time),
            "fvg_first_close_time": str(match.first.close_time),
            "signal_close_time": str(signal.close_time),
        }
        prices = {
            "breakout_close": breakout.bar.close,
            "breakout_close_prev": breakout.previous.close,
            "block_open": block.open_px,
            "block_close": block.close,
            "block_high": block.high,
            "block_low": block.low,
            "fvg_lower": match.lower,
            "fvg_upper": match.upper,
            "signal_open": signal.open_px,
            "signal_high": signal.high,
            "signal_low": signal.low,
            "signal_close": signal.close,
            "signal_open_prev": previous.open_px,
            "signal_high_prev": previous.high,
            "signal_low_prev": previous.low,
            "signal_close_prev": previous.close,
        }

        b_price = breakout.pivots[1].price.raw
        if breakout.direction == "long":
            level_raw = max(b_price, block.high.raw)
        else:
            level_raw = min(b_price, block.low.raw)
        prices["breakout_level"] = Price(level_raw, breakout.level_rounded)

        for label, pivot in zip(("a", "b", "c"), breakout.pivots):
            center = pivot.center.bar
            snap[f"pivot_{label}_close_time"] = str(center.close_time)
            snap[f"pivot_{label}_confirmed_at"] = str(pivot.confirmed_at)
            prices[f"pivot_{label}"] = pivot.price
            prices[f"pivot_{label}_high"] = center.high
            prices[f"pivot_{label}_low"] = center.low
            for index, neighbor in enumerate(pivot.neighbors, start=1):
                prices[f"pivot_{label}_neighbor_{index}_high"] = neighbor.high
                prices[f"pivot_{label}_neighbor_{index}_low"] = neighbor.low

        for name, price in prices.items():
            snap[name] = price.raw
            snap[f"{name}_r"] = price.rounded
        return snap
