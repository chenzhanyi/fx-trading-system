"""五根 K 線分型突破與 ATR 振幅區間逆向策略，規則編號見就近註釋。"""

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "fractal_side": 2,
    "atr_period": 14,
    "atr_min": 1.0,
    "atr_max": 2.0,
    "stop_atr": 1.0,
    "reward_risk": 1.0,
    "position_fraction": 1.0,
}
RANGES = {'fractal_side': (2, 4), 'atr_period': (10, 20), 'atr_min': (0.8, 1.2), 'atr_max': (1.6, 2.4), 'stop_atr': (0.75, 1.25), 'reward_risk': (0.75, 1.5), 'position_fraction': (0.5, 1.0)}


class Strategy:
    title = "五根 K 線分型突破與 ATR 振幅區間逆向策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = p[name]
            bounds = RANGES.get(name)
            if isinstance(expected, bool):
                accepted_types = bool
            elif bounds is not None and all(isinstance(bound, int) for bound in bounds):
                accepted_types = int
            else:
                accepted_types = (int, float)

            if not isinstance(value, accepted_types) or (
                isinstance(value, bool) and accepted_types is not bool
            ):
                raise ValueError(f"{name} 的參數型別不符，收到 {value!r}")
            if bounds is not None:
                lower, upper = bounds
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須介於 {lower} 和 {upper}，收到 {value!r}")
            elif value != expected:
                raise ValueError(f"{name} 固定為 {expected}，收到 {value!r}")
            else:
                p[name] = expected

        self.params = p
        # [D7] 每個實例獨立初始化；狀態只由已交付的已收盤 K 線推進。
        self.last_close_time = None
        self.previous_close = None
        self.atr_count = 0
        self.atr_total = 0
        self.atr_value = None
        self.high_level = None
        self.low_level = None
        width = p["fractal_side"] * 2 + 1
        self.fractal_highs = np.zeros(width)
        self.fractal_lows = np.zeros(width)
        self.fractal_highs_r = np.zeros(width)
        self.fractal_lows_r = np.zeros(width)
        self.fractal_times = []
        # 僅供指令快照使用，這兩項不參與交易判斷。
        self.last_observation = None
        self.previous_observation = None

    def on_bar(self, ctx):
        p = self.params
        # [D1] 固定使用已收盤 H4；[D7] 首次窗口與所需數據表完全一致。
        need = max(p["atr_period"] + 1, p["fractal_side"] * 2 + 1)
        bars = ctx.bars("H4", need)
        if len(bars) == 0:
            return None
        # [D1] 先轉 NumPy，再以原始買賣價的算術平均計算中間價。
        highs = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        lows = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        closes = (bars["bid_close"].to_numpy() + bars["ask_close"].to_numpy()) / 2
        open_times = bars["open_time"].to_numpy()
        close_times = bars["close_time"].to_numpy()

        # [D7] 首次由最早一根重建；之後只處理上次收盤時間之後的新 K 線。
        start = 0
        if self.last_close_time is not None:
            start = int(np.searchsorted(close_times, self.last_close_time, side="right"))
        if start == len(close_times):
            return None
        broke_low = False
        broke_high = False
        for index in range(start, len(close_times)):
            broke_low, broke_high = self.advance_bar(
                ctx, open_times[index], close_times[index],
                float(highs[index]), float(lows[index]), float(closes[index]),
            )

        # [E5] 僅本次信號有效，且空倉與單一方向突破須同時成立。
        # [S3] 持倉中不改止損。
        # [X2] 固定止損、止盈的出場交由引擎處理。
        if ctx.position is not None or broke_low == broke_high:
            return None

        # [D5] 振幅與止損均用包含信號 K 線的當根 ATR。
        a = self.atr_value
        # [F2] 必須完成初始化，且 ATR 比較取整後嚴格大於零。
        if a is None:
            return None
        atr_r = ctx.round_price(a)
        if atr_r <= 0:
            return None
        high_px = float(highs[-1])
        low_px = float(lows[-1])
        close_px = float(closes[-1])
        # [D8] 全長包含影線與實體。
        # [F1] 三個原值各自取整後作嚴格區間比較。
        amplitude = high_px - low_px
        lower = p["atr_min"] * a
        upper = p["atr_max"] * a
        amplitude_r = ctx.round_price(amplitude)
        lower_r = ctx.round_price(lower)
        upper_r = ctx.round_price(upper)
        if not (amplitude_r > lower_r and amplitude_r < upper_r):
            return None

        if broke_low:
            # [E1] 首次跌破的合格信號逆向做多。
            direction = "long"
            # [S1] 止損在最低價外。
            stop = low_px - p["stop_atr"] * a
            # [X1] 固定價格風險報酬比。
            # [X2] 以原始信號中間收盤價為參考。
            risk_distance = close_px - stop
            target = close_px + p["reward_risk"] * risk_distance
        else:
            # [E2] 首次突破的合格信號逆向做空。
            direction = "short"
            # [S2] 止損在最高價外。
            stop = high_px + p["stop_atr"] * a
            # [X1] [X2] 一次算定止盈，之後固定持有。
            risk_distance = stop - close_px
            target = close_px - p["reward_risk"] * risk_distance

        # 快照只記錄：當前與前一根的原值、比較取整值及分型來源證據。
        snapshot = {}
        self.record_observation(ctx, snapshot, self.last_observation, "")
        self.record_observation(ctx, snapshot, self.previous_observation, "_prev")
        snapshot.update({
            "stop": stop, "stop_r": ctx.round_price(stop),
            "target": target, "target_r": ctx.round_price(target),
            "risk_distance": risk_distance, "risk_distance_r": ctx.round_price(risk_distance),
        })
        # [E6] 市價指令附帶初始固定止損與止盈。
        # [P1] 使用平台基礎倉位的指定比例。
        return Open(direction, stop=stop, target=target, indicators=snapshot,
                    size_factor=p["position_fraction"])

    def advance_bar(self, ctx, open_time, close_time, high_px, low_px, close_px):
        p = self.params
        side = p["fractal_side"]
        width = side * 2 + 1
        high_r = ctx.round_price(high_px)
        low_r = ctx.round_price(low_px)

        # [D4] 保存前次結束時的水平，先判斷首次突破，再確認本根的新分型。
        old_high = self.high_level
        old_low = self.low_level
        # [E3] 僅比較信號最低價與可用低點，取整相等時不成立。
        broke_low = old_low is not None and low_r < old_low["price_r"]
        # [E4] 僅比較信號最高價與可用高點，取整相等時不成立。
        broke_high = old_high is not None and high_r > old_high["price_r"]
        # [D4] 無論持倉、ATR 初始化、振幅或雙向衝突如何，首次突破立即消耗。
        if broke_low:
            self.low_level = None
        if broke_high:
            self.high_level = None

        # [D6] TR 的三個候選及 Wilder 遞推特別要求使用原值，不作比較取整。
        previous_close = self.previous_close
        tr = None
        high_gap = None
        low_gap = None
        if previous_close is not None:
            high_gap = abs(high_px - previous_close)
            low_gap = abs(low_px - previous_close)
            tr = max(high_px - low_px, high_gap, low_gap)
            if self.atr_value is None:
                self.atr_total += tr
                self.atr_count += 1
                if self.atr_count == p["atr_period"]:
                    self.atr_value = self.atr_total / p["atr_period"]
            else:
                self.atr_value = (
                    self.atr_value * (p["atr_period"] - 1) + tr
                ) / p["atr_period"]
        self.previous_close = close_px

        # [D2] [D3] 只推進固定五根窗口，本根只確認一個剛滿右側根數的中心。
        self.fractal_highs[:-1] = self.fractal_highs[1:]
        self.fractal_lows[:-1] = self.fractal_lows[1:]
        self.fractal_highs_r[:-1] = self.fractal_highs_r[1:]
        self.fractal_lows_r[:-1] = self.fractal_lows_r[1:]
        self.fractal_highs[-1] = high_px
        self.fractal_lows[-1] = low_px
        self.fractal_highs_r[-1] = high_r
        self.fractal_lows_r[-1] = low_r
        self.fractal_times.append(open_time)
        if len(self.fractal_times) > width:
            self.fractal_times.pop(0)
        confirmed_window = len(self.fractal_times) == width
        if confirmed_window:
            neighbors_high_r = np.concatenate((
                self.fractal_highs_r[:side], self.fractal_highs_r[side + 1:],
            ))
            neighbors_low_r = np.concatenate((
                self.fractal_lows_r[:side], self.fractal_lows_r[side + 1:],
            ))
            # [D2] 與每個相鄰值作嚴格比較；任一取整後相等均使該方向失敗。
            is_high = bool(np.all(self.fractal_highs_r[side] > neighbors_high_r))
            is_low = bool(np.all(self.fractal_lows_r[side] < neighbors_low_r))
            # [D3] 新分型以中心開盤時間識別，原始極值取代同方向舊水平。
            # [D4] 登記發生在本根突破判定之後，因此最早下一根才可參與突破。
            if is_high:
                self.high_level = {
                    "time": self.fractal_times[side],
                    "price": float(self.fractal_highs[side]),
                    "price_r": float(self.fractal_highs_r[side]),
                    "neighbors": np.concatenate((
                        self.fractal_highs[:side], self.fractal_highs[side + 1:],
                    )),
                }
            if is_low:
                self.low_level = {
                    "time": self.fractal_times[side],
                    "price": float(self.fractal_lows[side]),
                    "price_r": float(self.fractal_lows_r[side]),
                    "neighbors": np.concatenate((
                        self.fractal_lows[:side], self.fractal_lows[side + 1:],
                    )),
                }

        # 僅留最近兩根的審核材料，不從這些快照取得交易條件。
        a = self.atr_value
        self.previous_observation = self.last_observation
        self.last_observation = {
            "time": close_time,
            "values": {
                "high": high_px, "low": low_px, "close": close_px,
                "previous_close": previous_close,
                "amplitude": high_px - low_px, "high_gap": high_gap, "low_gap": low_gap,
                "tr": tr, "atr": a,
                "atr_lower": None if a is None else p["atr_min"] * a,
                "atr_upper": None if a is None else p["atr_max"] * a,
                "tracked_high": None if old_high is None else old_high["price"],
                "tracked_low": None if old_low is None else old_low["price"],
            },
            "broke_low": broke_low, "broke_high": broke_high,
            "high_level": old_high, "low_level": old_low,
            "fractal_highs": self.fractal_highs.copy() if confirmed_window else None,
            "fractal_lows": self.fractal_lows.copy() if confirmed_window else None,
            "fractal_center_time": self.fractal_times[side] if confirmed_window else None,
        }
        # [D7] 保存處理進度，只返回本根的突破結果供最後一根信號使用。
        self.last_close_time = close_time
        return broke_low, broke_high

    def record_series(self, ctx, snapshot, prefix, values, suffix):
        """只序列化核對數值，不參與判斷；鄰居依左側、右側的時間順序排列。"""
        if values is None:
            return
        for index, value in enumerate(values):
            key = f"{prefix}_{index}{suffix}"
            snapshot[key] = float(value)
            snapshot[f"{key}_r"] = ctx.round_price(value)

    def record_observation(self, ctx, snapshot, observation, suffix):
        """保留每個比較輸入的原值與平台取整值，包括前一根與分型證據。"""
        if observation is None:
            return
        for name, value in observation["values"].items():
            key = f"{name}{suffix}"
            snapshot[key] = value
            snapshot[f"{key}_r"] = None if value is None else ctx.round_price(value)
        snapshot[f"signal_time{suffix}"] = str(observation["time"])
        snapshot[f"broke_low{suffix}"] = observation["broke_low"]
        snapshot[f"broke_high{suffix}"] = observation["broke_high"]
        center_time = observation["fractal_center_time"]
        snapshot[f"fractal_center_time{suffix}"] = None if center_time is None else str(center_time)
        self.record_series(ctx, snapshot, "fractal_high", observation["fractal_highs"], suffix)
        self.record_series(ctx, snapshot, "fractal_low", observation["fractal_lows"], suffix)
        high_level = observation["high_level"]
        low_level = observation["low_level"]
        snapshot[f"tracked_high_time{suffix}"] = None if high_level is None else str(high_level["time"])
        snapshot[f"tracked_low_time{suffix}"] = None if low_level is None else str(low_level["time"])
        if high_level is not None:
            self.record_series(ctx, snapshot, "tracked_high_neighbor", high_level["neighbors"], suffix)
        if low_level is not None:
            self.record_series(ctx, snapshot, "tracked_low_neighbor", low_level["neighbors"], suffix)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
