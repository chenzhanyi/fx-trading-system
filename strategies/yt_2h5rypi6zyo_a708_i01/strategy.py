"""高週期主擺動位回踩與雙頂雙底。"""
import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import true_range


DEFAULTS = {
    "pullback_bars": 2,
    "atr_period": 14,
    "stop_atr_mult": 1.0,
    "pullback_atr_mult": 1.0,
    "level_merge_atr_mult": 0.3,
}

# [D1] [D2]
STRUCTURE_TIMEFRAMES = {"H1": "H4", "H4": "D1"}
TUNING_TIMEFRAMES = tuple(STRUCTURE_TIMEFRAMES)


@dataclass(frozen=True)
class Price:
    raw: float
    r: float


@dataclass(frozen=True)
class Candle:
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: Price
    high: Price
    low: Price
    close: Price


@dataclass(frozen=True)
class Zone:
    low: Price
    high: Price


@dataclass(frozen=True)
class Swing:
    first_open: np.datetime64
    last_close: np.datetime64
    price: Price
    first_price: Price
    body: Price
    left: Price
    right: Price


def quoted(ctx, value):
    # [D3]
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


def beyond(price, level, side):
    # [D3] side=1 比較高價，side=-1 比較低價。
    return side * price.r > side * level.r


def extreme(earlier, later, side):
    # [D3] 規整後相等時保留先出現的價。
    return later if earlier is None or beyond(later, earlier, side) else earlier


def overlaps(candle, zone):
    # [D3] [D10] [D11]
    return candle.low.r <= zone.high.r and candle.high.r >= zone.low.r


