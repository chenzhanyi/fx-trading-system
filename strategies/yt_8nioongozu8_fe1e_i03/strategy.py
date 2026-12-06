"""雙錨趨勢線第三次觸及與吞沒延續策略。"""
import numpy as np

from fx.backtest.strategy import CancelOrder, Open, PlaceOrder
from fx.indicators import atr_series


DEFAULTS = {
    "swing_bars": 2,
    "structure_bars": 120,
    "atr_period": 14,
    "touch_number": 3,
    "touch_atr": 0.2,
    "pierce_atr": 0.5,
    "engulf_bars": 2,
    "momentum_atr": 1.0,
    "stop_atr": 0.3,
    "wait_retest": False,
}
RANGES = {
    "swing_bars": (2, 2),
    "structure_bars": (60, 240),
    "atr_period": (14, 14),
    "touch_number": (3, 3),
    "touch_atr": (0.2, 0.2),
    "pierce_atr": (0.5, 0.5),
    "engulf_bars": (2, 2),
    "momentum_atr": (1.0, 1.0),
    "stop_atr": (0.3, 0.3),
    "wait_retest": (False, True),
}
TUNING_TIMEFRAMES = ("H1", "H4")  # [D1]

PRICE_FIELDS = ("open", "high", "low", "close")
OPEN_PX, HIGH, LOW, CLOSE = range(len(PRICE_FIELDS))
RAW, ROUNDED = range(2)
FVG_BARS = 2 + 1
DIRECTIONS = {1: "long", -1: "short"}


def quote(ctx, price):
    price = float(price)
    return price, ctx.round_price(price)


def snapshot_prices(**prices):
    values = {}
    for name, (raw, rounded) in prices.items():
        values[name] = float(raw)
        values[f"{name}_r"] = float(rounded)
    return values


def price_key(price):
    return price[ROUNDED], price[RAW]


class Swing:
    def __init__(self, index, price):
        self.index = index
        self.price = price


