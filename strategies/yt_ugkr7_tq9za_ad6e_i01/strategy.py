"""XAUUSD 多週期流動性清掃與失衡回補。"""

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from fx.backtest.strategy import Close, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "h4_lookback": 60,
    "d1_lookback": 20,
    "partial_m1_bars": 1500,
    "spread_buffer": 3,
    "session_open_minute": 1080,
    "entry_cutoff_minute": 1017,
    "flat_minute": 1019,
}

POINT_VALUE = float("0.01")  # 基本信息所定的 XAUUSD 點值
NEW_YORK = "America/New_York"
MINUTES_PER_HOUR = int("60")
FRIDAY = int("4")
SUNDAY = int("6")
MINUTE = np.timedelta64(1, "m")
DAY = np.timedelta64(1, "D")


@dataclass(frozen=True, slots=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True, slots=True)
class Bar:
    closed_at: np.datetime64
    high: Price
    low: Price
    close: Price | None = None


@dataclass(frozen=True, slots=True)
class Swing:
    value: Price
    neighbor: Price
    center_at: np.datetime64
    confirmed_at: np.datetime64


@dataclass(frozen=True, slots=True)
class Gap:
    lower: Price
    upper: Price
    formed_at: np.datetime64


@dataclass(frozen=True, slots=True)
class Target:
    timeframe: str
    gap: Gap
    boundary: Price


@dataclass(frozen=True, slots=True)
class Session:
    start: Any
    cutoff: Any
    flat: Any


@dataclass(slots=True)
class Candidate:
    direction: str
    sweep: Bar
    sweep_opened_at: np.datetime64
    sweep_prev: Bar | None
    m5_high_at_sweep: Swing | None
    m5_low_at_sweep: Swing | None
    structure_high: Swing
    structure_low: Swing
    target_at_sweep: Target
    targets_checked_at_sweep: list[Target]
    session: Session
    extreme: float
    gaps: list[Gap] = field(default_factory=list)


