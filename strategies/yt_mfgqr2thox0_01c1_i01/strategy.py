"""動能前側 MACD 順勢剝頭皮（EURUSD M1）。"""

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "fast": 12,
    "slow": 26,
    "signal": 9,
    "ema_short": 9,
    "ema_mid": 20,
    "max_pullbacks": 2,
    "pb_bars": 10,
    "move_lookback": 240,
    "sl_dist": 0.0012,
    "tp_dist": 0.0008,
}

RANGES = {
    "fast": (10, 14),
    "slow": (22, 30),
    "signal": (7, 11),
    "ema_short": (7, 11),
    "ema_mid": (16, 24),
    "max_pullbacks": (1, 2),
    "pb_bars": (5, 20),
    "move_lookback": (120, 480),
    "sl_dist": (0.0008, 0.0020),
    "tp_dist": (0.0004, 0.0012),
}

DISTANCE_DECIMALS = 2 + 2
SLOW_WINDOW_MULTIPLIER = 2 + 1
PRICE_EMA_PARAMS = ("fast", "slow", "ema_short", "ema_mid")
FAST, SLOW, SHORT, MID = range(len(PRICE_EMA_PARAMS))


def mid_prices(bars, field, count):
    bid = bars[f"bid_{field}"].to_numpy()[-count:]
    ask = bars[f"ask_{field}"].to_numpy()[-count:]
    return (bid + ask) / 2


def record_price_pair(snapshot, name, current, current_r, previous, previous_r):
    snapshot[name] = float(current)
    snapshot[f"{name}_r"] = current_r
    snapshot[f"{name}_prev"] = float(previous)
    snapshot[f"{name}_prev_r"] = previous_r