def new_candles(ctx, timeframe, count, last):
    # [D2] [D3] 只計算新增部分；續算 TR 時接上已見的前收盤。
    bars = ctx.bars(timeframe, count)
    closes_at = bars["close_time"].to_numpy(dtype="datetime64[ns]")
    start = 0 if last is None else closes_at.searchsorted(last.close_time, side="right")
    if start == len(closes_at):
        return
    opens_at = bars["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
    mids = [
        (bars[f"bid_{field}"].to_numpy()[start:] + bars[f"ask_{field}"].to_numpy()[start:]) / 2
        for field in ("open", "high", "low", "close")
    ]
    opens, highs, lows, closes = mids
    # [D6] 首根可見 K 線的 high-low 不進入種子。
    if last is None:
        ranges = true_range(highs, lows, closes)
    else:
        ranges = true_range(
            np.concatenate(([last.high.raw], highs)),
            np.concatenate(([last.low.raw], lows)),
            np.concatenate(([last.close.raw], closes)),
        )[1:]
    for opened, closed, open_px, high, low, close, tr in zip(
        opens_at, closes_at[start:], opens, highs, lows, closes, ranges
    ):
        yield Candle(
            opened, closed, quoted(ctx, open_px), quoted(ctx, high),
            quoted(ctx, low), quoted(ctx, close),
        ), float(tr)


class SwingTracker:
    def __init__(self, side):
        self.side = side
        self.first_open = None
        self.last_close = None
        self.first_price = None
        self.price = None
        self.body = None
        self.left = None
        self.latest = None

    def step(self, candle):
        # [D4] 同規整價的連續根成組，換組時用新根確認上一組。
        side = self.side
        price = candle.high if side == 1 else candle.low
        body = extreme(candle.open_px, candle.close, side)
        if self.price is not None and price.r == self.price.r:
            # [D4] 影線端價取組內原價的極值。
            if side * price.raw > side * self.price.raw:
                self.price = price
            self.body = extreme(self.body, body, side)
            self.last_close = candle.close_time
            return None

        swing = None
        if self.left is not None and beyond(self.price, self.left, side) and beyond(self.price, price, side):
            swing = Swing(self.first_open, self.last_close, self.price, self.first_price, self.body, self.left, price)
            self.latest = swing
        self.left = self.price
        self.first_open = candle.open_time
        self.last_close = candle.close_time
        self.first_price = price
        self.price = price
        self.body = body
        return swing


class Series:
    def __init__(self, period):
        self.period = period
        self.last = None
        self.previous = None
        self.atr = None
        self.previous_atr = None
        self.tr_count = 0
        self.tr_sum = 0
        self.highs = SwingTracker(1)
        self.lows = SwingTracker(-1)

    def step(self, ctx, candle, tr):
        # [D2] [D6] Wilder ATR 以第二根起的首批 TR 作簡單平均種子。
        self.previous = self.last
        self.last = candle
        self.previous_atr = self.atr
        if self.previous is not None:
            if self.atr is not None:
                previous = self.atr.raw
                self.atr = quoted(ctx, previous + (tr - previous) / self.period)
            else:
                self.tr_count += 1
                self.tr_sum += tr
                if self.tr_count == self.period:
                    self.atr = quoted(ctx, self.tr_sum / self.period)
        # [D4]
        return self.highs.step(candle), self.lows.step(candle)


class Structure:
    def __init__(self, params):
        self.series = Series(params["atr_period"])
        self.pullback_bars = params["pullback_bars"]
        self.pullback_mult = params["pullback_atr_mult"]
        self.merge_mult = params["level_merge_atr_mult"]
        self.side = 0
        self.consolidation = None
        self.defense = None
        self.leg_extreme = None
        self.push = None
        self.push_atr = None
        self.locked = False
        self.pullback_count = 0
        self.pullback_extreme = None
        self.break_candle = None
        self.break_level = None
        self.zone = None
        self.latest_swing = None
        self.other_swing = None
        self.checks = {}
        self.previous_checks = {}
        self.break_checks = {}

    def merge_inputs(self, ctx, first, second, atr):
        # [D3] 價差與門檻各以原值計算，再分別規整。
        gap = quoted(ctx, abs(first.raw - second.raw))
        limit = quoted(ctx, atr.raw * self.merge_mult)
        return gap, limit

    def begin_leg(self, ctx, candle, level, defense):
        # [D7] [D8] [D9] 新突破根同時開始下一段推進。
        self.defense = defense
        self.push = candle.high if self.side == 1 else candle.low
        self.push_atr = self.series.atr
        self.leg_extreme = self.push
        self.locked = False
        self.pullback_count = 0
        self.pullback_extreme = None
        self.latest_swing = None
        self.other_swing = None

        # [D10] 只在同一段趨勢的相鄰突破位之間合併。
        previous = self.break_level
        atr = self.series.atr
        self.break_candle = candle
        self.break_level = level
        self.zone = Zone(level, level)
        self.break_checks = {"level": level, "previous_level": previous, "atr": atr}
        if previous is not None and atr is not None:
            gap, limit = self.merge_inputs(ctx, previous, level, atr)
            self.break_checks.update(gap=gap, limit=limit)
            if gap.r <= limit.r:
                self.zone = Zone(extreme(previous, level, -1), extreme(previous, level, 1))

    def step_range(self, ctx, candle):
        # [D7] 初次建立盤整後，要等下一根結構收盤才判斷突破。
        if self.consolidation is None:
            high = self.series.highs.latest
            low = self.series.lows.latest
            if high is not None and low is not None:
                self.checks.update(range_high=high.price, range_low=low.price)
                if beyond(high.price, low.price, 1):
                    self.consolidation = Zone(low.price, high.price)
            return False

        zone = self.consolidation
        self.checks.update(range_high=zone.high, range_low=zone.low)
        if beyond(candle.close, zone.high, 1):
            self.side = 1
            self.begin_leg(ctx, candle, zone.high, zone.low)
        elif beyond(candle.close, zone.low, -1):
            self.side = -1
            self.begin_leg(ctx, candle, zone.low, zone.high)
        else:
            return False
        self.consolidation = None
        return True

    def step_trend(self, ctx, candle):
        side = self.side
        advancing, retreating = (candle.high, candle.low) if side == 1 else (candle.low, candle.high)
        self.checks.update(defense=self.defense, leg_extreme=self.leg_extreme)
        # [F2] [D7] 失效根只提供反向邊界，順向極值截止前一根。
        if beyond(candle.close, self.defense, -side):
            self.consolidation = (
                Zone(retreating, self.leg_extreme) if side == 1 else Zone(self.leg_extreme, retreating)
            )
            self.side = 0
            self.zone = None
            self.break_level = None
            self.break_candle = None
            return True

        self.checks.update(push=self.push, pullback=self.pullback_extreme)
        self.leg_extreme = extreme(self.leg_extreme, advancing, side)
        if self.locked:
            # [D5] [D8] 突破根不參與形成新防守位的回撤。
            if beyond(candle.close, self.push, side):
                self.begin_leg(ctx, candle, self.push, self.pullback_extreme)
                return True
            self.pullback_extreme = extreme(self.pullback_extreme, retreating, -side)
            return False

        # [D8] 鎖定前由新推進端清空回撤；其他根累計反向極值。
        if beyond(advancing, self.push, side):
            self.push = advancing
            self.push_atr = self.series.atr
            self.pullback_count = 0
            self.pullback_extreme = None
            return False

        self.pullback_count += 1
        self.pullback_extreme = extreme(self.pullback_extreme, retreating, -side)
        if self.push_atr is None:
            self.push_atr = self.series.atr
        self.checks.update(pullback_bars=self.pullback_count, pullback_bars_min=self.pullback_bars)
        if self.pullback_count >= self.pullback_bars and self.push_atr is not None:
            distance = quoted(ctx, side * (self.push.raw - self.pullback_extreme.raw))
            threshold = quoted(ctx, self.push_atr.raw * self.pullback_mult)
            self.checks.update(pullback_result=self.pullback_extreme, pullback_gap=distance, pullback_limit=threshold)
            self.locked = distance.r > 0 and distance.r >= threshold.r
        return False

    def step(self, ctx, candle, tr):
        high, low = self.series.step(ctx, candle, tr)
        self.previous_checks = self.checks
        self.checks = {}
        changed = self.step_trend(ctx, candle) if self.side else self.step_range(ctx, candle)
        if self.side:
            self.register_swing(high if self.side == 1 else low)
        return changed

    def register_swing(self, swing):
        # [X3] 最新兩個相異規整價足以找到最晚確認且異於基準價的擺位。
        if swing is None or swing.first_open < self.break_candle.open_time:
            return
        latest = self.latest_swing
        if latest is not None and latest.price.r != swing.price.r:
            self.other_swing = latest
        self.latest_swing = swing

    def target(self, ctx):
        # [X1] [X2] [X3] [D3] 比較後保留所選價的原值。
        base = self.push
        latest = self.latest_swing
        alternative = latest
        if latest is not None and latest.price.r == base.r:
            alternative = self.other_swing
        checks = {"target_base": base, "target_latest_swing": latest.price if latest is not None else None}
        if alternative is None or self.series.atr is None:
            return base, checks
        gap, limit = self.merge_inputs(ctx, base, alternative.price, self.series.atr)
        checks.update(target_alternative=alternative.price, target_gap=gap, target_limit=limit)
        if gap.r <= limit.r:
            return extreme(base, alternative.price, -self.side), checks
        return base, checks


class Pattern:
    def __init__(self):
        self.contact = None
        self.first = None
        self.termination = None
        self.neck = None
        self.test = None
        self.extreme = None


def record_values(snapshot, values, prefix="", suffix=""):
    for name, value in values.items():
        key = f"{prefix}{name}{suffix}"
        if isinstance(value, Price):
            snapshot[key] = value.raw
            snapshot[f"{key}_r"] = value.r
        elif value is not None:
            snapshot[key] = value


def record_candle(snapshot, candle, prefix="", suffix=""):
    if candle is not None:
        record_values(snapshot, {
            "open_px": candle.open_px, "high": candle.high, "low": candle.low, "close": candle.close,
        }, prefix, suffix)


def record_series(snapshot, series, prefix=""):
    record_candle(snapshot, series.last, prefix)
    record_candle(snapshot, series.previous, prefix, "_prev")
    record_values(snapshot, {"atr": series.atr, "atr_prev": series.previous_atr}, prefix)


def record_swing(snapshot, swing, prefix):
    record_values(snapshot, {
        "price": swing.price, "body": swing.body, "left": swing.left, "right": swing.right,
    }, prefix)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            fixed = DEFAULTS[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != fixed:
                raise ValueError(f"{name} 固定為 {fixed}")
        self.trade = Series(DEFAULTS["atr_period"])
        self.structure = Structure(DEFAULTS)
        self.stop_mult = DEFAULTS["stop_atr_mult"]
        self.pattern = Pattern()

    def on_bar(self, ctx):
        # [D1] [D2] 先處理結構收盤，才判定同時收盤的交易根。
        if ctx.symbol != "EURUSD" or ctx.timeframe not in STRUCTURE_TIMEFRAMES:
            return None
        structure = self.structure
        count = self.trade.period + 1
        structure_tf = STRUCTURE_TIMEFRAMES[ctx.timeframe]
        for candle, tr in new_candles(ctx, structure_tf, count, structure.series.last):
            if structure.step(ctx, candle, tr):
                self.pattern = Pattern()  # [D11]

        now = ctx.now.to_datetime64()
        for candle, tr in new_candles(ctx, ctx.timeframe, count, self.trade.last):
            high, low = self.trade.step(ctx, candle, tr)
            if candle.close_time == now:
                return self.step_pattern(ctx, candle, high, low)
        return None

    def mark_contact(self, candle):
        # [D10] [D11] 當根組尚未確認，首擺從後續確認開始找。
        structure = self.structure
        if candle.open_time >= structure.break_candle.close_time and overlaps(candle, structure.zone):
            self.pattern.contact = candle

    def step_pattern(self, ctx, candle, high, low):
        structure = self.structure
        side = structure.side
        if not side:  # [F1] [F2]
            return None
        pattern = self.pattern

        if pattern.contact is None:
            self.mark_contact(candle)
            return None

        first, neck = (low, high) if side == 1 else (high, low)
        if pattern.first is None:
            # [D11] [E1] [E2] 選接觸根起的首個合格同側局部擺位。
            boundary = structure.zone.high if side == 1 else structure.zone.low
            if first is None or first.first_open < pattern.contact.open_time or beyond(first.price, boundary, side):
                return None
            pattern.first = first
            pattern.termination = Zone(first.price, first.body) if side == 1 else Zone(first.body, first.price)
            pattern.extreme = first.first_price

        # [F3] [D11] 首擺確認根起先檢查失效；失效根可以重新接觸。
        if beyond(candle.close, pattern.first.price, -side):
            self.pattern = Pattern()
            self.mark_contact(candle)
            return None

        # [D11] 保留首擺首根起的形態極值，含當根。
        counter_px = candle.low if side == 1 else candle.high
        previous_extreme = pattern.extreme
        pattern.extreme = extreme(previous_extreme, counter_px, -side)
        if pattern.neck is None:
            boundary = pattern.termination.high if side == 1 else pattern.termination.low
            # [D4] [D11] 兩擺位的組按時間先後且不重疊。
            if neck is None or pattern.first.last_close > neck.first_open or not beyond(neck.price, boundary, side):
                return None
            pattern.neck = neck
        if pattern.test is None:
            # [D11] [E1] [E2] F3 已先排除收盤突破終止區的根。
            if overlaps(candle, pattern.termination):
                pattern.test = candle
            return None

        # [E3] 首根同向線用掉該形態的開倉機會。
        if candle.close_time <= pattern.test.close_time or not beyond(candle.close, candle.open_px, side):
            return None
        self.pattern = Pattern()
        return self.entry(ctx, pattern, previous_extreme)

    def entry(self, ctx, pattern, previous_extreme):
        # [F4] [S3] [X4] 空倉才送初始價，持倉由引擎按初始止損止盈出場。
        if ctx.position is not None or self.trade.atr is None:
            return None
        structure = self.structure
        side = structure.side
        target, target_checks = structure.target(ctx)
        # [S1] [S2]
        distance = self.trade.atr.raw * self.stop_mult
        stop = pattern.extreme.raw - side * distance
        if not math.isfinite(stop) or not math.isfinite(target.raw):  # [F4]
            return None

        snapshot = {"atr_seed": "sma_of_true_ranges_starting_at_second_visible_bar"}
        record_series(snapshot, self.trade)
        record_series(snapshot, structure.series, "structure_")
        record_values(snapshot, structure.checks, "structure_check_")
        record_values(snapshot, structure.previous_checks, "structure_check_", "_prev")
        record_values(snapshot, structure.break_checks, "break_")
        record_values(snapshot, target_checks)
        record_candle(snapshot, pattern.contact, "contact_")
        record_candle(snapshot, pattern.test, "test_")
        record_candle(snapshot, structure.break_candle, "break_candle_")
        record_swing(snapshot, pattern.first, "first_swing_")
        record_swing(snapshot, pattern.neck, "neck_")
        record_values(snapshot, {
            "retest_low": structure.zone.low, "retest_high": structure.zone.high,
            "termination_low": pattern.termination.low, "termination_high": pattern.termination.high,
            "shape_extreme": pattern.extreme, "shape_extreme_prev": previous_extreme, "defense": structure.defense,
            "stop_distance": quoted(ctx, distance), "stop": quoted(ctx, stop), "target": target,
        })
        # [E3] [P1]
        return Open("long" if side == 1 else "short", stop=stop, target=target.raw,
                    indicators=snapshot, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
