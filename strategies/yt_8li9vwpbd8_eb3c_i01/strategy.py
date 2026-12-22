"""XAUUSD 雙週期 EMA 交叉與日內 VWAP 回踩。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import atr, ema


DEFAULTS = {
    "fast": 9,
    "slow": 21,
    "slope_bars": 1,
    "atr_period": 14,
    "body_ratio": 0.6,
    "touch_atr": 0.05,
    "stop_atr": 0.1,
    "first_r": 2.0,
    "final_r": 2.5,
    "close_fraction": 0.5,
}

RANGES = {
    "fast": (7, 12),
    "slow": (18, 26),
    "slope_bars": (1, 5),
    "atr_period": (10, 20),
    "body_ratio": (0.5, 0.8),
    "touch_atr": (0.0, 0.2),
    "stop_atr": (0.05, 0.3),
    "first_r": (1.5, 2.2),
    "final_r": (2.25, 3.0),
    "close_fraction": (0.3, 0.7),
}

PERIODS = ("fast", "slow", "slope_bars", "atr_period")
M5_HISTORY = 276  # [D2] [D3] 首次判定的窗口
NEW_YORK = "America/New_York"
DAY_BOUNDARY = 17  # [D1]
SESSION_START = 18  # [D1] [D3]
FRIDAY = 4  # [D1] weekday() 從週一的 0 開始
SATURDAY = 5
TYPICAL_PRICE_COUNT = 3  # [D3] 高、低、收


def numbers(frame, name):
    series = frame[name]
    values = series.to_numpy()
    if values.dtype.kind not in ("f", "i", "u"):
        return series.to_numpy(dtype=float, na_value=np.nan)
    return values


class EMA:
    """[D2] 連續 n 根的 SMA 起算，之後只推進新收盤價。"""

    def __init__(self, period):
        self.period = period
        self.alpha = 2 / (period + 1)
        self.prices = []
        self.value = math.nan
        self.previous = math.nan

    def update(self, price):
        self.previous = self.value
        if not math.isfinite(price):
            self.prices.clear()
            self.value = math.nan
        elif math.isfinite(self.value):
            self.value += self.alpha * (price - self.value)  # [D2]
        else:
            self.prices.append(price)
            if len(self.prices) == self.period:
                self.value = float(ema(np.asarray(self.prices), self.period)[-1])
                self.prices.clear()


def snapshot(ctx, current, previous):
    """只在記錄指令或交叉時產生，缺值不送入取整函數。"""
    result = {"ema_seed": "sma", "atr_method": "sma"}
    for suffix, values in (("", current), ("_prev", previous)):
        for key, value in values.items():
            name = key + suffix
            if math.isfinite(value):
                result[name] = float(value)
                result[name + "_r"] = ctx.round_price(value)
            else:
                result[name] = None
                result[name + "_r"] = None
    return result


class Strategy:
    title = "XAUUSD 雙週期 EMA 交叉與日內 VWAP 回踩"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = p[name]
            if isinstance(value, (bool, np.bool_)):
                raise ValueError(f"{name} 不接受布林值")
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError) as error:
                raise ValueError(f"{name} 必須是數值") from error
            if not lower <= value <= upper:
                raise ValueError(f"{name} 超出範圍 {lower}–{upper}")
            if name in PERIODS:
                if not value.is_integer():
                    raise ValueError(f"{name} 必須為整數根數")
                value = int(value)
            p[name] = value
        self.params = p
        self.last_m5 = None
        self.last_m15 = None
        self.fast = EMA(p["fast"])
        self.slow = EMA(p["slow"])
        self.fast_m15 = EMA(p["fast"])
        self.slow_m15 = EMA(p["slow"])
        self.day = None
        self.source = None
        self.day_valid = False
        self.weight = 0.0
        self.weighted_sum = 0.0
        self.vwaps = []
        self.atr_inputs = []
        self.bar = {}
        self.previous = {}
        self.waiting = 0  # [E4] 1 等多頭，-1 等空頭
        self.cross_snapshot = {}
        self.initial_stop = None
        self.risk = None
        self.first_target = None
        self.final_target = None
        self.partial_sent = False
        self.modify_sent = False
        self.previous_stop = None

    def update_m15(self, ctx):
        # [D1] [D2] 閘口包含與 M5 同時收盤的 M15。兩次 M5 之間至多新增一根。
        count = self.params["slow"] if self.last_m15 is None else 1
        bars = ctx.bars("M15", count)
        if not len(bars):
            return
        times = bars["close_time"].array
        if self.last_m15 is not None and times[-1] <= self.last_m15:
            return
        closes = (numbers(bars, "bid_close") + numbers(bars, "ask_close")) / 2
        for price in closes:
            self.fast_m15.update(float(price))
            self.slow_m15.update(float(price))
        self.last_m15 = times[-1]

    def update_vwap(self, start, source, volume, open_px, high, low, close):
        # [D1] 依紐約開盤時刻歸日。午夜後到 17 時前仍屬前一曆日開始的交易日。
        local = start.tz_convert(NEW_YORK)
        before_boundary = int(local.hour < DAY_BOUNDARY)
        day = local.toordinal() - before_boundary
        if day != self.day:
            self.day = day
            self.waiting = 0  # [E4]
            self.cross_snapshot = {}
            self.vwaps.clear()
            self.weight = 0.0
            self.weighted_sum = 0.0
            self.source = source
            # [D3] 只有從開市起可見的完整交易日才能累計。
            self.day_valid = (
                local.weekday() - before_boundary not in (FRIDAY, SATURDAY)
                and local.hour == SESSION_START and local.minute == 0
            )

        # [D3] 同日有一根失效就不再恢復。兩種來源的權重均保留原值。
        if self.day_valid:
            if (not isinstance(source, str) or not source.strip() or source == "mixed"
                    or source != self.source or not math.isfinite(volume) or volume < 0
                    or not all(math.isfinite(x) for x in (open_px, high, low, close))):
                self.day_valid = False
            elif volume > 0:
                typical = (high + low + close) / TYPICAL_PRICE_COUNT
                self.weight += volume
                self.weighted_sum += typical * volume
        vwap = self.weighted_sum / self.weight if self.day_valid and self.weight > 0 else math.nan
        # [D4] 先讀取同日相隔指定根數的值，再把本根加入。
        lag = self.params["slope_bars"]
        earlier = self.vwaps.pop(0) if len(self.vwaps) == lag else math.nan
        self.vwaps.append(vwap)
        return vwap, earlier

    def update_m5(self, bars):
        # [D1] [D2] [E4] 首次預載只更新指標，只有最後一根會進行交易判定。
        starts = bars["open_time"].array
        sources = bars["source"].to_numpy()
        volumes = numbers(bars, "volume")
        bid_close = numbers(bars, "bid_close")
        ask_close = numbers(bars, "ask_close")
        bid_high = numbers(bars, "bid_high")
        ask_low = numbers(bars, "ask_low")
        opens = (numbers(bars, "bid_open") + numbers(bars, "ask_open")) / 2
        highs = (bid_high + numbers(bars, "ask_high")) / 2
        lows = (numbers(bars, "bid_low") + ask_low) / 2
        closes = (bid_close + ask_close) / 2
        for i in range(len(bars)):
            open_px, high, low, close = map(float, (opens[i], highs[i], lows[i], closes[i]))
            self.fast.update(close)
            self.slow.update(close)
            vwap, earlier = self.update_vwap(
                starts[i], sources[i], float(volumes[i]), open_px, high, low, close
            )
            # [D5] 含前收及核對前一根 ATR 所需的資料，休市不重置。
            self.atr_inputs.append((high, low, close))
            if len(self.atr_inputs) > self.params["atr_period"] + 2:
                self.atr_inputs.pop(0)
            self.previous = self.bar
            self.bar = {
                "open_px": open_px, "high": high, "low": low, "close": close,
                "fast": self.fast.value, "slow": self.slow.value,
                "vwap": vwap, "vwap_lag": earlier,
                "bid_high": float(bid_high[i]), "ask_low": float(ask_low[i]),
                "bid_close": float(bid_close[i]), "ask_close": float(ask_close[i]),
            }

    def entry_snapshot(self, ctx, direction, ranges=None):
        current = dict(self.bar, fast_m15=self.fast_m15.value, slow_m15=self.slow_m15.value)
        previous = dict(self.previous, fast_m15=self.fast_m15.previous,
                        slow_m15=self.slow_m15.previous)
        if ranges is not None:
            for values, volatility in zip((current, previous), ranges):
                span = values["high"] - values["low"]
                width = self.params["touch_atr"] * volatility
                values.update(atr=volatility, span=span,
                              body=abs(values["close"] - values["open_px"]),
                              min_body=self.params["body_ratio"] * span,
                              width=width, touch_level=values["vwap"] + direction * width)
        result = snapshot(ctx, current, previous)
        result["vwap_source"] = self.source
        result["m5_close_time"] = self.last_m5.isoformat()
        result["m15_close_time"] = self.last_m15.isoformat()
        return result

    def entry(self, ctx):
        bar = self.bar
        r = ctx.round_price
        # [E4] [F4] 排列消失或 VWAP 無值時，原訊號立即失效。
        if not all(math.isfinite(bar[k]) for k in ("fast", "slow", "vwap")):
            self.waiting = 0
            self.cross_snapshot = {}
            return None
        fast, slow = r(bar["fast"]), r(bar["slow"])
        direction = 1 if fast > slow else -1 if fast < slow else 0
        if self.waiting and direction != self.waiting:
            self.waiting = 0
            self.cross_snapshot = {}
        if not direction:
            return None

        # [D7] 前一根允許相等，當根必須嚴格越過。
        crossed = False
        if math.isfinite(self.fast.previous) and math.isfinite(self.slow.previous):
            prev_fast, prev_slow = r(self.fast.previous), r(self.slow.previous)
            if direction == 1:
                crossed = prev_fast <= prev_slow  # [E1]
            else:
                crossed = prev_fast >= prev_slow  # [E3]
        if crossed:
            self.waiting = 0
            self.cross_snapshot = {}
        elif not self.waiting:  # [E4]
            return None

        # [F4] 等待中暫時未通過過濾，不消耗既有訊號。
        if not all(math.isfinite(x) for x in (
                self.fast_m15.value, self.slow_m15.value, bar["close"], bar["vwap_lag"])):
            return None
        trend_fast, trend_slow = r(self.fast_m15.value), r(self.slow_m15.value)
        vwap, earlier, close = r(bar["vwap"]), r(bar["vwap_lag"]), r(bar["close"])
        if direction == 1:
            if trend_fast <= trend_slow:  # [F1]
                return None
            if not (vwap > earlier and close > vwap):  # [F2] 此分支已有 M5 快線高於慢線
                return None
        elif not (trend_fast < trend_slow and vwap < earlier and close < vwap):  # [F3]
            return None
        if crossed:  # [E4] 交叉棒只登記，不確認。
            self.waiting = direction
            self.cross_snapshot = self.entry_snapshot(ctx, direction)
            return None

        # [D6] 實體、全幅和門檻均先從原價計算，再分別取整。
        span = bar["high"] - bar["low"]
        body = abs(bar["close"] - bar["open_px"])
        if r(span) <= r(0) or r(body) < r(self.params["body_ratio"] * span):
            return None
        open_px = r(bar["open_px"])
        if direction == 1 and close <= open_px:  # [E2]
            return None
        if direction == -1 and close >= open_px:  # [E3]
            return None
        # [D5] [F4] 交叉棒無需 ATR，確認棒才檢查簡單平均 ATR。
        high, low, prices = np.asarray(self.atr_inputs).T
        n = self.params["atr_period"]
        volatility = atr(high, low, prices, n)
        if not math.isfinite(volatility) or r(volatility) <= r(0):
            return None
        # [E5] 同棒觸帶並收回，收盤側已由方向過濾核對。
        width = self.params["touch_atr"] * volatility
        level = r(bar["vwap"] + direction * width)
        if direction == 1 and r(bar["low"]) > level:
            return None
        if direction == -1 and r(bar["high"]) < level:
            return None
        # [S1] 多單止損在線下，空單在線上。
        # [S2] 保留止損原值，不跟隨後續 VWAP。
        self.initial_stop = bar["vwap"] - direction * self.params["stop_atr"] * volatility
        prev_atr = atr(high[:-1], low[:-1], prices[:-1], n)
        info = self.entry_snapshot(ctx, direction, (volatility, prev_atr))
        info.update({"cross_" + k: v for k, v in self.cross_snapshot.items()})
        info["initial_stop"] = self.initial_stop
        info["initial_stop_r"] = r(self.initial_stop)
        self.waiting = 0  # [E4] 發單即消耗，拒單不恢復。
        self.cross_snapshot = {}
        # [P1] [X3] 完整基礎倉位，兩個目標均由策略管理。
        return Open("long" if direction == 1 else "short", stop=self.initial_stop,
                    target=None, size_factor=1, indicators=info)

    def manage(self, ctx):
        pos = ctx.position
        long_side = pos.direction == "long"
        direction = 1 if long_side else -1
        entry = pos.entry_price
        # [X3] 只在首次看見持倉時按實際成交價固定 R 與兩個目標。
        if self.risk is None:
            if self.initial_stop is None:
                self.initial_stop = pos.stop
            self.risk = abs(entry - self.initial_stop)
            # [X1] 兩目標按初始風險的倍數計價。
            self.first_target = entry + direction * self.params["first_r"] * self.risk
            self.final_target = entry + direction * self.params["final_r"] * self.risk

        r = ctx.round_price
        extreme_key = "bid_high" if long_side else "ask_low"
        close_key = "bid_close" if long_side else "ask_close"
        extreme = r(self.bar[extreme_key])
        prev_stop = self.previous_stop
        self.previous_stop = pos.stop

        def exit_snapshot():
            current = {extreme_key: self.bar[extreme_key], close_key: self.bar[close_key],
                       "entry": entry, "initial_stop": self.initial_stop, "stop": pos.stop,
                       "risk": self.risk, "first_target": self.first_target,
                       "final_target": self.final_target}
            previous = {k: self.previous[k] for k in (extreme_key, close_key) if k in self.previous}
            if prev_stop is not None:
                previous.update(entry=entry, stop=prev_stop, first_target=self.first_target,
                                final_target=self.final_target)
            return snapshot(ctx, current, previous)

        # [X4] 成交棒起，先看最終目標，兩目標同棒觸及也全平。
        if direction * extreme >= direction * r(self.final_target):
            return Close("觸及最終目標", indicators=exit_snapshot())
        if not self.partial_sent:
            if direction * extreme >= direction * r(self.first_target):
                self.partial_sent = True  # [X5] 不論分批是否獲接受，都只送一次。
                return Close("觸及第一目標", fraction=self.params["close_fraction"],
                             indicators=exit_snapshot())  # [X2]
            return None

        # [S4] 分批的下一棒才可推保本。未生效時每棒重新核對。
        if self.modify_sent and r(pos.stop) == r(entry):
            return None
        if direction * r(self.bar[close_key]) > direction * r(entry):
            self.modify_sent = True
            return Modify(stop=entry)  # [S3]
        return Close("未能推保本，市價結清", indicators=exit_snapshot())

    def on_bar(self, ctx):
        # [D1] [D2] M5 每根收盤調用一次，預載之後只讀新收盤棒。
        bars = ctx.bars("M5", M5_HISTORY if self.last_m5 is None else 1)
        if not len(bars):
            return None
        end = bars["close_time"].array[-1]
        if self.last_m5 is not None and end <= self.last_m5:
            return None
        self.last_m5 = end
        self.update_m15(ctx)
        self.update_m5(bars)

        # [D1] [E4] [X4] [X5] 持倉管理不受換日及入場過濾限制。
        if ctx.position is not None:
            self.waiting = 0
            self.cross_snapshot = {}
            return self.manage(ctx)
        if self.initial_stop is not None:  # [X4] 平倉或開倉被拒
            self.initial_stop = None
            self.risk = None
            self.first_target = None
            self.final_target = None
            self.partial_sent = False
            self.modify_sent = False
            self.previous_stop = None
        if end.tz_convert(NEW_YORK).hour == DAY_BOUNDARY:  # [D1] [F4]
            self.waiting = 0
            self.cross_snapshot = {}
            return None
        return self.entry(ctx)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