class Strategy:
    title = "動能前側 MACD 順勢剝頭皮"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須是數值")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間")
            if isinstance(lower, int):
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                value = float(value)
                if value != round(value, DISTANCE_DECIMALS):
                    raise ValueError(f"{name} 最多可有四位小數")
                values[name] = value
        self.params = values

        # [D1] 每個欄位是一個可能的窗口起點，沿用該起點的首值和逐根遞推順序。
        self.window = values["move_lookback"] + SLOW_WINDOW_MULTIPLIER * values["slow"] + values["signal"]
        self.price_alpha = np.array([2 / (values[name] + 1) for name in PRICE_EMA_PARAMS])[:, None]
        self.price_decay = 1 - self.price_alpha
        self.signal_alpha = 2 / (values["signal"] + 1)
        self.signal_decay = 1 - self.signal_alpha
        self.price_emas = np.zeros((len(PRICE_EMA_PARAMS), self.window))
        self.signal_emas = np.zeros(self.window)
        self.prev_ema_mid = 0.0
        self.prev_signal = 0.0
        self.last_close_time = None
        self.window_slot = 0
        self.pullback_slot = 0
        # [D2] [D4] 歷史矩陣第一軸是收盤 K 線，第二軸是 EMA 起點。
        self.macd_history = np.empty((self.window, self.window))
        self.hist_history = np.empty((self.window, self.window))
        self.pullback_history = np.empty((values["pb_bars"], self.window))
        self.front_offsets = np.arange(-values["move_lookback"], 1)
        self.pullback_offsets = np.arange(-values["pb_bars"], 0)

    def advance(self, close_px):
        # [D1] 加入一根已收盤 K 線，並用其收盤價替換已移出窗口的起點。
        slot = self.window_slot
        first = (slot + 1) % self.window
        self.prev_ema_mid = float(self.price_emas[MID, first])
        self.prev_signal = float(self.signal_emas[first])

        self.price_emas *= self.price_decay
        self.price_emas += self.price_alpha * close_px
        self.price_emas[:, slot] = close_px
        macd = self.macd_history[slot]
        np.subtract(self.price_emas[FAST], self.price_emas[SLOW], out=macd)
        self.signal_emas *= self.signal_decay
        self.signal_emas += self.signal_alpha * macd
        self.signal_emas[slot] = macd[slot]
        np.subtract(macd, self.signal_emas, out=self.hist_history[slot])

        self.pullback_history[self.pullback_slot] = self.price_emas[SHORT]
        self.pullback_slot = (self.pullback_slot + 1) % self.params["pb_bars"]
        self.window_slot = first

    def comparison_snapshot(self, round_price, close_px, close_r, prev_close, ema_mid, ema_mid_r):
        first = self.window_slot
        current = first - 1
        previous = first - 2
        snapshot = {
            "ema_seed": "first_value",
            "macd": float(self.macd_history[current, first]),
            "macd_prev": float(self.macd_history[previous, first]),
            "signal": float(self.signal_emas[first]),
            "signal_prev": self.prev_signal,
            "hist": float(self.hist_history[current, first]),
            "hist_prev": float(self.hist_history[previous, first]),
            "zero": 0,
        }
        record_price_pair(snapshot, "close", close_px, close_r, prev_close, round_price(prev_close))
        record_price_pair(snapshot, "ema_mid", ema_mid, ema_mid_r,
                          self.prev_ema_mid, round_price(self.prev_ema_mid))
        return snapshot

    def on_bar(self, ctx):
        # [D1] [X4] 每根 M1 收盤判定，窗口不足時不發指令。
        bars = ctx.bars("M1", self.window)
        if len(bars) < self.window:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        close_px = float((bid_close[-1] + ask_close[-1]) / 2)
        if self.last_close_time == times[-2]:
            self.advance(close_px)
        elif self.last_close_time != times[-1]:
            # 首次判定或窗口沒有重疊時，依序建立本窗口的狀態。
            start = 0
            if self.last_close_time is not None:
                seen = times.searchsorted(self.last_close_time)
                if seen < len(times) and times[seen] == self.last_close_time:
                    start = seen + 1
            for new_close in (bid_close[start:] + ask_close[start:]) / 2:
                self.advance(new_close)
        self.last_close_time = times[-1]

        first = self.window_slot
        current = first - 1
        hist = self.hist_history[current, first]
        pos = ctx.position
        if pos is None:
            if ctx.order is not None:
                return None
            hist_prev = self.hist_history[first - 2, first]
            # [D3] [E1] 柱順向且距離零軸擴大，兩個方向互斥。
            if hist > 0 and hist > hist_prev:
                direction, side = "long", 1
            elif hist < 0 and hist < hist_prev:
                direction, side = "short", -1
            else:
                return None
        else:
            direction = pos.direction
            side = 1 if direction == "long" else -1

        round_price = ctx.round_price
        close_r = round_price(close_px)
        ema_mid = float(self.price_emas[MID, first])
        ema_mid_r = round_price(ema_mid)
        prev_close = float((bid_close[-2] + ask_close[-2]) / 2)

        if pos is not None:
            # [S2] [X2] [X3] [X4] 任一出場條件成立便全平，由引擎排程成交。
            momentum_exit = side * hist <= 0
            price_exit = side * close_r < side * ema_mid_r
            if momentum_exit or price_exit:
                snapshot = self.comparison_snapshot(round_price, close_px, close_r, prev_close, ema_mid, ema_mid_r)
                snapshot.update(momentum_exit=bool(momentum_exit), price_exit=price_exit)
                reason = "MACD 柱反向" if momentum_exit else "收盤價位於均線 B 逆勢側"
                return Close(reason, indicators=snapshot)
            return None

        # [E4] 收盤價在均線 B 的順勢側。
        if not side * close_r > side * ema_mid_r:
            return None
        # [E3] 收盤價嚴格突破前一根的高點或低點。
        trigger_field = "high" if direction == "long" else "low"
        trigger = mid_prices(bars, trigger_field, 2)
        trigger_prev_r = round_price(float(trigger[-2]))
        if not side * close_r > side * trigger_prev_r:
            return None

        # [D2] [F1] 只接受最近一次順向零軸穿越之後仍在前側的信號。
        if not side * self.macd_history[current, first] > 0:
            return None
        front_rows = current + self.front_offsets
        front_macd = self.macd_history[front_rows, first]
        signed_macd = side * front_macd
        crossings = np.flatnonzero((signed_macd[:-1] <= 0) & (signed_macd[1:] > 0))
        if not crossings.size:
            return None
        front_start = crossings[-1] + 1
        front_hist = self.hist_history[front_rows[front_start:], first]
        signed_hist = side * front_hist
        pullbacks = int(np.count_nonzero((signed_hist[:-1] > 0) & (signed_hist[1:] <= 0)))
        if pullbacks > self.params["max_pullbacks"]:
            return None

        # [D4] [E2] 從最近一根往前找，觸及均線 A 即成立。
        touch_field = "low" if direction == "long" else "high"
        touch_prices = mid_prices(bars, touch_field, self.params["pb_bars"])
        touch_emas = self.pullback_history[self.pullback_slot + self.pullback_offsets, first]
        touch_checks = []
        for price, ema_short in zip(reversed(touch_prices), reversed(touch_emas)):
            price, ema_short = float(price), float(ema_short)
            price_r, ema_short_r = round_price(price), round_price(ema_short)
            touch_checks.append({"price": price, "price_r": price_r, "ema_short": ema_short,
                                 "ema_short_r": ema_short_r})
            if side * price_r <= side * ema_short_r:
                break
        else:
            return None

        snapshot = self.comparison_snapshot(round_price, close_px, close_r, prev_close, ema_mid, ema_mid_r)
        record_price_pair(snapshot, trigger_field, trigger[-1], round_price(float(trigger[-1])),
                          trigger[-2], trigger_prev_r)
        touch_current = touch_checks[0]
        if len(touch_checks) > 1:
            touch_prev_r = touch_checks[1]["price_r"]
            ema_short_prev_r = touch_checks[1]["ema_short_r"]
        else:
            touch_prev_r = round_price(float(touch_prices[-2]))
            ema_short_prev_r = round_price(float(touch_emas[-2]))
        record_price_pair(snapshot, touch_field, touch_current["price"], touch_current["price_r"],
                          touch_prices[-2], touch_prev_r)
        record_price_pair(snapshot, "ema_short", touch_current["ema_short"], touch_current["ema_short_r"],
                          touch_emas[-2], ema_short_prev_r)
        touch_match = touch_checks[-1]
        snapshot.update(
            front_macd=front_macd.tolist(),
            front_hist=front_hist.tolist(),
            front_start_bars_ago=len(front_hist) - 1,
            pullbacks=pullbacks,
            max_pullbacks=self.params["max_pullbacks"],
            touch_checks=touch_checks,
            touch_bars_ago=len(touch_checks) - 1,
            touch_price=touch_match["price"],
            touch_price_r=touch_match["price_r"],
            touch_ema_short=touch_match["ema_short"],
            touch_ema_short_r=touch_match["ema_short_r"],
        )

        # [S1] [X1] 以信號根的賣價／買價收盤為基準，直接加減報價價差。
        basis = float(ask_close[-1] if direction == "long" else bid_close[-1])
        stop = basis - side * self.params["sl_dist"]
        target = basis + side * self.params["tp_dist"]
        snapshot.update(protection_basis=basis, stop=stop, target=target)
        # [P1] 不傳 size_factor，沿用全部平台基礎倉位。
        return Open(direction, stop=stop, target=target, indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
