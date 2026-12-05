"""紐約開盤區間突破回踩策略。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import atr


DEFAULTS = {
    "orb_start_minute": 570,
    "orb_bars": 3,
    "entry_cutoff_minute": 720,
    "atr_period": 14,
    "orb_min_atr": 1.0,
    "orb_max_atr": 3.0,
    "breakout_atr_multiple": 1.0,
    "target_rr": 4.5,
    "target_rr_step": 0.5,
    "size_factor": 1.0,
}
RANGES = {'target_rr': (2.5, 4.5)}

TIMEFRAME = "M5"
NEW_YORK = "America/New_York"
BAR_DURATION = np.timedelta64(int(TIMEFRAME[1:]), "m")
QUOTE_TICK = float("0.00001")  # [E8] EURUSD 的五位小數報價單位。


def mid_prices(bars, field):
    # [D3] 各欄分別以兩側報價求中間價。
    bid = bars[f"bid_{field}"].to_numpy(dtype=float, na_value=np.nan)
    ask = bars[f"ask_{field}"].to_numpy(dtype=float, na_value=np.nan)
    return (bid + ask) / 2


def snapshot_pair(ctx, name, values, current_r):
    previous = float(values[-2]) if len(values) > 1 else math.nan
    return {
        name: float(values[-1]),
        f"{name}_r": current_r,
        f"{name}_prev": previous if math.isfinite(previous) else None,
        f"{name}_prev_r": ctx.round_price(previous) if math.isfinite(previous) else None,
    }


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須是數值")
            if name != "target_rr" and value != default:
                raise ValueError(f"{name} 固定為 {default}")

        # [X1] 倍數由下限二點五起，按固定間距遞增至四點五，包含兩端。
        rr_min = RANGES["target_rr"][0]
        rr_max = rr_min + 2
        rr = p["target_rr"]
        if not rr_min <= rr <= rr_max or (rr - rr_min) % DEFAULTS["target_rr_step"] != 0:
            raise ValueError(f"target_rr 須在 {rr_min} 到 {rr_max} 之間並符合 target_rr_step")

        self.params = {**DEFAULTS, "target_rr": float(rr)}
        self.session_day = None
        self.orb_start = None
        self.orb_end = None
        self.entry_cutoff = None
        self.orb_high = None
        self.orb_low = None
        self.orb_high_r = None
        self.orb_low_r = None
        self.orb_qualified = False
        self.orb_snapshot = {}
        self.candidate_direction = None
        self.breakout_snapshot = {}
        self.order_sent = False

    def clear_candidate(self):
        # [F6] 每個候選獨立記錄，結束後不能再沿用或送單。
        self.candidate_direction = None
        self.breakout_snapshot = {}
        self.order_sent = False

    def start_session(self, day):
        # [D2] 先在當地牆上時間計算鐘點，再套用紐約時區。
        p = self.params
        self.session_day = day
        start = day + np.timedelta64(p["orb_start_minute"], "m")
        end = start + BAR_DURATION * p["orb_bars"]
        cutoff = day + np.timedelta64(p["entry_cutoff_minute"], "m")
        self.orb_start = start.tz_localize(NEW_YORK)
        self.orb_end = end.tz_localize(NEW_YORK)
        self.entry_cutoff = cutoff.tz_localize(NEW_YORK)
        self.orb_high = None
        self.orb_low = None
        self.orb_high_r = None
        self.orb_low_r = None
        self.orb_qualified = False
        self.orb_snapshot = {}
        self.clear_candidate()  # [F6]

    def reference_atr(self, closes_at, before, highs, lows, closes):
        # [D4] 只用截至指定開盤時刻的 n 根 TR 及其最早的前收盤。
        period = self.params["atr_period"]
        end = closes_at.searchsorted(before, side="right")
        start = end - period - 1
        if start < 0:
            return None
        value = atr(highs[start:end], lows[start:end], closes[start:end], period)
        return value if math.isfinite(value) else None

    def establish_orb(self, ctx):
        # [D2] 區間終點驗證整組開盤與收盤時槽。
        p = self.params
        count = p["orb_bars"]
        bars = ctx.bars(TIMEFRAME, p["atr_period"] + count + 1)
        if len(bars) < count:
            return
        opens_at = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-count:]
        closes_at = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first_open = self.orb_start.to_datetime64()
        expected = first_open + BAR_DURATION * np.arange(count)
        if not np.array_equal(opens_at, expected) or not np.array_equal(closes_at[-count:], expected + BAR_DURATION):
            return
        highs = mid_prices(bars, "high")
        lows = mid_prices(bars, "low")
        if not np.isfinite(highs[-count:]).all() or not np.isfinite(lows[-count:]).all():
            return

        # [D1] 區間上下界一經建立，保存至當日結束。
        self.orb_high = float(highs[-count:].max())
        self.orb_low = float(lows[-count:].min())
        self.orb_high_r = ctx.round_price(self.orb_high)
        self.orb_low_r = ctx.round_price(self.orb_low)

        # [F3] 用近期 ATR 篩選區間寬度。
        # [F4] 在區間建立時固定篩選結果，寬度上下限皆含相等。
        ref_atr = self.reference_atr(closes_at, first_open, highs, lows, mid_prices(bars, "close"))
        if ref_atr is None:
            return
        ref_atr_r = ctx.round_price(ref_atr)
        if ref_atr_r <= 0:  # [D4]
            return
        width = self.orb_high - self.orb_low
        min_width = p["orb_min_atr"] * ref_atr
        max_width = p["orb_max_atr"] * ref_atr
        width_r = ctx.round_price(width)
        min_width_r = ctx.round_price(min_width)
        max_width_r = ctx.round_price(max_width)
        self.orb_qualified = min_width_r <= width_r <= max_width_r
        self.orb_snapshot = {
            "orb_start": self.orb_start.isoformat(),
            "orb_end": self.orb_end.isoformat(),
            "entry_cutoff": self.entry_cutoff.isoformat(),
            "orb_high": self.orb_high,
            "orb_high_r": self.orb_high_r,
            "orb_low": self.orb_low,
            "orb_low_r": self.orb_low_r,
            "orb_width": width,
            "orb_width_r": width_r,
            "orb_atr": ref_atr,
            "orb_atr_r": ref_atr_r,
            "orb_min_width": min_width,
            "orb_min_width_r": min_width_r,
            "orb_max_width": max_width,
            "orb_max_width_r": max_width_r,
            "atr_method": "sma_true_range",
        }

    def signal_bars(self, ctx, count):
        # [F2] 信號來自當前剛收盤且開盤時刻不早於 ORB 終點的 M5。
        bars = ctx.bars(TIMEFRAME, count)
        if len(bars) == 0:
            return None
        closes_at = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        opened_at = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
        if closes_at[-1] == ctx.now.to_datetime64() and opened_at >= self.orb_end.to_datetime64():
            return bars, opened_at, closes_at
        return None

    def find_breakout(self, ctx):
        p = self.params
        data = self.signal_bars(ctx, p["atr_period"] + 2)
        if data is None:
            return
        bars, opened_at, closes_at = data
        if len(bars) < 2:
            return
        closes = mid_prices(bars, "close")
        previous, current = float(closes[-2]), float(closes[-1])
        if not math.isfinite(previous) or not math.isfinite(current):
            return
        previous_r = ctx.round_price(previous)
        current_r = ctx.round_price(current)

        if previous_r <= self.orb_high_r < current_r:  # [E2]
            direction = "long"
            amplitude = current - self.orb_high
        elif current_r < self.orb_low_r <= previous_r:  # [E3]
            direction = "short"
            amplitude = self.orb_low - current
        else:
            return

        # [E1] 突破幅度及其 ATR 門檻各自從原值取整。
        ref_atr = self.reference_atr(
            closes_at, opened_at, mid_prices(bars, "high"), mid_prices(bars, "low"), closes
        )
        if ref_atr is None:
            return
        ref_atr_r = ctx.round_price(ref_atr)
        if ref_atr_r <= 0:  # [D4]
            return
        threshold = p["breakout_atr_multiple"] * ref_atr
        threshold_r = ctx.round_price(threshold)
        amplitude_r = ctx.round_price(amplitude)
        if amplitude_r <= threshold_r:
            return

        self.candidate_direction = direction  # [F6]
        self.breakout_snapshot = {
            "breakout_open_time": str(np.datetime_as_string(opened_at, timezone="UTC")),
            "breakout_close_time": ctx.now.isoformat(),
            "breakout_close": current,
            "breakout_close_r": current_r,
            "breakout_close_prev": previous,
            "breakout_close_prev_r": previous_r,
            "breakout_atr": ref_atr,
            "breakout_atr_r": ref_atr_r,
            "breakout_amplitude": amplitude,
            "breakout_amplitude_r": amplitude_r,
            "breakout_threshold": threshold,
            "breakout_threshold_r": threshold_r,
        }

    def process_candidate(self, ctx):
        data = self.signal_bars(ctx, 1 if self.order_sent else 2)
        if data is None:
            return None
        bars, opened_at, _ = data
        closes = mid_prices(bars, "close")
        current = float(closes[-1])
        if not math.isfinite(current):
            return None
        current_r = ctx.round_price(current)
        direction = self.candidate_direction
        is_long = direction == "long"
        sign = 1 if is_long else -1
        boundary_r = self.orb_high_r if is_long else self.orb_low_r

        # [F5] [F6] 候選失效的當根只結束候選，尚有掛單時撤單。
        returned = current_r <= boundary_r if is_long else current_r >= boundary_r
        if returned:
            self.clear_candidate()
            if ctx.order is not None:
                return CancelOrder("回踩收盤失去突破方向")
            return None
        if self.order_sent:
            return None

        mid_field = "low" if is_long else "high"
        extremes = mid_prices(bars, mid_field)
        extreme = float(extremes[-1])
        if not math.isfinite(extreme):
            return None
        extreme_r = ctx.round_price(extreme)
        # [E4] 多頭回踩的最低價須嚴格低於上界。
        # [E5] 空頭回踩的最高價須嚴格高於下界。
        crossed_back = extreme_r < boundary_r if is_long else extreme_r > boundary_r
        if not crossed_back:
            return None

        # [E6] 多頭須續破賣價高點。
        # [E7] 空頭須續破買價低點。
        # [E8] 以對應報價極值外一檔的突破單交給引擎觸發。
        quote_field = "ask_high" if is_long else "bid_low"
        quotes = bars[quote_field].to_numpy(dtype=float, na_value=np.nan)
        quote = float(quotes[-1])
        if not math.isfinite(quote):
            return None
        quote_r = ctx.round_price(quote)
        trigger = quote_r + sign * QUOTE_TICK
        price = ctx.round_price(trigger)
        # [S1] 多頭止損取原始下界。
        # [S2] 空頭止損取原始上界。
        stop = self.orb_low if is_long else self.orb_high
        risk = abs(price - stop)  # [X2]
        target = price + sign * self.params["target_rr"] * risk  # [X1] [X2]

        snapshot = {
            **self.orb_snapshot,
            **self.breakout_snapshot,
            **snapshot_pair(ctx, "retest_close", closes, current_r),
            **snapshot_pair(ctx, f"retest_mid_{mid_field}", extremes, extreme_r),
            **snapshot_pair(ctx, f"retest_{quote_field}", quotes, quote_r),
            "retest_open_time": str(np.datetime_as_string(opened_at, timezone="UTC")),
            "retest_close_time": ctx.now.isoformat(),
            "order_price": trigger,
            "order_price_r": price,
            "stop": stop,
            "target": target,
            "planned_risk": risk,
        }
        order = PlaceOrder(
            kind="stop",
            direction=direction,
            price=price,
            stop=stop,
            target=target,
            size_factor=self.params["size_factor"],  # [P1]
            expire_at=self.entry_cutoff,  # [E8] 最後一根可檢查的 M1 可恰在此時收盤。
            indicators=snapshot,
        )
        self.order_sent = True  # [F6]
        return order

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != TIMEFRAME:
            return None
        now = ctx.now
        day = now.tz_convert(NEW_YORK).tz_localize(None).normalize()  # [D2]
        if day != self.session_day:
            self.start_session(day)
        if now == self.orb_end:
            self.establish_orb(ctx)  # [D2] [F4]

        if now >= self.entry_cutoff:  # [F1] [F2]
            if self.candidate_direction is not None:
                self.clear_candidate()  # [F6] 掛單交由引擎按有效期處理。
            return None
        if now <= self.orb_end or not self.orb_qualified:  # [F2] [F4]
            return None

        if self.order_sent and ctx.order is None:
            self.clear_candidate()  # [F6] 成交、拒單或掛單消失，當根不再搜尋。
            return None
        # [S3] [X2] 開倉時的止損及止盈持續有效。
        if ctx.position is not None:  # [F6]
            return None
        if self.candidate_direction is not None:
            return self.process_candidate(ctx)
        if ctx.order is None:  # [F6]
            self.find_breakout(ctx)
        return None