def price(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


def mid(frame, column, start=0):
    # [D1] 買賣報價先取原精度的中間價。
    bid = frame[f"bid_{column}"].to_numpy()[start:]
    ask = frame[f"ask_{column}"].to_numpy()[start:]
    return (bid + ask) * 0.5


def times(frame, column):
    return frame[column].to_numpy(dtype="datetime64[ns]")


def rounded(value):
    return value.rounded


def confirmed_swings(window, span):
    # [D2] 比較中心根和兩側的極值，取整相等時不確認。
    center = window[span]
    neighbors = window[:span] + window[span + 1:]
    high = max((bar.high for bar in neighbors), key=rounded)
    low = min((bar.low for bar in neighbors), key=rounded)
    when = window[-1].closed_at
    swing_high = Swing(center.high, high, center.closed_at, when) if center.high.rounded > high.rounded else None
    swing_low = Swing(center.low, low, center.closed_at, when) if center.low.rounded < low.rounded else None
    return swing_high, swing_low


def save_price(snapshot, label, value):
    snapshot[label] = value.raw
    snapshot[f"{label}_r"] = value.rounded


def save_bar(snapshot, bar, prefix="", suffix=""):
    if bar is not None:
        save_price(snapshot, f"{prefix}high{suffix}", bar.high)
        save_price(snapshot, f"{prefix}low{suffix}", bar.low)
        save_price(snapshot, f"{prefix}close{suffix}", bar.close)
        snapshot[f"{prefix}close_time{suffix}"] = str(bar.closed_at)


def save_swing(snapshot, label, swing):
    if swing is not None:
        save_price(snapshot, label, swing.value)
        save_price(snapshot, f"{label}_neighbor", swing.neighbor)
        snapshot[f"{label}_center_at"] = str(swing.center_at)
        snapshot[f"{label}_confirmed_at"] = str(swing.confirmed_at)


def save_gap(snapshot, label, gap):
    save_price(snapshot, f"{label}_lower", gap.lower)
    save_price(snapshot, f"{label}_upper", gap.upper)
    snapshot[f"{label}_formed_at"] = str(gap.formed_at)


def save_target(snapshot, label, target):
    save_gap(snapshot, f"{label}_gap", target.gap)
    save_price(snapshot, label, target.boundary)
    snapshot[f"{label}_timeframe"] = target.timeframe


def save_other_targets(snapshot, label, selected, checked):
    for index, target in enumerate(checked):
        if target is not selected:
            save_target(snapshot, f"{label}_checked_{index}", target)


class HigherGaps:
    def __init__(self, timeframe, lookback):
        self.timeframe = timeframe
        self.lookback = lookback
        self.latest_close = None
        self.zones = {"short": [], "long": []}
        self.tail_until = None
        self.tail_first = None
        self.tail_count = 0
        self.tail_low = None
        self.tail_high = None
        self.tail_over_limit = False

    def refresh(self, ctx):
        # [D4] 只在該高週期收盤窗口變動時重建。後綴極值一次計入各缺口形成後的 K 線。
        frame = ctx.bars(self.timeframe, self.lookback)
        if len(frame) <= 2:
            return
        closed = times(frame, "close_time")
        if closed[-1] == self.latest_close:
            return

        highs = mid(frame, "high")
        lows = mid(frame, "low")
        high_prices = [price(ctx, value) for value in highs]
        low_prices = [price(ctx, value) for value in lows]
        highs_r = np.array([value.rounded for value in high_prices])
        lows_r = np.array([value.rounded for value in low_prices])
        lows_after = np.minimum.accumulate(lows[::-1])[::-1]
        highs_after = np.maximum.accumulate(highs[::-1])[::-1]

        # [D3] 第三根與第一根的影線界定缺口，後綴含第三根以保留原變動邊界。
        upward = []
        for third in np.flatnonzero(lows_r[2:] > highs_r[:-2]) + 2:
            gap = Gap(high_prices[third - 2], low_prices[third], closed[third])
            upper = price(ctx, lows_after[third])
            if upper.rounded > gap.lower.rounded:
                upward.append((gap, upper))
        downward = []
        for third in np.flatnonzero(highs_r[2:] < lows_r[:-2]) + 2:
            gap = Gap(high_prices[third], low_prices[third - 2], closed[third])
            lower = price(ctx, highs_after[third])
            if lower.rounded < gap.upper.rounded:
                downward.append((gap, lower))

        self.zones = {"short": upward, "long": downward}
        self.latest_close = closed[-1]
        self.tail_until = self.latest_close
        self.tail_first = None
        self.tail_count = 0
        self.tail_low = None
        self.tail_high = None
        self.tail_over_limit = False

    def extend_tail(self, ctx, now, limit):
        # [D4] 上次核對之後新收盤的 M1 才能更新尾段極值。
        if self.tail_over_limit:
            return
        elapsed_bars = int(np.ceil((now - self.tail_until) / MINUTE))
        if elapsed_bars <= 0:
            return
        frame = ctx.bars("M1", min(elapsed_bars, limit))
        opened = times(frame, "open_time")
        start = int(opened.searchsorted(self.tail_until))
        self.tail_until = now
        if start == len(frame):
            return
        if self.tail_first is None:
            self.tail_first = opened[start]
        self.tail_count += len(frame) - start
        self.tail_over_limit = self.tail_count > limit or (
            self.tail_count == limit and self.tail_first > self.latest_close
        )
        if self.tail_over_limit:
            return
        low = float(mid(frame, "low", start).min())
        high = float(mid(frame, "high", start).max())
        self.tail_low = low if self.tail_low is None else min(low, self.tail_low)
        self.tail_high = high if self.tail_high is None else max(high, self.tail_high)

    def nearest(self, ctx, direction, close, now, limit):
        self.refresh(ctx)
        zones = self.zones[direction]
        if not zones:
            return None, []
        self.extend_tail(ctx, now, limit)
        if self.tail_over_limit:
            return None, []

        # [D4] 剩餘區間用原精度計算，按取整後的兩端判定是否已回補。
        # [X1] 以該方向未回補缺口的邊界為目標。
        # [X2] 同側邊界以取整後價位排序即可比較距離。
        # 同週期從最新開始，嚴格改善時才替換已選邊界。
        best = None
        checked = []
        if direction == "short":
            tail = price(ctx, self.tail_low) if self.tail_low is not None else None
            for gap, remaining in reversed(zones):
                upper = tail if tail is not None and tail.raw < remaining.raw else remaining
                candidate = Target(self.timeframe, gap, upper)
                checked.append(candidate)
                if gap.lower.rounded < upper.rounded < close.rounded:
                    if best is None or upper.rounded > best.boundary.rounded:
                        best = candidate
        else:
            tail = price(ctx, self.tail_high) if self.tail_high is not None else None
            for gap, remaining in reversed(zones):
                lower = tail if tail is not None and tail.raw > remaining.raw else remaining
                candidate = Target(self.timeframe, gap, lower)
                checked.append(candidate)
                if close.rounded < lower.rounded < gap.upper.rounded:
                    if best is None or lower.rounded < best.boundary.rounded:
                        best = candidate
        return best, checked


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for key, value in values.items():
            numeric = isinstance(value, (int, float, np.integer, np.floating))
            if not numeric or isinstance(value, (bool, np.timedelta64)) or value != DEFAULTS[key]:
                raise ValueError(f"{key} 固定為整數 {DEFAULTS[key]}")

        self.span = int(values["swing_span"])
        self.swing_window = self.span * 2 + 1
        self.tail_limit = int(values["partial_m1_bars"])
        self.buffer = int(values["spread_buffer"]) * POINT_VALUE
        self.session_open_minute = int(values["session_open_minute"])
        self.entry_cutoff_minute = int(values["entry_cutoff_minute"])
        self.flat_minute = int(values["flat_minute"])
        self.h4 = HigherGaps("H4", int(values["h4_lookback"]))
        self.d1 = HigherGaps("D1", int(values["d1_lookback"]))
        self.m1_window = []
        self.m5_window = []
        self.m1_high = None
        self.m1_low = None
        self.m5_high = None
        self.m5_low = None
        self.m5_high_swept = False
        self.m5_low_swept = False
        self.candidate = None
        self.order_session = None

    def publish_m5(self, swing_high, swing_low):
        # [D2] [E3] 每個新確認的擺點各有一次首次越界機會。
        if swing_high is not None:
            self.m5_high = swing_high
            self.m5_high_swept = False
        if swing_low is not None:
            self.m5_low = swing_low
            self.m5_low_swept = False

    def advance_m5(self, ctx, now, first_decision):
        frame = ctx.bars("M5", self.swing_window)
        if len(frame) == 0:
            return None
        closed = times(frame, "close_time")
        start = 0
        if self.m5_window:
            last = self.m5_window[-1].closed_at
            if closed[-1] <= last:
                return None
            start = int(closed.searchsorted(last, side="right"))

        highs = mid(frame, "high", start)
        lows = mid(frame, "low", start)
        at_now = None
        for stamp, high, low in zip(closed[start:], highs, lows):
            window = self.m5_window
            window.append(Bar(stamp, price(ctx, high), price(ctx, low)))
            if len(window) > self.swing_window:
                del window[0]
            # [E3] 首次判定前的 K 線可構成窗口，確認時刻須在本次運行內。
            if len(window) < self.swing_window or (first_decision and stamp < now):
                continue
            swings = confirmed_swings(window, self.span)
            if stamp < now:
                self.publish_m5(*swings)
            else:
                at_now = swings
        return at_now

    def entry_session(self, now):
        # [D5] [F3] 歸屬日按紐約曆日計算，各鐘點分別換回實際時刻。
        local = now.tz_convert(NEW_YORK)
        minute = local.hour * MINUTES_PER_HOUR + local.minute
        weekday = local.weekday()
        day = local.tz_localize(None).normalize()
        if minute >= self.session_open_minute and (weekday < FRIDAY or weekday == SUNDAY):
            first_day, trading_day = day, day + DAY
        elif minute < self.entry_cutoff_minute and weekday <= FRIDAY:
            first_day, trading_day = day - DAY, day
        else:
            return None
        return Session(
            (first_day + self.session_open_minute * MINUTE).tz_localize(NEW_YORK),
            (trading_day + self.entry_cutoff_minute * MINUTE).tz_localize(NEW_YORK),
            (trading_day + self.flat_minute * MINUTE).tz_localize(NEW_YORK),
        )

    def nearest_target(self, ctx, direction, bar):
        # [F1] [X2] H4 先取，同距離時保留 H4。
        h4, h4_checked = self.h4.nearest(ctx, direction, bar.close, bar.closed_at, self.tail_limit)
        d1, d1_checked = self.d1.nearest(ctx, direction, bar.close, bar.closed_at, self.tail_limit)
        checked = h4_checked + d1_checked
        if h4 is None:
            return d1, checked
        if d1 is not None:
            if direction == "long" and d1.boundary.rounded < h4.boundary.rounded:
                return d1, checked
            if direction == "short" and d1.boundary.rounded > h4.boundary.rounded:
                return d1, checked
        return h4, checked

    def update_candidate(self, candidate, bar):
        # [S3] 保留掃到破位的原精度波段極值。
        # [D3] [E9] 先測試既有缺口，再加入本根形成的缺口。
        # 同向仍有效的缺口按變動邊界排列，觸及時從最新缺口退棧。
        first = self.m1_window[-2]
        gaps = candidate.gaps
        if candidate.direction == "short":
            candidate.extreme = max(candidate.extreme, bar.high.raw)
            while gaps and bar.high.rounded >= gaps[-1].lower.rounded:
                gaps.pop()
            if first.closed_at >= candidate.sweep.closed_at and bar.high.rounded < first.low.rounded:
                gaps.append(Gap(bar.high, first.low, bar.closed_at))
        else:
            candidate.extreme = min(candidate.extreme, bar.low.raw)
            while gaps and bar.low.rounded <= gaps[-1].upper.rounded:
                gaps.pop()
            if first.closed_at >= candidate.sweep.closed_at and bar.low.rounded > first.high.rounded:
                gaps.append(Gap(first.high, bar.low, bar.closed_at))

    def order_for(self, ctx, candidate, bar, previous, frame, m5_high, m5_low):
        direction = candidate.direction
        target, checked = self.nearest_target(ctx, direction, bar)  # [F1] [X1] [X2]
        if target is None or not candidate.gaps:  # [E9]
            return None

        gap = candidate.gaps[-1]
        extreme = price(ctx, candidate.extreme)
        if direction == "short":
            # [E7] [E9] 空單限價與當根 bid 比較。
            # [S1] [S3] 初始止損嚴格高於波段最高價。
            limit = price(ctx, gap.upper.raw - self.buffer)
            quote = price(ctx, frame["bid_close"].to_numpy()[-1])
            stop = price(ctx, extreme.raw + self.buffer)
            if not (stop.rounded > extreme.rounded and limit.rounded > quote.rounded
                    and stop.rounded > limit.rounded > target.boundary.rounded):
                return None
        else:
            # [E8] [E9] 多單限價與當根 ask 比較。
            # [S2] [S3] 初始止損嚴格低於波段最低價。
            limit = price(ctx, gap.lower.raw + self.buffer)
            quote = price(ctx, frame["ask_close"].to_numpy()[-1])
            stop = price(ctx, extreme.raw - self.buffer)
            if not (stop.rounded < extreme.rounded and limit.rounded < quote.rounded
                    and target.boundary.rounded > limit.rounded > stop.rounded):
                return None

        snap = {"sweep_open_time": str(candidate.sweep_opened_at),
                "session_start": candidate.session.start.isoformat(),
                "entry_cutoff": candidate.session.cutoff.isoformat(),
                "flat_at": candidate.session.flat.isoformat()}
        save_bar(snap, bar)
        save_bar(snap, previous, suffix="_prev")
        save_bar(snap, candidate.sweep, prefix="sweep_")
        save_bar(snap, candidate.sweep_prev, prefix="sweep_", suffix="_prev")
        save_swing(snap, "sweep_m5_high", candidate.m5_high_at_sweep)
        save_swing(snap, "sweep_m5_low", candidate.m5_low_at_sweep)
        save_swing(snap, "m5_high", m5_high)
        save_swing(snap, "m5_low", m5_low)
        save_swing(snap, "structure_high", candidate.structure_high)
        save_swing(snap, "structure_low", candidate.structure_low)
        save_gap(snap, "m1_gap", gap)
        save_target(snap, "sweep_target", candidate.target_at_sweep)
        save_other_targets(snap, "sweep_target", candidate.target_at_sweep, candidate.targets_checked_at_sweep)
        save_target(snap, "target", target)
        save_other_targets(snap, "target", target, checked)
        save_price(snap, "quote", quote)
        save_price(snap, "limit", limit)
        save_price(snap, "sweep_leg_extreme", extreme)
        save_price(snap, "stop", stop)

        # [D1] [E9] 提交公式原價，並讓引擎按原價管理掛單及止損止盈。
        # [X4] 到期時刻交由引擎按 M1 收盤界線執行。
        # [P1] 完整使用平台基礎倉位。
        instruction = PlaceOrder(
            kind="limit", direction=direction, price=limit.raw, stop=stop.raw,
            target=target.boundary.raw, size_factor=1, expire_at=candidate.session.cutoff,
            indicators=snap,
        )
        self.order_session = candidate.session
        return instruction

    def decide(self, ctx, bar, previous, frame):
        # [E3] 無論當下能否入場，都消耗各側第一次清掃。
        m5_high = self.m5_high if not self.m5_high_swept else None
        m5_low = self.m5_low if not self.m5_low_swept else None
        # [E1] 做空先嚴格刺破已確認的前高。
        up = m5_high is not None and bar.high.rounded > m5_high.value.rounded
        # [E2] 做多先嚴格刺破已確認的前低。
        down = m5_low is not None and bar.low.rounded < m5_low.value.rounded
        self.m5_high_swept = self.m5_high_swept or up
        self.m5_low_swept = self.m5_low_swept or down

        # [F3] [E9] 有倉單時停建候選。
        # [X3] [X4] 已到原交易時段的清倉時刻，持倉優先全平。
        position = ctx.position
        if position is not None or ctx.order is not None:
            self.candidate = None
            session = self.order_session
            if position is not None and session is not None and ctx.now >= session.flat:
                snap = {"decision_time": ctx.now.isoformat(), "flat_at": session.flat.isoformat()}
                save_bar(snap, bar)
                save_bar(snap, previous, suffix="_prev")
                save_swing(snap, "m5_high", m5_high)
                save_swing(snap, "m5_low", m5_low)
                return Close("時段清倉", indicators=snap, fraction=1)
            return None
        self.order_session = None

        if up or down:
            # [E3] [E6] 先清除舊候選。同根雙掃只更新已掃狀態。
            self.candidate = None
            if up and down:
                return None
            high, low = self.m1_high, self.m1_low
            if high is None or low is None or low.value.rounded >= high.value.rounded:  # [D2]
                return None
            session = self.entry_session(ctx.now)  # [D5] [F3]
            if session is None:
                return None
            opened_at = times(frame, "open_time")[-1]
            if opened_at < session.start.to_datetime64():
                return None
            direction = "short" if up else "long"
            target, checked = self.nearest_target(ctx, direction, bar)  # [F1]
            if target is not None:
                extreme = bar.high.raw if up else bar.low.raw
                self.candidate = Candidate(direction, bar, opened_at, previous, m5_high, m5_low,
                                           high, low, target, checked, session, extreme)
            return None

        candidate = self.candidate
        if candidate is None:
            return None
        if ctx.now >= candidate.session.cutoff:  # [E6] [F3]
            self.candidate = None
            return None

        self.update_candidate(candidate, bar)
        # [E6] 前收盤須在破位端的內側或等於端點。
        # [F2] 當前收盤須嚴格在區間外側。
        if candidate.direction == "short":
            # [E4] 空方收盤跌破原區間下端。
            level = candidate.structure_low.value.rounded
            crossed = previous.close.rounded >= level > bar.close.rounded
        else:
            # [E5] 多方收盤突破原區間上端。
            level = candidate.structure_high.value.rounded
            crossed = previous.close.rounded <= level < bar.close.rounded
        if crossed:
            self.candidate = None  # [E6] 第一次破位只判定一次掛單。
            return self.order_for(ctx, candidate, bar, previous, frame, m5_high, m5_low)
        return None

    def on_bar(self, ctx):
        window = self.m1_window
        first_decision = not window
        frame = ctx.bars("M1", self.swing_window if first_decision else 1)
        if len(frame) == 0:
            return None
        closed = times(frame, "close_time")
        if not first_decision and closed[-1] <= window[-1].closed_at:
            return None

        highs = mid(frame, "high")
        lows = mid(frame, "low")
        closes = mid(frame, "close")
        # [D2] 以先前已收盤的 K 線暖備窗口，只從首個判定時點開始確認。
        if first_decision:
            for stamp, high, low, close in zip(closed[:-1], highs[:-1], lows[:-1], closes[:-1]):
                window.append(Bar(stamp, price(ctx, high), price(ctx, low), price(ctx, close)))
        bar = Bar(closed[-1], price(ctx, highs[-1]), price(ctx, lows[-1]), price(ctx, closes[-1]))
        previous = window[-1] if window else None
        m5_at_now = self.advance_m5(ctx, bar.closed_at, first_decision)
        instruction = self.decide(ctx, bar, previous, frame)

        # [D2] [E3] 與本根同時確認的 M1、M5 擺點必須等到之後的判定才可引用。
        window.append(bar)
        if len(window) > self.swing_window:
            del window[0]
        if len(window) == self.swing_window:
            high, low = confirmed_swings(window, self.span)
            if high is not None:
                self.m1_high = high
            if low is not None:
                self.m1_low = low
        if m5_at_now is not None:
            self.publish_m5(*m5_at_now)
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
