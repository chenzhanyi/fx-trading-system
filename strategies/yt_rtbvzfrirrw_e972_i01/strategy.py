"""訂單塊中線回撤反轉，依規則單在 M1 收盤判定。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "ob_mid_ratio": 0.5,
    "impulse_atr_period": 14,
    "impulse_atr_multiple": 1.0,
    "mid_tolerance": 200,
    "mid_tolerance_fraction": 0.10,
    "stop_buffer": 1,
    "reward_multiple": 3,
    "size_factor": 1.0,
}
RANGES = {'impulse_atr_multiple': (0.75, 1.5), 'impulse_atr_period': (10, 20), 'mid_tolerance': (50, 300), 'mid_tolerance_fraction': (0.05, 0.15), 'reward_multiple': (2, 4), 'size_factor': (0.5, 1.0), 'stop_buffer': (1, 10)}

PRICE_PER_POINT = float("0.01")  # 基本信息指定的每點價格


@dataclass(frozen=True)
class Candidate:
    direction: str
    close_time: np.datetime64
    lower: float
    lower_r: float
    upper: float
    upper_r: float
    mid: float
    mid_r: float
    touch_lower: float
    touch_lower_r: float
    touch_upper: float
    touch_upper_r: float
    structure_snapshot: dict


def mid_prices(bars, field):
    # [D3] 逐欄從買賣價原值計算中間價。
    bid = bars[f"bid_{field}"].to_numpy()
    ask = bars[f"ask_{field}"].to_numpy()
    return (bid + ask) / 2


def price_snapshot(values):
    snapshot = {}
    for label, raw, rounded in values:
        snapshot[label] = float(raw)
        snapshot[f"{label}_r"] = rounded
    return snapshot


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            is_switch = isinstance(default, bool)
            if is_switch:
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值，收到 {value!r}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if not is_switch and isinstance(lower, int) and isinstance(upper, int):
                if not isinstance(value, int):
                    raise ValueError(f"{name} 必須為整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower!r} 和 {upper!r}，收到 {value!r}")
            self.params[name] = value

        self.last_m15_close = None  # [D6]
        self.candidate = None  # [D6]
        self.touched = False  # [D6] [E3]

    def clear_candidate(self):
        # [D6] 候選和它的觸及狀態一起結束。
        self.candidate = None
        self.touched = False

    def find_candidate(self, ctx, bars, close_time, need):
        if len(bars) < need:  # [D5]
            return None

        # [D4] [D5] 依資料順序取最新根及緊接在前的兩根。
        k3, k2 = -1, -2
        k1 = k2 - 1
        opens = mid_prices(bars, "open")
        highs = mid_prices(bars, "high")
        lows = mid_prices(bars, "low")
        closes = mid_prices(bars, "close")

        # [D1] K 線 1 的全價幅定義訂單塊。
        lower, upper = float(lows[k1]), float(highs[k1])
        open1, open2 = opens[k1], opens[k2]
        close1, close2, close3 = closes[k1], closes[k2], closes[k3]
        # [D3] 所有比較使用平台取整值。
        round_px = ctx.round_price
        lower_r, upper_r = round_px(lower), round_px(upper)
        open1_r, open2_r = round_px(open1), round_px(open2)
        close1_r, close2_r, close3_r = round_px(close1), round_px(close2), round_px(close3)

        # [D5] 位移的方向、突破與延續。
        if close1_r < open1_r and close2_r > upper_r and close2_r > open2_r and close3_r > close2_r:
            direction = "long"
        elif close1_r > open1_r and close2_r < lower_r and close2_r < open2_r and close3_r < close2_r:
            direction = "short"
        else:
            return None

        # [D5] 窗口截止在 K 線 1，並保留第一個 TR 所需的前收盤。
        p = self.params
        baseline = atr(highs[:k2], lows[:k2], closes[:k2], p["impulse_atr_period"])
        if not isfinite(baseline):
            return None
        body = abs(close2 - open2)
        required_body = baseline * p["impulse_atr_multiple"]
        body_r, required_body_r = round_px(body), round_px(required_body)
        if body_r < required_body_r:  # [D5] 相等成立。
            return None

        width = upper - lower
        mid = lower + width * p["ob_mid_ratio"]  # [D2]
        tolerance = min(p["mid_tolerance"] * PRICE_PER_POINT, width * p["mid_tolerance_fraction"])  # [E3]
        touch_lower, touch_upper = mid - tolerance, mid + tolerance  # [E3]

        structure_snapshot = price_snapshot((
            ("m15_k1_open", open1, open1_r),
            ("m15_k1_close", close1, close1_r),
            ("m15_open_prev", open2, open2_r),
            ("m15_close_prev", close2, close2_r),
            ("m15_close", close3, close3_r),
            ("impulse_body", body, body_r),
            ("impulse_body_minimum", required_body, required_body_r),
        ))
        structure_snapshot["impulse_atr"] = baseline
        structure_snapshot["impulse_atr_method"] = "sma"
        return Candidate(
            direction=direction,
            close_time=close_time,
            lower=lower,
            lower_r=lower_r,
            upper=upper,
            upper_r=upper_r,
            mid=mid,
            mid_r=round_px(mid),
            touch_lower=touch_lower,
            touch_lower_r=round_px(touch_lower),
            touch_upper=touch_upper,
            touch_upper_r=round_px(touch_upper),
            structure_snapshot=structure_snapshot,
        )

    def update_candidate(self, ctx):
        latest = ctx.bars("M15", 1)
        if latest.empty:
            return

        # [D6] 每根 M15 只處理一次，首次較早的收盤只登記時間。
        latest_close = latest["close_time"].to_numpy(dtype="datetime64[ns]")[-1]
        if latest_close == self.last_m15_close:
            return
        if self.last_m15_close is None and latest_close < ctx.now.to_datetime64():
            self.last_m15_close = latest_close
            return

        # [D5] 基準根數加首個 TR 的前收盤，以及 K 線 2 和 K 線 3。
        need = self.params["impulse_atr_period"] + 1 + 2
        bars = ctx.bars("M15", need)
        candidate = self.find_candidate(ctx, bars, latest_close, need)
        self.last_m15_close = latest_close
        if candidate is not None:  # [D6]
            self.candidate = candidate
            self.touched = False

    def on_bar(self, ctx):
        if ctx.symbol != "XAUUSD":  # [F1] 規則單指定的非加密貨幣品種。
            return None
        if ctx.timeframe != "M1":  # [D3]
            return None

        self.update_candidate(ctx)  # [D6]
        candidate = self.candidate
        if candidate is None:  # [E1]
            return None

        bars = ctx.bars("M1", 2)  # [D3]
        if bars.empty:
            return None
        open_time = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
        if open_time < candidate.close_time:  # [D6]
            return None

        round_px = ctx.round_price  # [D3]
        bid_closes = bars["bid_close"].to_numpy()
        ask_closes = bars["ask_close"].to_numpy()
        close_px = (bid_closes[-1] + ask_closes[-1]) / 2  # [D3]
        close_r = round_px(close_px)
        is_long = candidate.direction == "long"

        # [D7] 先判定穿越失效，等於邊界仍保留。
        invalid = close_r < candidate.lower_r if is_long else close_r > candidate.upper_r
        if invalid:  # [F2] 穿越失效時不能入場。
            self.clear_candidate()
            return None

        # [E3] 區域相交可延續觸及狀態，離開區域即清空。
        highs, lows = mid_prices(bars, "high"), mid_prices(bars, "low")
        high_r, low_r = round_px(highs[-1]), round_px(lows[-1])
        touched_before = self.touched
        if high_r < candidate.lower_r or low_r > candidate.upper_r:
            self.touched = False
        elif high_r >= candidate.touch_lower_r and low_r <= candidate.touch_upper_r:
            self.touched = True
        if not self.touched or len(bars) < 2:  # [F2] 觸及後才檢查雙根反轉。
            return None

        opens = mid_prices(bars, "open")
        open_px, open_prev = opens[-1], opens[-2]
        close_prev = (bid_closes[-2] + ask_closes[-2]) / 2  # [D3]
        open_r, open_prev_r, close_prev_r = round_px(open_px), round_px(open_prev), round_px(close_prev)
        if is_long:  # [E4]
            confirmed = (
                close_prev_r < open_prev_r
                and close_r > open_r
                and close_r > candidate.mid_r
                and open_r <= close_prev_r
                and close_r >= open_prev_r
                and (open_r < close_prev_r or close_r > open_prev_r)
            )
        else:  # [E5]
            confirmed = (
                close_prev_r > open_prev_r
                and close_r < open_r
                and close_r < candidate.mid_r
                and open_r >= close_prev_r
                and close_r <= open_prev_r
                and (open_r > close_prev_r or close_r < open_prev_r)
            )
        if not confirmed:  # [E2]
            return None

        # [S1] 固定正偏移將止損設在原始邊界外。
        # [S2] 以下用原值一次設定止損，持倉期間沿用。
        offset = self.params["stop_buffer"] * PRICE_PER_POINT
        stop = candidate.lower - offset if is_long else candidate.upper + offset
        # [X2] 以當前 M1 的入場方向報價作參考。
        entry_reference = float(ask_closes[-1] if is_long else bid_closes[-1])
        entry_reference_r, stop_r = round_px(entry_reference), round_px(stop)
        valid_reference = entry_reference_r > stop_r if is_long else entry_reference_r < stop_r
        can_enter = ctx.position is None and valid_reference  # [F3]
        self.clear_candidate()  # [D6] 完成首次入場判定後即清空候選。
        if not can_enter:
            return None

        # [X1] [X2] 以原值計算固定止盈，出場交由引擎。
        risk = entry_reference - stop if is_long else stop - entry_reference
        reward = risk * self.params["reward_multiple"]
        target = entry_reference + reward if is_long else entry_reference - reward

        snapshot = candidate.structure_snapshot.copy()
        snapshot.update(price_snapshot((
            ("open", open_px, open_r),
            ("high", highs[-1], high_r),
            ("low", lows[-1], low_r),
            ("close", close_px, close_r),
            ("open_prev", open_prev, open_prev_r),
            ("high_prev", highs[-2], round_px(highs[-2])),
            ("low_prev", lows[-2], round_px(lows[-2])),
            ("close_prev", close_prev, close_prev_r),
            ("ob_lower", candidate.lower, candidate.lower_r),
            ("ob_upper", candidate.upper, candidate.upper_r),
            ("ob_mid", candidate.mid, candidate.mid_r),
            ("touch_lower", candidate.touch_lower, candidate.touch_lower_r),
            ("touch_upper", candidate.touch_upper, candidate.touch_upper_r),
            ("entry_reference", entry_reference, entry_reference_r),
            ("stop", stop, stop_r),
        )))
        snapshot["candidate_close_time"] = str(candidate.close_time)
        snapshot["m1_open_time"] = str(open_time)
        snapshot["touched_before"] = touched_before
        snapshot["reference_risk"] = risk

        return Open(  # [E6]
            direction=candidate.direction,
            stop=stop,
            target=target,
            indicators=snapshot,
            size_factor=self.params["size_factor"],  # [P1]
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
