"""H4 無須清掃的 CHoCH 均值回歸策略。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "swing_span": 2,
    "ny_start": 570,
    "ny_end": 960,
    "run_days": 3,
    "stop_buffer": 0.1,
    "reward_risk": 1.0,
    "size_factor": 1.0,
}
RANGES = {'swing_span': (1, 4), 'ny_start': (540, 600), 'ny_end': (900, 990), 'run_days': (2, 4), 'stop_buffer': (0.1, 1.0), 'reward_risk': (0.75, 1.25), 'size_factor': (0.5, 1.0)}

# EURUSD 的固定點值，依規則單基本信息。
EURUSD_POINT = float("0.0001")
MINUTES_PER_HOUR = int(np.timedelta64(1, "h") / np.timedelta64(1, "m"))


@dataclass(frozen=True)
class BarExtremes:
    mid_high: float
    mid_high_r: float | None
    mid_low: float
    mid_low_r: float | None
    ask_high: float
    bid_low: float


def price_column(bars, name):
    return bars[name].to_numpy(dtype=float, na_value=np.nan)


def record_price(snapshot, name, value, rounded):
    snapshot[name] = float(value)
    snapshot[f"{name}_r"] = rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            default_type = type(default)
            if name not in RANGES:
                allowed_types = (int, float) if default_type in (int, float) else (default_type,)
                if type(value) not in allowed_types or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if default_type is bool:
                allowed_types = (bool,)
            elif type(lower) is int and type(upper) is int:
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types:
                raise ValueError(f"{name} 的參數型別不符")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            self.params[name] = value

        self.h4_window = 2 * self.params["swing_span"] + 1
        self.last_h4_close_time = None
        self.h4_extremes = []
        self.swing_highs = ()
        self.swing_lows = ()

    def confirm_swings(self, ctx, h4, close_times):
        # [D2] 只計算新收盤根的價格，並檢查本次窗口中央的候選。
        first_new = 0
        if self.last_h4_close_time is not None:
            first_new = close_times.searchsorted(self.last_h4_close_time, side="right")
        bid_high = price_column(h4, "bid_high")[first_new:]
        ask_high = price_column(h4, "ask_high")[first_new:]
        bid_low = price_column(h4, "bid_low")[first_new:]
        ask_low = price_column(h4, "ask_low")[first_new:]

        # [D1] 同欄買賣價取平均，並保存比較用的取整價格。
        mid_high = (bid_high + ask_high) * 0.5
        mid_low = (bid_low + ask_low) * 0.5
        for high, low, ask, bid in zip(mid_high, mid_low, ask_high, bid_low):
            high_r = ctx.round_price(high) if math.isfinite(high) else None
            low_r = ctx.round_price(low) if math.isfinite(low) else None
            self.h4_extremes.append(BarExtremes(float(high), high_r, float(low), low_r,
                                               float(ask), float(bid)))
        self.h4_extremes = self.h4_extremes[-self.h4_window:]
        self.last_h4_close_time = close_times[-1]
        if len(self.h4_extremes) < self.h4_window:
            return False, False

        span = self.params["swing_span"]
        candidate = self.h4_extremes[span]
        neighbors = self.h4_extremes[:span] + self.h4_extremes[span + 1:]
        neighbor_highs = [bar.mid_high_r for bar in neighbors]
        neighbor_lows = [bar.mid_low_r for bar in neighbors]
        compare_high = candidate.mid_high_r is not None and None not in neighbor_highs
        compare_low = candidate.mid_low_r is not None and None not in neighbor_lows

        # [D2] 高低獨立確認，依候選收盤先後各保留最近兩點。
        if compare_high and candidate.mid_high_r > max(neighbor_highs):
            self.swing_highs = (*self.swing_highs, candidate)[-2:]
        if compare_low and candidate.mid_low_r < min(neighbor_lows):
            self.swing_lows = (*self.swing_lows, candidate)[-2:]
        return compare_high, compare_low

    def daily_filter(self, ctx, direction):
        # [F3] [F4] 最近已收盤日線的開收方向一致時，禁止同向入場。
        run_days = self.params["run_days"]
        daily = ctx.bars("D1", run_days)
        if len(daily) < run_days:
            return None
        # [D1]
        day_open = (price_column(daily, "bid_open") + price_column(daily, "ask_open")) * 0.5
        day_close = (price_column(daily, "bid_close") + price_column(daily, "ask_close")) * 0.5
        if not (np.isfinite(day_open).all() and np.isfinite(day_close).all()):
            return None
        day_open_r = np.array([ctx.round_price(price) for price in day_open])
        day_close_r = np.array([ctx.round_price(price) for price in day_close])
        if direction == "long" and (day_close_r > day_open_r).all():
            return None
        if direction == "short" and (day_close_r < day_open_r).all():
            return None
        return day_open, day_open_r, day_close, day_close_r

    def on_bar(self, ctx):
        # [E1] 結構轉向只以剛收盤的 H4 判定。
        if ctx.timeframe != "H4":
            return None
        h4 = ctx.bars("H4", self.h4_window)
        if h4.empty:
            return None
        close_times = h4["close_time"].to_numpy()
        signal_time = ctx.now
        if close_times[-1] != signal_time or close_times[-1] == self.last_h4_close_time:
            return None

        # [D3] 先保留前一根收盤時的結構，再確認當次候選。
        prior_highs, prior_lows = self.swing_highs, self.swing_lows
        compare_high, compare_low = self.confirm_swings(ctx, h4, close_times)
        # [E5] [S3] [X2] 持倉由引擎按固定的初始止損與止盈整筆出場。
        if ctx.position is not None:
            return None
        if len(prior_highs) < 2 or len(prior_lows) < 2:  # [D3]
            return None
        older_high, recent_high = prior_highs
        older_low, recent_low = prior_lows
        # [D3]
        downtrend = recent_high.mid_high_r < older_high.mid_high_r and recent_low.mid_low_r < older_low.mid_low_r
        uptrend = recent_high.mid_high_r > older_high.mid_high_r and recent_low.mid_low_r > older_low.mid_low_r
        if not (downtrend or uptrend):
            return None

        # [D1] [E2] [E3] 前後收盤使用同一條前一根已確認的比較線。
        bid_close = price_column(h4, "bid_close")[-2:]
        ask_close = price_column(h4, "ask_close")[-2:]
        close_prev, close_px = (bid_close + ask_close) * 0.5
        if not (math.isfinite(close_px) and math.isfinite(close_prev)):
            return None
        close_prev_r = ctx.round_price(close_prev)
        close_r = ctx.round_price(close_px)
        if downtrend and close_prev_r <= recent_high.mid_high_r < close_r:  # [E2]
            direction, side = "long", 1
            break_level, break_level_r = recent_high.mid_high, recent_high.mid_high_r
        elif uptrend and close_prev_r >= recent_low.mid_low_r > close_r:  # [E3]
            direction, side = "short", -1
            break_level, break_level_r = recent_low.mid_low, recent_low.mid_low_r
        else:
            return None

        # [F1] [F2] 以紐約當地鐘面時間判定可開倉的分鐘區間。
        ny_time = signal_time.tz_convert("America/New_York")
        ny_minute = ny_time.hour * MINUTES_PER_HOUR + ny_time.minute
        if not np.is_busday(np.datetime64(ny_time.date())):
            return None
        if not self.params["ny_start"] <= ny_minute < self.params["ny_end"]:
            return None
        daily_prices = self.daily_filter(ctx, direction)
        if daily_prices is None:
            return None

        # [S1] [S2] 止損以訊號當下已確認的反側極值及其交易側報價計算。
        if direction == "long":
            stop_anchor = self.swing_lows[-1].bid_low
            entry_reference = float(ask_close[-1])  # [X2]
        else:
            stop_anchor = self.swing_highs[-1].ask_high
            entry_reference = float(bid_close[-1])  # [X2]
        if not (math.isfinite(stop_anchor) and math.isfinite(entry_reference)):
            return None
        stop = stop_anchor - side * self.params["stop_buffer"] * EURUSD_POINT

        # [D1] [X2] 取整判斷價位方向，原值用於風險距離與送單。
        entry_reference_r = ctx.round_price(entry_reference)
        stop_r = ctx.round_price(stop)
        if direction == "long" and entry_reference_r <= stop_r:
            return None
        if direction == "short" and entry_reference_r >= stop_r:
            return None
        risk_distance = side * (entry_reference - stop)
        target = entry_reference + side * self.params["reward_risk"] * risk_distance  # [X1] [X2]
        if not math.isfinite(target):  # [E5]
            return None

        snapshot = {
            "ny_close_time": ny_time.isoformat(),
            "ny_minute": ny_minute,
            "ny_start": self.params["ny_start"],
            "ny_end": self.params["ny_end"],
            "stop_anchor": stop_anchor,
            "risk_distance": risk_distance,
            "target": target,
        }
        record_price(snapshot, "close", close_px, close_r)
        record_price(snapshot, "close_prev", close_prev, close_prev_r)
        record_price(snapshot, "break_level", break_level, break_level_r)
        record_price(snapshot, "break_level_prev", break_level, break_level_r)
        record_price(snapshot, "structure_high", recent_high.mid_high, recent_high.mid_high_r)
        record_price(snapshot, "structure_high_prev", older_high.mid_high, older_high.mid_high_r)
        record_price(snapshot, "structure_low", recent_low.mid_low, recent_low.mid_low_r)
        record_price(snapshot, "structure_low_prev", older_low.mid_low, older_low.mid_low_r)
        record_price(snapshot, "entry_reference", entry_reference, entry_reference_r)
        record_price(snapshot, "stop", stop, stop_r)
        day_open, day_open_r, day_close, day_close_r = daily_prices
        for index in range(self.params["run_days"]):
            label = f"d1_{index + 1}"
            record_price(snapshot, f"{label}_open", day_open[index], float(day_open_r[index]))
            record_price(snapshot, f"{label}_close", day_close[index], float(day_close_r[index]))
        for index, bar in enumerate(self.h4_extremes):
            offset = index - self.params["swing_span"]
            label = "swing_candidate" if offset == 0 else f"swing_neighbor_{offset:+d}"
            if compare_high:
                record_price(snapshot, f"{label}_high", bar.mid_high, bar.mid_high_r)
            if compare_low:
                record_price(snapshot, f"{label}_low", bar.mid_low, bar.mid_low_r)

        # [E4] 清掃可有可無，訊號當根送市價單。
        # [E5] [P1] 引擎於首根可用 M1 開盤執行，沿用平台基礎倉位乘以指定比例。
        return Open(direction, stop=stop, target=target, indicators=snapshot,
                    size_factor=self.params["size_factor"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
