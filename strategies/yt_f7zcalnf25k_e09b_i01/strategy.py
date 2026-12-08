"""日線 MACD 背離與週線交叉確認。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema


DEFAULTS = {
    "ema_fast": 12,
    "ema_slow": 26,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "pivot_span": 2,
    "weekly_hour_limit": 120,
    "daily_hour_limit": 25,
    "target_r": 2.0,
    "size_ratio": 1.0,
}
RANGES = {'ema_fast': (8, 16), 'ema_slow': (20, 34), 'macd_fast': (8, 16), 'macd_slow': (20, 34), 'macd_signal': (6, 12), 'pivot_span': (1, 3), 'target_r': (1.5, 3.0), 'size_ratio': (0.5, 1.0)}

# [D2] 用紐約牆鐘時間定位週日開市與週五收市。
NEW_YORK = "America/New_York"
SUNDAY_OPEN = np.datetime64("1970-01-04T17:00")
CALENDAR_WEEK = np.timedelta64(1, "W")


def week_start(local_time):
    elapsed_weeks = (local_time - SUNDAY_OPEN) // CALENDAR_WEEK
    return SUNDAY_OPEN + elapsed_weeks * CALENDAR_WEEK


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def comparable(value, round_price):
    # [D1] 無效值不取整，任何包含它的大小比較都不成立。
    raw = float(value)
    return Price(raw, round_price(raw) if isfinite(raw) else np.nan)


class EmaState:
    def __init__(self, period):
        self.period = period
        self.alpha = 2 / (period + 1)
        self.warmup = []
        self.value = np.nan

    def update(self, value):
        # [D3] 以平台 EMA 取得種子，之後只計算新的一項。
        if not isfinite(value):
            self.warmup.clear()
            self.value = np.nan
        elif isfinite(self.value):
            self.value = self.alpha * value + (1 - self.alpha) * self.value
        else:
            self.warmup.append(value)
            if len(self.warmup) == self.period:
                self.value = float(ema(np.asarray(self.warmup), self.period)[-1])
                self.warmup.clear()
        return self.value


@dataclass(frozen=True)
class Day:
    time: np.datetime64
    mid_open: Price
    mid_high: Price
    mid_low: Price
    mid_close: Price
    bid_low: float
    ask_high: float
    bid_close: float
    ask_close: float
    fast: Price
    slow: Price
    macd: Price


@dataclass(frozen=True)
class Swing:
    time: np.datetime64
    extreme: Price
    neighbors: tuple[Price, ...]
    macd: Price
    stop: float
    confirmed_at: np.datetime64
    confirmation_prev: np.datetime64


@dataclass(frozen=True)
class WeeklySample:
    end_local: np.datetime64
    hour_close_time: np.datetime64
    mid_close: float


@dataclass(frozen=True)
class ConfirmedWeek:
    sample: WeeklySample
    end_utc: np.datetime64
    macd: Price
    signal: Price


def record_price(snapshot, name, price):
    snapshot[name] = price.raw
    snapshot[f"{name}_r"] = price.rounded


def utc_text(time):
    return np.datetime_as_string(time, timezone="UTC")


class Strategy:
    title = "日線 MACD 背離與週線交叉確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            low, high = RANGES[name]
            if isinstance(low, int) and isinstance(high, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須為整數")
            if not low <= value <= high:
                raise ValueError(f"{name} 必須介於 {low} 和 {high} 之間")
            self.params[name] = value

        p = self.params
        self.first_daily_limit = max(p["ema_slow"], p["macd_slow"]) + 2 * p["pivot_span"] + 1
        self.first_hour_limit = p["weekly_hour_limit"] * (p["macd_slow"] + p["macd_signal"] + 1)
        self.week_duration = np.timedelta64(p["weekly_hour_limit"], "h")
        self.daily_emas = {
            period: EmaState(period)
            for period in {p["ema_fast"], p["ema_slow"], p["macd_fast"], p["macd_slow"]}
        }
        self.week_macd_fast = EmaState(p["macd_fast"])
        self.week_macd_slow = EmaState(p["macd_slow"])
        self.week_macd_signal = EmaState(p["macd_signal"])
        self.last_daily_time = None
        self.hour_scan_started = False
        self.last_hourly_time = None
        self.pending_week = None
        self.week_current = None
        self.week_prev = None
        self.days = []
        self.swings = {"long": [], "short": []}
        self.divergences = {"long": None, "short": None}
        self.used_confirmation = {"long": None, "short": None}

    def confirm_week(self, local_now, round_price):
        # [D2] 每個有有效收盤價的週只封存一次。
        sample = self.pending_week
        local_end = local_now + (sample.end_local - local_now.to_datetime64())
        end_utc = local_end.tz_localize(NEW_YORK).tz_convert("UTC").to_datetime64()
        # [D3] 缺週不送入指標，信號線只接收逐週算出的 MACD。
        fast = self.week_macd_fast.update(sample.mid_close)
        slow = self.week_macd_slow.update(sample.mid_close)
        line = fast - slow
        signal = self.week_macd_signal.update(line)
        self.week_prev = self.week_current
        self.week_current = ConfirmedWeek(
            sample, end_utc, comparable(line, round_price), comparable(signal, round_price)
        )
        self.pending_week = None

    def scan_hours(self, ctx, local_now):
        # [D2] 首次預熱，其後只取表列日上限，按 H1 收盤時刻去重。
        limit = self.params["daily_hour_limit"] if self.hour_scan_started else self.first_hour_limit
        hours = ctx.bars("H1", limit)
        self.hour_scan_started = True
        times = hours["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0
        if self.last_hourly_time is not None:
            start = times.searchsorted(self.last_hourly_time, side="right")
        if start == len(times):
            return
        self.last_hourly_time = times[-1]

        open_local = hours["open_time"].dt.tz_convert(NEW_YORK).dt.tz_localize(None).to_numpy()[start:]
        close_local = hours["close_time"].dt.tz_convert(NEW_YORK).dt.tz_localize(None).to_numpy()[start:]
        bid_close = hours["bid_close"].to_numpy(dtype=float)[start:]
        ask_close = hours["ask_close"].to_numpy(dtype=float)[start:]
        usable = np.flatnonzero(
            np.isfinite(bid_close) & np.isfinite(ask_close)
            & ~np.isnat(open_local) & ~np.isnat(close_local)
        )
        if not len(usable):
            return
        ends = week_start(open_local[usable]) + self.week_duration
        in_session = (open_local[usable] < ends) & (close_local[usable] <= ends)
        usable, ends = usable[in_session], ends[in_session]
        if not len(usable):
            return

        # [D2] 每個新掃描的週只留下最後一根符合條件的 H1。
        last_of_week = np.r_[ends[:-1] != ends[1:], True]
        for index, end_local in zip(usable[last_of_week], ends[last_of_week]):
            if self.pending_week is not None and self.pending_week.end_local < end_local:
                self.confirm_week(local_now, ctx.round_price)
            price = float((bid_close[index] + ask_close[index]) / 2)
            self.pending_week = WeeklySample(end_local, times[start + index], price)

    def update_weeks(self, ctx):
        # [D2] 以日曆計算最新已完成週，即使該週沒有可用 H1。
        local_now = ctx.now.tz_convert(NEW_YORK).tz_localize(None)
        local_time = local_now.to_datetime64()
        latest_end = week_start(local_time) + self.week_duration
        if local_time < latest_end:
            latest_end -= CALENDAR_WEEK
        self.scan_hours(ctx, local_now)
        if self.pending_week is not None and self.pending_week.end_local <= latest_end:
            self.confirm_week(local_now, ctx.round_price)
        return latest_end

    def scan_days(self, ctx):
        # [D1] 首次依表預熱，各次只用已收盤 D1。
        limit = self.first_daily_limit if self.last_daily_time is None else 1
        bars = ctx.bars("D1", limit)
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if not len(times) or (
            self.last_daily_time is not None and times[-1] <= self.last_daily_time
        ):
            return False
        bid_open, bid_high, bid_low, bid_close = (
            bars[column].to_numpy(dtype=float)
            for column in ("bid_open", "bid_high", "bid_low", "bid_close")
        )
        ask_open, ask_high, ask_low, ask_close = (
            bars[column].to_numpy(dtype=float)
            for column in ("ask_open", "ask_high", "ask_low", "ask_close")
        )
        mid_open = (bid_open + ask_open) / 2
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_close = (bid_close + ask_close) / 2
        p, round_price = self.params, ctx.round_price
        for index, time in enumerate(times):
            # [D3] 按時序更新各 EMA，MACD 以未取整的 EMA 相減。
            for state in self.daily_emas.values():
                state.update(mid_close[index])
            fast = self.daily_emas[p["ema_fast"]].value
            slow = self.daily_emas[p["ema_slow"]].value
            macd_fast = self.daily_emas[p["macd_fast"]].value
            macd_slow = self.daily_emas[p["macd_slow"]].value
            day = Day(
                time=time,
                mid_open=comparable(mid_open[index], round_price),
                mid_high=comparable(mid_high[index], round_price),
                mid_low=comparable(mid_low[index], round_price),
                mid_close=comparable(mid_close[index], round_price),
                bid_low=float(bid_low[index]),
                ask_high=float(ask_high[index]),
                bid_close=float(bid_close[index]),
                ask_close=float(ask_close[index]),
                fast=comparable(fast, round_price),
                slow=comparable(slow, round_price),
                macd=comparable(macd_fast - macd_slow, round_price),
            )
            self.update_swings(day)
        self.last_daily_time = times[-1]
        return True

    def update_swings(self, day):
        # [D4] 右側窗口收齊才確認候選，保留兩側各 pivot_span 根供比較。
        span = self.params["pivot_span"]
        self.days.append(day)
        if len(self.days) < 2 * span + 1:
            return
        candidate = self.days[span]
        neighbors = self.days[:span] + self.days[span + 1:]
        prev_time = self.days[-2].time
        self.days.pop(0)

        high_neighbors = tuple(bar.mid_high for bar in neighbors)
        if all(candidate.mid_high.rounded > price.rounded for price in high_neighbors):
            # [S1] 空單止損取擺高根的賣價最高價。
            self.remember_swing("short", Swing(
                candidate.time, candidate.mid_high, high_neighbors, candidate.macd,
                candidate.ask_high, day.time, prev_time,
            ))

        low_neighbors = tuple(bar.mid_low for bar in neighbors)
        if all(candidate.mid_low.rounded < price.rounded for price in low_neighbors):
            # [S1] 多單止損取擺低根的買價最低價。
            self.remember_swing("long", Swing(
                candidate.time, candidate.mid_low, low_neighbors, candidate.macd,
                candidate.bid_low, day.time, prev_time,
            ))

    def remember_swing(self, direction, swing):
        # [D4] 每次確認同類擺點，就以最近兩個重算該方向的背離。
        recent = self.swings[direction]
        recent.append(swing)
        self.divergences[direction] = None
        if len(recent) < 2:
            return
        if len(recent) > 2:
            recent.pop(0)
        first, second = recent
        if direction == "short":
            # [E1] 價格創更高的擺高，MACD 不創新高。
            divergence = (
                second.extreme.rounded > first.extreme.rounded
                and second.macd.rounded <= first.macd.rounded
            )
        else:
            # [E2] 價格創更低的擺低，MACD 不創新低。
            divergence = (
                second.extreme.rounded < first.extreme.rounded
                and second.macd.rounded >= first.macd.rounded
            )
        if divergence:
            self.divergences[direction] = (first, second)

    def weekly_direction(self, latest_end):
        current, previous = self.week_current, self.week_prev
        # [D2] 無收盤價的最新日曆週不能沿用舊交叉。
        if current is None or previous is None or current.sample.end_local != latest_end:
            return None
        # [F1]
        if (
            current.macd.rounded < current.signal.rounded
            and previous.macd.rounded >= previous.signal.rounded
        ):
            return "short"
        # [F2]
        if (
            current.macd.rounded > current.signal.rounded
            and previous.macd.rounded <= previous.signal.rounded
        ):
            return "long"
        return None

    def snapshot(self, current, previous, first, second, check_px, check_prev, stop, reference, target):
        snapshot = {
            "ema_seed": "sma",
            "daily_close_time": utc_text(current.time),
            "daily_close_time_prev": utc_text(previous.time),
            "confirmation_time": utc_text(second.confirmed_at),
            "confirmation_prev_close_time": utc_text(second.confirmation_prev),
            "reference_entry": reference,
            "target": target,
        }
        for suffix, day in (("", current), ("_prev", previous)):
            record_price(snapshot, f"mid_open{suffix}", day.mid_open)
            record_price(snapshot, f"mid_close{suffix}", day.mid_close)
            record_price(snapshot, f"fast{suffix}", day.fast)
            record_price(snapshot, f"slow{suffix}", day.slow)
        for suffix, week in (("", self.week_current), ("_prev", self.week_prev)):
            record_price(snapshot, f"weekly_macd{suffix}", week.macd)
            record_price(snapshot, f"weekly_signal{suffix}", week.signal)
            snapshot[f"weekly_end{suffix}"] = utc_text(week.end_utc)
            snapshot[f"weekly_h1_close_time{suffix}"] = utc_text(week.sample.hour_close_time)
            snapshot[f"weekly_mid_close{suffix}"] = week.sample.mid_close
        for name, swing in (("swing_first", first), ("swing_second", second)):
            record_price(snapshot, f"{name}_extreme", swing.extreme)
            record_price(snapshot, f"{name}_macd", swing.macd)
            snapshot[f"{name}_time"] = utc_text(swing.time)
            for index, neighbor in enumerate(swing.neighbors, start=1):
                record_price(snapshot, f"{name}_neighbor_{index}", neighbor)
        record_price(snapshot, "stop_check_close", check_px)
        record_price(snapshot, "stop_check_close_prev", check_prev)
        record_price(snapshot, "initial_stop", stop)
        return snapshot

    def on_bar(self, ctx):
        # [D1] 歷史 D1 只初始化，當前根必須在這次判定時剛收盤。
        if ctx.timeframe != "D1" or ctx.symbol != "EURUSD":
            return None
        daily_updated = self.scan_days(ctx)
        latest_end = self.update_weeks(ctx)
        now_utc = ctx.now.to_datetime64()
        if not daily_updated or len(self.days) < 2 or self.last_daily_time != now_utc:
            return None

        # [E8] [S1] [X1] 持倉由引擎按原始止損、止盈出場。
        if ctx.position is not None:
            return None
        direction = self.weekly_direction(latest_end)
        if direction is None or self.divergences[direction] is None:
            return None
        first, second = self.divergences[direction]
        # [E8]
        if self.used_confirmation[direction] == second.confirmed_at:
            return None
        # [F3]
        if not second.confirmation_prev < self.week_current.end_utc <= now_utc:
            return None

        previous, current = self.days[-2:]
        open_r, close_r = current.mid_open.rounded, current.mid_close.rounded
        open_prev_r, close_prev_r = previous.mid_open.rounded, previous.mid_close.rounded
        fast, slow = current.fast.rounded, current.slow.rounded
        fast_prev, slow_prev = previous.fast.rounded, previous.slow.rounded
        # [D1] [E7] 前一根的兩條線都須有效才可取最大值或最小值。
        if not (isfinite(fast_prev) and isfinite(slow_prev)):
            return None

        stop = comparable(second.stop, ctx.round_price)
        if direction == "long":
            # [E3] [E4]
            if not (
                close_prev_r < open_prev_r and close_r > open_r
                and open_r <= close_prev_r and close_r >= open_prev_r
                and (open_r < close_prev_r or close_r > open_prev_r)
            ):
                return None
            # [E6] [E7]
            if not (close_r > fast and close_r > slow and close_prev_r <= max(fast_prev, slow_prev)):
                return None
            # [E8]
            check_px = comparable(current.bid_close, ctx.round_price)
            if not check_px.rounded > stop.rounded:
                return None
            check_prev = comparable(previous.bid_close, ctx.round_price)
            # [X1]
            reference = current.ask_close
            target = reference + self.params["target_r"] * (reference - stop.raw)
        else:
            # [E3] [E4]
            if not (
                close_prev_r > open_prev_r and close_r < open_r
                and open_r >= close_prev_r and close_r <= open_prev_r
                and (open_r > close_prev_r or close_r < open_prev_r)
            ):
                return None
            # [E5] [E7]
            if not (close_r < fast and close_r < slow and close_prev_r >= min(fast_prev, slow_prev)):
                return None
            # [E8]
            check_px = comparable(current.ask_close, ctx.round_price)
            if not check_px.rounded < stop.rounded:
                return None
            check_prev = comparable(previous.ask_close, ctx.round_price)
            # [X1]
            reference = current.bid_close
            target = reference - self.params["target_r"] * (stop.raw - reference)

        snapshot = self.snapshot(current, previous, first, second, check_px, check_prev, stop, reference, target)
        # [S1] [X1] [P1] 原價交單，由引擎算基礎倉位後套用比例。
        instruction = Open(
            direction, stop=stop.raw, target=target, indicators=snapshot,
            size_factor=self.params["size_ratio"],
        )
        # [E8] 發出指令即使用該對擺點。
        self.used_confirmation[direction] = second.confirmed_at
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