class Setup:
    def __init__(self, anchor_a, anchor_b, confirmation, structure_snapshot):
        self.anchor_a = anchor_a
        self.anchor_b = anchor_b
        self.confirmation = confirmation
        self.phase = "separation"
        self.pierce_index = None
        self.stop_base = None
        self.prior_high = None
        self.snapshot = structure_snapshot

    def trend(self, index, sign):
        # [D2] [D3] 錨點取影線原值，僅比較時取整。
        a, b = self.anchor_a, self.anchor_b
        a_price = a.price[RAW]
        return sign * (
            a_price + (b.price[RAW] - a_price) * (index - a.index) / (b.index - a.index)
        )


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if type(lower) is bool:
                if type(value) is not bool:
                    raise ValueError(f"{name} 必須是布林值")
            elif type(lower) is int:
                if type(value) is not int:
                    raise ValueError(f"{name} 必須是整數")
            elif type(value) not in (int, float):
                raise ValueError(f"{name} 必須是數值")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")

        self.params = values
        # [D1] 除了結構窗口，也保留最早擺點的左翼及前一根 ATR 的前收盤。
        self.lookback = max(
            values["structure_bars"] + values["swing_bars"], values["atr_period"] + 2 + 1
        )
        self.history = np.empty((self.lookback, len(PRICE_FIELDS), 2))
        self.index = -1
        self.last_close_time = None
        self.swing_lows = []
        self.swing_highs = []
        self.setups = {sign: None for sign in DIRECTIONS}

    def window(self, start, end, sign=1):
        bars = self.history[np.arange(start, end) % self.lookback]
        # [D1] 平台取整正負對稱，故取整價可連同 OHLC 原值反轉。
        if sign == -1:
            bars = -bars[:, (OPEN_PX, LOW, HIGH, CLOSE)]
        return bars

    def confirm_swings(self):
        # [D3] 僅檢查右翼剛收完的中心，然後淘汰中心已出窗口的擺點。
        wing = self.params["swing_bars"]
        first = self.index - self.params["structure_bars"] + 1
        for swings in (self.swing_lows, self.swing_highs):
            while swings and swings[0].index < first:
                swings.pop(0)
        if self.index < 2 * wing:
            return None, None

        bars = self.window(self.index - 2 * wing, self.index + 1)
        center = bars[wing]
        neighbors = np.concatenate((bars[:wing, :, ROUNDED], bars[wing + 1:, :, ROUNDED]))
        center_index = self.index - wing
        new_low, new_high = None, None
        if center[LOW, ROUNDED] < neighbors[:, LOW].min():
            new_low = Swing(center_index, tuple(center[LOW]))
            self.swing_lows.append(new_low)
        if center[HIGH, ROUNDED] > neighbors[:, HIGH].max():
            new_high = Swing(center_index, tuple(center[HIGH]))
            self.swing_highs.append(new_high)
        return new_low, new_high

    def find_setup(self, sign, lows, highs, new_low):
        # [D3] [D4] B 確認時，窗口內相鄰低點與 A 前的下降結構。
        if new_low is None or len(lows) < 2 + 1:
            return None
        prior_low, a, b = lows[-(2 + 1):]
        if not sign * a.price[ROUNDED] < min(sign * prior_low.price[ROUNDED], sign * b.price[ROUNDED]):
            return None
        earlier_high = None
        last_high = None
        w = None
        for high in reversed(highs):
            if a.index < high.index < b.index:
                w = high
            elif high.index < a.index:
                if last_high is not None:
                    earlier_high = high
                    break
                last_high = high
        if w is None or earlier_high is None:
            return None
        if not sign * last_high.price[ROUNDED] < sign * earlier_high.price[ROUNDED]:
            return None

        # [D4] A 至 W 的失衡候選共用一個反向累積最小值，查各區形成後的低點。
        span = self.window(a.index, w.index + 1, sign)
        if len(span) < FVG_BARS:
            return None
        closes = span[1:, CLOSE]
        best_close = closes[closes[:, ROUNDED].argmax()]
        if best_close[ROUNDED] <= sign * last_high.price[ROUNDED]:
            return None
        lower = span[:-2, HIGH]
        upper = span[2:, LOW]
        suffix_low = np.minimum.accumulate(span[::-1, LOW, ROUNDED])[::-1]
        unfilled = np.ones(len(lower), dtype=bool)
        unfilled[:-1] = suffix_low[FVG_BARS:] > lower[:-1, ROUNDED]
        gaps = np.flatnonzero(
            (upper[:, ROUNDED] > lower[:, ROUNDED])
            & unfilled
            & (sign * b.price[ROUNDED] <= lower[:, ROUNDED])
        )
        if len(gaps) == 0:
            return None

        gap = int(gaps[0])
        structure_snapshot = snapshot_prices(
            anchor_a=sign * np.asarray(a.price),
            anchor_b=sign * np.asarray(b.price),
            prior_swing_low=sign * np.asarray(prior_low.price),
            earlier_swing_high=sign * np.asarray(earlier_high.price),
            prior_swing_high=sign * np.asarray(last_high.price),
            structure_break_close=best_close,
            gap_lower=lower[gap],
            gap_upper=upper[gap],
        )
        later_lows = span[gap + FVG_BARS:, LOW]
        if len(later_lows):
            structure_snapshot.update(snapshot_prices(
                gap_later_low=later_lows[later_lows[:, ROUNDED].argmin()]
            ))
        return Setup(a, b, self.index, structure_snapshot)

    def on_bar(self, ctx):
        if ctx.timeframe not in TUNING_TIMEFRAMES:  # [D1]
            return None
        order = ctx.order  # [E8] 各方向先核對上一判定送出的掛單。
        for sign, direction in DIRECTIONS.items():
            setup = self.setups[sign]
            if setup is not None and setup.phase == "pending":
                if order is None or order.direction != direction:
                    self.setups[sign] = None

        # [D1] H1 與 H4 各自只讀自己的判定週期。
        bars = ctx.bars(ctx.timeframe, self.lookback)
        if len(bars) < self.lookback:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0 if self.last_close_time is None else close_times.searchsorted(
            self.last_close_time, side="right"
        )
        if first_new == len(bars):
            return None
        mids = np.column_stack([
            (bars[f"bid_{field}"].to_numpy()[first_new:]
             + bars[f"ask_{field}"].to_numpy()[first_new:]) / 2
            for field in PRICE_FIELDS
        ])
        for mid in mids:
            self.index += 1
            slot = self.history[self.index % self.lookback]
            slot[:, RAW] = mid
            slot[:, ROUNDED] = [ctx.round_price(float(price)) for price in mid]
            new_low, new_high = self.confirm_swings()
        self.last_close_time = close_times[-1]

        # [E1] [F1] [E8] 擺點確認根才可啟用，既有同向構形保留原錨。
        swings = {
            1: (self.swing_lows, self.swing_highs, new_low),
            -1: (self.swing_highs, self.swing_lows, new_high),
        }
        for sign, (lows, highs, new_swing) in swings.items():
            if self.setups[sign] is None:
                setup = self.find_setup(sign, lows, highs, new_swing)
                if setup is not None and self.params["wait_retest"]:
                    interval = self.window(setup.anchor_a.index + 1, self.index, sign)
                    setup.prior_high = tuple(max(interval[:, HIGH], key=price_key))  # [E6] [E7]
                self.setups[sign] = setup
        if all(setup is None for setup in self.setups.values()):
            return None

        # [D5] 給 ATR 的片段止於前一根。反轉方向不改變 TR。
        period = self.params["atr_period"]
        previous = self.window(self.index - period - 2, self.index)[:, :, RAW]
        atr_prev, atr_now = atr_series(
            previous[:, HIGH], previous[:, LOW], previous[:, CLOSE], period, method="sma"
        )[-2:]

        instruction = None
        for sign, direction in DIRECTIONS.items():
            setup = self.setups[sign]
            if setup is not None:
                result = self.advance_setup(
                    ctx, sign, direction, setup, swings[sign][1], float(atr_now), float(atr_prev), order
                )
                if result is not None:
                    instruction = result
        return instruction

    def advance_setup(self, ctx, sign, direction, setup, highs, atr_now, atr_prev, order):
        p = self.params
        prior, current = self.window(self.index - 1, self.index + 1, sign)
        open_px, high, low, close = current
        open_prev, high_prev, low_prev, close_prev = prior
        trend = quote(ctx, setup.trend(self.index, sign))
        trend_prev = quote(ctx, setup.trend(self.index - 1, sign))
        before_engulf = setup.phase not in ("breakout", "pending")

        # [D5] [E2] 波幅為零時跳過含該 ATR 的位置及尺寸判斷。
        momentum_pierce = False
        left_before_pierce = False
        too_deep = False
        touch_upper = None
        pierce_lower = None
        if before_engulf and atr_now > 0:
            touch_upper = quote(ctx, trend[RAW] + p["touch_atr"] * atr_now)
            pierce_lower = quote(ctx, trend[RAW] - p["pierce_atr"] * atr_now)
            away = low[ROUNDED] > touch_upper[ROUNDED]
            too_deep = low[ROUNDED] < pierce_lower[ROUNDED]
            if setup.phase == "separation" and away:
                setup.phase = "touch_wait"
                setup.snapshot.update(snapshot_prices(separation_low=low, separation_upper=touch_upper))
            elif setup.phase == "touch_wait" and not away:
                setup.phase = "touch"
                setup.snapshot.update(snapshot_prices(touch_low=low, touch_upper_at_start=touch_upper))
                setup.snapshot["touch_number"] = p["touch_number"]  # [E2]

            if setup.phase == "touch":
                left_before_pierce = away
                if not away and not too_deep and low[ROUNDED] < trend[ROUNDED]:
                    setup.phase = "engulf"
                    setup.pierce_index = self.index
                    setup.stop_base = tuple(low)  # [S1] [S2]
                    size_floor = quote(ctx, low[RAW] + p["momentum_atr"] * atr_now)
                    # [F3] 首次符合刺穿位置的收陰 K 線若尺寸達標，當根即失效。
                    momentum_pierce = (close[ROUNDED] < open_px[ROUNDED]
                                       and high[ROUNDED] >= size_floor[ROUNDED])
                    setup.snapshot.update(snapshot_prices(
                        pierce_low=low, pierce_trend=trend, pierce_floor=pierce_lower,
                        pierce_high=high, pierce_size_floor=size_floor,
                        pierce_open_px=open_px, pierce_close=close,
                    ))
        if p["wait_retest"] and setup.phase in ("separation", "touch_wait"):
            # [E6] [E7] 觸及起始根的高點不納入，累積值從該根起凍結。
            setup.prior_high = tuple(max(setup.prior_high, high, key=price_key))

        # [F2] [F3] 先判失效再接納吞沒或突破。延續檢查也用於已掛單構形。
        prev_size_floor = None
        continuation = False
        if self.index > setup.confirmation and atr_prev > 0:
            prev_size_floor = quote(ctx, low_prev[RAW] + p["momentum_atr"] * atr_prev)
            continuation = (
                close_prev[ROUNDED] < open_prev[ROUNDED]
                and close_prev[ROUNDED] < trend_prev[ROUNDED]
                and high_prev[ROUNDED] >= prev_size_floor[ROUNDED]
                and close[ROUNDED] < trend[ROUNDED]
                and close[ROUNDED] < close_prev[ROUNDED]
            )
        if too_deep or momentum_pierce or continuation or left_before_pierce:
            self.setups[sign] = None
            if setup.phase == "pending":
                return CancelOrder("F3 趨勢線跌破")  # [F3] [F4]
            return None

        if setup.phase == "engulf":
            # [E2] 刺穿本身不算在後續確認根內。
            elapsed = self.index - setup.pierce_index
            if elapsed == 0:
                return None
            setup.stop_base = tuple(min(setup.stop_base, low, key=price_key))  # [S2]
            engulf = (
                close_prev[ROUNDED] < open_prev[ROUNDED]
                and close[ROUNDED] > open_px[ROUNDED]
                and open_px[ROUNDED] <= close_prev[ROUNDED]
                and close[ROUNDED] >= open_prev[ROUNDED]
                and (open_px[ROUNDED] < close_prev[ROUNDED] or close[ROUNDED] > open_prev[ROUNDED])
                and close[ROUNDED] > trend[ROUNDED]
            )
            if not engulf or elapsed > p["engulf_bars"]:
                if elapsed >= p["engulf_bars"]:
                    self.setups[sign] = None
                return None
        elif setup.phase == "breakout":
            # [D5] [E6] [E7] [E8] 每根重新核對跨越。零 ATR 不消耗入場機會。
            level_r = setup.prior_high[ROUNDED]
            if not (close_prev[ROUNDED] <= level_r < close[ROUNDED] and atr_now > 0):
                return None
        else:
            return None

        snap = snapshot_prices(
            open_px=open_px, high=high, low=low, close=close, trend=trend,
            open_px_prev=open_prev, high_prev=high_prev, low_prev=low_prev,
            close_prev=close_prev, trend_prev=trend_prev,
            atr=quote(ctx, atr_now), atr_prev=quote(ctx, atr_prev),
        )
        snap["atr_method"] = "sma_prior_tr"
        for name, comparison in (("touch_upper", touch_upper), ("pierce_lower", pierce_lower),
                                 ("momentum_floor_prev", prev_size_floor)):
            if comparison is not None:
                snap.update(snapshot_prices(**{name: comparison}))

        # [E3] [E6] [E7] [E8] 回踩方案先確認吞沒，最早在後續突破根發單。
        if p["wait_retest"] and setup.phase == "engulf":
            if close[ROUNDED] > setup.prior_high[ROUNDED]:
                self.setups[sign] = None
            else:
                setup.phase = "breakout"
                setup.snapshot.update({f"engulf_{name}": value for name, value in snap.items()})
            return None

        # [E8] [F4] 單次入場機會在訊號根用完，掛單成功送出才繼續追蹤。
        self.setups[sign] = None
        if ctx.position is not None or order is not None or not atr_now > 0:  # [D5] [S2]
            return None
        reference = setup.prior_high if p["wait_retest"] else close

        # [X1] [X2] [F5] 價格用取整值排序。同價時中心（亦即確認）較晚者優先。
        target = min(
            (swing for swing in highs if sign * swing.price[ROUNDED] > reference[ROUNDED]),
            key=lambda swing: (sign * swing.price[ROUNDED], -swing.index),
            default=None,
        )
        if target is None:
            return None

        # [S1] [S2] [X2] 止損止盈隨入場指令提交原價，交由引擎觸發。
        stop_base = reference if p["wait_retest"] else setup.stop_base
        stop = quote(ctx, stop_base[RAW] - p["stop_atr"] * atr_now)
        target_price = sign * np.asarray(target.price)
        snap.update(setup.snapshot)
        snap.update(snapshot_prices(
            target_reference=reference, target=target_price, stop_base=stop_base, stop=stop
        ))
        snap["price_direction"] = direction
        size_factor = 1  # [P1]
        if p["wait_retest"]:
            # [E6] [E7] [E8] 按原價掛回撤單，不附到期條件。
            snap.update(snapshot_prices(retest_level=reference))
            instruction = PlaceOrder(
                "limit", direction, price=float(sign * reference[RAW]), stop=sign * stop[RAW],
                target=float(sign * target_price[RAW]), size_factor=size_factor, indicators=snap,
            )
            setup.phase = "pending"
            self.setups[sign] = setup
            return instruction
        # [E3] [E4] [E5] 市價成交時點由引擎處理。
        return Open(
            direction, stop=sign * stop[RAW], target=float(sign * target_price[RAW]),
            size_factor=size_factor, indicators=snap,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
