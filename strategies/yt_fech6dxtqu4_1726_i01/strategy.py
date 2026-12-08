"""EURUSD H4 均線與前高前低支阻轉換回調策略。"""
from __future__ import annotations

from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "ma_period": 50,
    "atr_period": 14,
    "pivot_side": 2,
    "pullback_min": 2,
    "confluence_atr": 0.5,
    "signal_body_atr": 0.5,
    "stop_atr": 0.5,
    "reward_risk": 2.0,
    "size_factor": 1.0,
}
RANGES = {'ma_period': (40, 60), 'atr_period': (10, 20), 'pivot_side': (1, 3), 'pullback_min': (2, 4), 'confluence_atr': (0.25, 0.75), 'signal_body_atr': (0.35, 0.75), 'stop_atr': (0.5, 1.0), 'reward_risk': (1.5, 2.5), 'size_factor': (0.5, 1.0)}


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                allowed_types = (bool,) if type(default) is bool else (int, float)
                if type(value) not in allowed_types or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            integer_range = type(lower) is int and type(upper) is int
            allowed_types = (int,) if integer_range else (int, float)
            if type(value) not in allowed_types or not lower <= value <= upper:
                kind = "整數" if integer_range else "數值"
                raise ValueError(f"{name} 必須是 {lower} 至 {upper} 範圍內的{kind}")
            self.params[name] = value

        self.lookback = max(
            self.params["ma_period"] + 1,
            self.params["atr_period"] + 2,
            2 * self.params["pivot_side"] + 1,
        )
        self.last_close_time = None
        self.pivots = {"high": [], "low": []}  # [D4]
        self.breakouts = {"long": None, "short": None}  # [D5]
        self.pullbacks = {"long": 0, "short": 0}  # [D6]

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H4":  # [D1]
            return None
        bars = ctx.bars(ctx.timeframe, self.lookback)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy()
        # [D4] 首次判定只確認右側窗口剛完成的擺點。
        start = len(times) - 1
        if self.last_close_time is not None:
            start = times.searchsorted(self.last_close_time, side="right")
        if start == len(times):
            return None

        # [D1] 以對應的買賣價欄位計算中間價。
        bid, ask = (
            {
                field: bars[f"{side}_{field}"].to_numpy(dtype=float, na_value=np.nan)
                for field in ("open", "high", "low", "close")
            }
            for side in ("bid", "ask")
        )
        mid = {field: (bid[field] + ask[field]) / 2 for field in bid}
        closes = mid["close"]

        instruction = None
        for index in range(start, len(times)):
            # [D5] 突破比較使用本根確認擺點之前的參考價。
            high_ref = self.pivots["high"][-1][0] if self.pivots["high"] else None
            low_ref = self.pivots["low"][-1][0] if self.pivots["low"] else None
            pivot_checks = self.confirm_pivots(ctx, times, mid, index)

            if index == len(times) - 1 and ctx.position is None and ctx.order is None:  # [E9]
                instruction = self.entry(ctx, times, mid, bid, ask, high_ref, low_ref, pivot_checks)

            # [D5]
            # [D6] 當根突破與回調只供下一根使用，持倉期間照常更新。
            prior_close = closes[index - 1] if index > 0 else np.nan
            self.advance_breakouts(ctx, times[index], closes[index], prior_close, high_ref, low_ref)

        self.last_close_time = times[-1]
        return instruction

    def confirm_pivots(self, ctx, times, mid, index):
        # [D4] 只檢查本根收盤後可確認的中心。比較鄰根的極值即可判斷全部鄰根。
        side = self.params["pivot_side"]
        center = index - side
        checks = {}
        if center < side:
            return checks

        r = ctx.round_price
        for field, extreme, sign in (("high", max, 1), ("low", min, -1)):
            window = mid[field][center - side:index + 1]
            if not np.isfinite(window).all():
                continue
            candidate = window[side]
            neighbor = extreme(extreme(window[:side]), extreme(window[side + 1:]))
            if sign * r(candidate) > sign * r(neighbor):  # [D1]
                pivots = self.pivots[field]
                pivots.append((candidate, times[center]))
                del pivots[:-2]
            checks[f"pivot_{field}_candidate"] = candidate
            checks[f"pivot_{field}_neighbor_extreme"] = neighbor
        return checks

    def advance_breakouts(self, ctx, close_time, mid_close, prior_close, high_ref, low_ref):
        # [D1]
        # [D6] 缺少任一收盤價時，兩個方向的連續計數均中斷。
        if not (isfinite(mid_close) and isfinite(prior_close)):
            self.pullbacks["long"] = 0
            self.pullbacks["short"] = 0
            return

        r = ctx.round_price
        close_r, prior_close_r = r(mid_close), r(prior_close)
        for direction, ref, sign in (("long", high_ref, 1), ("short", low_ref, -1)):
            # [D5] 記錄被穿越的原價位；突破根不計為回調。
            if ref is not None and sign * prior_close_r <= sign * r(ref) < sign * close_r:
                self.breakouts[direction] = (ref, close_time)
                self.pullbacks[direction] = 0
            elif self.breakouts[direction] is not None and sign * close_r < sign * prior_close_r:  # [D6]
                self.pullbacks[direction] += 1
            else:  # [D6]
                self.pullbacks[direction] = 0

    def entry(self, ctx, times, mid, bid, ask, high_ref, low_ref, pivot_checks):
        p = self.params
        closes = mid["close"]
        if len(closes) < p["ma_period"] or len(closes) < 2:  # [D1] [D2]
            return None
        close_px, close_prev = closes[-1], closes[-2]
        open_px = mid["open"][-1]
        if not all(isfinite(value) for value in (close_px, close_prev, open_px)):  # [D1]
            return None

        # [E8] 反轉形態的價格條件也決定了唯一可能的入場方向。
        r = ctx.round_price
        close_r, close_prev_r, open_r = r(close_px), r(close_prev), r(open_px)
        if close_r > close_prev_r and close_r > open_r:
            direction, sign = "long", 1
        elif close_r < close_prev_r and close_r < open_r:
            direction, sign = "short", -1
        else:
            return None

        breakout = self.breakouts[direction]  # [D5] [E5]
        count = self.pullbacks[direction]  # [D6]
        if breakout is None or count < p["pullback_min"]:  # [E4] [E5]
            return None
        level, breakout_time = breakout

        # [E2]
        # [E3] 取截至信號根收盤已確認的擺點。
        if any(len(pivots) < 2 for pivots in self.pivots.values()):
            return None
        (pivot_high_prev, pivot_high_prev_time), (pivot_high, pivot_high_time) = self.pivots["high"]
        (pivot_low_prev, pivot_low_prev_time), (pivot_low, pivot_low_time) = self.pivots["low"]
        if sign * r(pivot_high) <= sign * r(pivot_high_prev) or sign * r(pivot_low) <= sign * r(pivot_low_prev):
            return None

        # [D2] 分別給 SMA 完整的單根窗口，避免窗外的缺值影響當根。
        ma_period = p["ma_period"]
        ma = sma(closes[-ma_period:], ma_period)[-1]
        if not isfinite(ma) or sign * close_r <= sign * r(ma):  # [E1]
            return None
        ma_prev = sma(closes[-ma_period - 1:-1], ma_period)[-1]

        # [D3] 簡單平均 ATR；每項真實波幅都用上一根收盤。
        high, low = mid["high"], mid["low"]
        atr_period = p["atr_period"]
        atr_window = slice(-atr_period - 2, None)
        atr_values = atr_series(high[atr_window], low[atr_window], closes[atr_window], atr_period, method="sma")
        atr_value, atr_prev = atr_values[-1], atr_values[-2]
        if not isfinite(atr_value):  # [D1]
            return None
        body = abs(close_px - open_px)
        body_min = atr_value * p["signal_body_atr"]
        if r(body) < r(body_min):  # [E8]
            return None

        # [E5]
        # [E6]
        # [E7] 先檢查信號根，再檢查回調末根；使用第一個符合的區間。
        zone_checks = {}
        for offset, suffix, average, volatility in ((-1, "", ma, atr_value), (-2, "_prev", ma_prev, atr_prev)):
            if times[offset] <= breakout_time or not all(
                isfinite(value) for value in (average, volatility, high[offset], low[offset])
            ):
                continue
            gap = abs(average - level)
            gap_max = volatility * p["confluence_atr"]
            zone_low, zone_high = min(average, level), max(average, level)
            zone_checks.update({
                f"confluence_gap{suffix}": gap,
                f"confluence_gap_max{suffix}": gap_max,
                f"zone_low{suffix}": zone_low,
                f"zone_high{suffix}": zone_high,
            })
            if r(gap) <= r(gap_max) and r(low[offset]) <= r(zone_high) and r(high[offset]) >= r(zone_low):
                break
        else:
            return None

        # [S2] 止損與止盈使用原值；取整只用於判定。
        buffer = p["stop_atr"] * atr_value
        if direction == "long":
            edge = zone_low
            stop = min(edge, low[-1]) - buffer
            ref_entry = ask["close"][-1]
        else:
            edge = zone_high
            stop = max(edge, high[-1]) + buffer
            ref_entry = bid["close"][-1]

        if sign * r(stop) >= sign * r(edge):  # [S1] [E9]
            return None
        risk = sign * (ref_entry - stop)  # [X2]
        if r(risk) <= r(0):  # [X2] [E9]
            return None
        target = ref_entry + sign * p["reward_risk"] * risk  # [X1] [X2]

        prices = {
            "close": close_px, "close_prev": close_prev,
            "open": open_px, "open_prev": mid["open"][-2],
            "high": high[-1], "high_prev": high[-2],
            "low": low[-1], "low_prev": low[-2],
            "ma": ma, "ma_prev": ma_prev,
            "atr": atr_value, "atr_prev": atr_prev,
            "pivot_high": pivot_high, "pivot_high_prev": pivot_high_prev,
            "pivot_low": pivot_low, "pivot_low_prev": pivot_low_prev,
            "breakout_high_ref": high_ref, "breakout_low_ref": low_ref,
            "breakout_level": level,
            "body": body, "body_min": body_min,
            "body_prev": abs(close_prev - mid["open"][-2]),
            "body_min_prev": atr_prev * p["signal_body_atr"],
            "stop": stop,
            "ref_entry": ref_entry, "risk": risk, "risk_min": 0, "target": target,
            **pivot_checks,
            **zone_checks,
        }
        snapshot = {
            "atr_method": "sma",
            "breakout_time": str(breakout_time),
            "touch_time": str(times[offset]),
            "pivot_high_time": str(pivot_high_time),
            "pivot_high_prev_time": str(pivot_high_prev_time),
            "pivot_low_time": str(pivot_low_time),
            "pivot_low_prev_time": str(pivot_low_prev_time),
            "pullback_count": count,
            "pullback_min": p["pullback_min"],
        }
        for name, value in prices.items():
            valid = value is not None and isfinite(value)
            snapshot[name] = float(value) if valid else None
            snapshot[f"{name}_r"] = r(value) if valid else None

        # [E9] 市價單由引擎在下一個可成交 M1 開盤執行。
        # [X3] 整筆倉位只用入場時設定的固定止損與止盈出場。
        # [P1] 由引擎計算基礎倉位，再套用比例。
        return Open(direction, stop=float(stop), target=float(target), indicators=snapshot, size_factor=p["size_factor"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
