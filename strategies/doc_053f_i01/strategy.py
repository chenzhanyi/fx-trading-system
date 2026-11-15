"""日線孕線動能突破與均線出場；唯一依據為同目錄規則單。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, Close, PlaceOrder


DEFAULTS = {"ma_period": 20, "position_fraction": 1}


class Strategy:
    title = "日線孕線動能突破與均線出場"
    param_labels = {"ma_period": "日線 SMA 根數", "position_fraction": "基礎倉位比例"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"doc_053f_i01 沒有參數 {sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = default

        # [D1] 僅保存已見收盤價，以環形窗口增量維護 SMA。
        self.closes = []
        self.close_slot = 0
        self.close_sum = 0
        self.ma = None
        self.ma_prev = None
        self.last_close_time = None
        # [X5] 掛單使用建立時的母線，後續信號不覆寫。
        self.mother_high = None
        self.mother_low = None
        self.signal_close_time = None

    def chart_overlays(self):
        return [{"kind": "sma", "period": self.params["ma_period"],
                 "price": "mid", "label": "日線 SMA"}]  # [D1]

    def on_bar(self, ctx):
        period = self.params["ma_period"]
        need = max(period, 2)  # [F2]
        bars = ctx.bars("D1", need)  # [D1] [D2] 僅讀已收盤日線。
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy()
        if self.last_close_time is not None and times[-1] <= self.last_close_time:
            return None  # [D1] [X5] 每根日線收盤只處理一次。
        mid = {
            field: (bars[f"bid_{field}"].to_numpy()
                    + bars[f"ask_{field}"].to_numpy()) / 2
            for field in ("high", "low", "close")
        }
        new_indices = (np.arange(len(times)) if self.last_close_time is None
                       else np.flatnonzero(times > self.last_close_time))
        # [D1] 只推進這次新見的收盤；不重掃過去窗口。
        for index in new_indices:
            value = float(mid["close"][index])
            self.ma_prev = self.ma
            if len(self.closes) < period:
                self.closes.append(value)
                self.close_sum = math.fsum((self.close_sum, value))
            else:
                outgoing = self.closes[self.close_slot]
                self.closes[self.close_slot] = value
                self.close_slot = (self.close_slot + 1) % period
                self.close_sum = math.fsum((self.close_sum, -outgoing, value))
            self.ma = self.close_sum / period if len(self.closes) == period else None
        self.last_close_time = times[-1]

        r = ctx.round_price
        high = float(mid["high"][-1])
        low = float(mid["low"][-1])
        close = float(mid["close"][-1])
        high_r, low_r, close_r = r(high), r(low), r(close)

        order = ctx.order
        if order is not None:  # [F2] 不替換掛單，不接受新信號。
            # [X4] [X5] 從信號後第一根日線起，只檢查保存的原母線。
            if times[-1] > self.signal_close_time:
                if order.direction == "long" and low_r < r(self.mother_low):
                    return CancelOrder(reason="日線向下突破信號母線最低價")
                if order.direction == "short" and high_r > r(self.mother_high):
                    return CancelOrder(reason="日線向上突破信號母線最高價")
            return None  # [X5] 不設到期，不因 SMA 或新孕線撤單。

        if len(bars) < need or self.ma is None:
            return None  # [F2] 不足入場及 SMA 判定所需數據。

        high_prev = float(mid["high"][-2])
        low_prev = float(mid["low"][-2])
        close_prev = float(mid["close"][-2])
        high_prev_r, low_prev_r = r(high_prev), r(low_prev)
        ma_r = r(self.ma)

        # 核對快照只記錄；首次湊足窗口時，前根 SMA 尚未形成，記 None。
        snap = {
            "high": high, "high_r": high_r,
            "high_prev": high_prev, "high_prev_r": high_prev_r,
            "low": low, "low_r": low_r,
            "low_prev": low_prev, "low_prev_r": low_prev_r,
            "close": close, "close_r": close_r,
            "close_prev": close_prev, "close_prev_r": r(close_prev),
            "ma": self.ma, "ma_r": ma_r,
            "ma_prev": self.ma_prev,
            "ma_prev_r": None if self.ma_prev is None else r(self.ma_prev),
        }

        pos = ctx.position
        if pos is not None:  # [F2] 持倉時忽略新孕線。
            entry = float(pos.entry_price)
            entry_r = r(entry)  # [D3] 價格浮盈，不扣費用。
            snap.update(entry_price=entry, entry_price_r=entry_r)
            if pos.direction == "long" and close_r > entry_r and close_r < ma_r:
                return Close(reason="多單浮盈且日線收盤低於 SMA",
                             indicators=snap, fraction=1)  # [D3] [X2] [P1]
            if pos.direction == "short" and close_r < entry_r and close_r > ma_r:
                return Close(reason="空單浮盈且日線收盤高於 SMA",
                             indicators=snap, fraction=1)  # [D3] [X3] [P1]
            return None  # [S3] [X3] 不移動初始止損，仍由引擎逐根檢查。

        # [D2] [E3] 信號高點嚴格低於母線，低點嚴格高於母線。
        if not (high_r < high_prev_r and low_r > low_prev_r):
            return None
        if close_r > ma_r:  # [F1] 嚴格高於 SMA 才做多。
            direction, price, stop = "long", high, low  # [E1] [S1] 原值。
        elif close_r < ma_r:  # [F1] 嚴格低於 SMA 才做空。
            direction, price, stop = "short", low, high  # [E2] [S2] 原值。
        else:
            return None  # [F1] 取整後相等，兩方向均不允許。

        # [X5] 保存這張掛單的原母線與信號收盤時刻。
        self.mother_high = high_prev
        self.mother_low = low_prev
        self.signal_close_time = times[-1]
        # [E1] [E2] 收盤提交突破掛單；[X1] 無固定止盈。
        # [P1] 所有掛單均使用固定基礎倉位比例；[X5] 不設定有效期。
        return PlaceOrder(kind="stop", direction=direction, price=price,
                          stop=stop, target=None,
                          size_factor=self.params["position_fraction"], indicators=snap)
