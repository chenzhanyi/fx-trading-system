"""PD Array 折價／溢價空間過濾策略；僅實現同目錄規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "range_bars": 120,
    "swing_wing": 2,
    "equilibrium_fraction": 0.5,
    "stop_buffer_points": 1,
    "position_fraction": 1,
}

# [S2] 基本信息所定義的點價換算，並非可調參數。
POINT_SIZE = 0.0001


class Strategy:
    title = "PD Array 折價／溢價空間過濾策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 為固定參數，只接受 {default!r}")
            self.params[name] = default

        # [D5] 僅保存已見資料算出的掛單範圍身份及原始保護價。
        self.order_range_identity = None
        self.order_stop = None
        self.order_target = None
        self.previous_range = None

    def on_bar(self, ctx):
        p = self.params
        # [D2] 固定 M15 判定；窗口只由 ctx 提供的已收盤資料組成。
        if ctx.timeframe != "M15":
            raise ValueError("本策略的判定週期固定為 M15")
        bars = ctx.bars("M15", p["range_bars"])
        r = ctx.round_price
        previous_range = self.previous_range
        current_range = None
        identity = None

        # [D1] [D2] 以最新高低分形中心建立範圍，再延伸至當前極值。
        if len(bars) == p["range_bars"]:
            mid = {
                name: ((bars[f"bid_{name}"] + bars[f"ask_{name}"]) / 2).to_numpy()
                for name in ("high", "low", "close")
            }
            high, low = mid["high"], mid["low"]
            high_r = np.asarray([r(float(value)) for value in high])
            low_r = np.asarray([r(float(value)) for value in low])
            wing = p["swing_wing"]
            width = wing * 2 + 1
            high_windows = np.lib.stride_tricks.sliding_window_view(high_r, width)
            low_windows = np.lib.stride_tricks.sliding_window_view(low_r, width)
            high_centres = high_windows[:, wing]
            low_centres = low_windows[:, wing]
            # [D2] 與左右每根嚴格比較；取整後相等即排除。
            is_high = (
                np.all(high_centres[:, None] > high_windows[:, :wing], axis=1)
                & np.all(high_centres[:, None] > high_windows[:, wing + 1:], axis=1)
            )
            is_low = (
                np.all(low_centres[:, None] < low_windows[:, :wing], axis=1)
                & np.all(low_centres[:, None] < low_windows[:, wing + 1:], axis=1)
            )
            high_indices = np.flatnonzero(is_high) + wing
            low_indices = np.flatnonzero(is_low) + wing
            if high_indices.size and low_indices.size:
                hi = int(high_indices[-1])
                li = int(low_indices[-1])
                h = float(np.max(high[hi:]))
                l = float(np.min(low[li:]))
                hr, lr = r(h), r(l)
                if hr > lr:  # [D2] 取整後範圍必須有效。
                    # [D3] 平衡線先以原始 H、L 計算，僅比較時取整。
                    equilibrium = l + p["equilibrium_fraction"] * (h - l)
                    current_range = (h, l, equilibrium)
                    identity = (bars["open_time"].iloc[hi],
                                bars["open_time"].iloc[li], hr, lr)

        # [D5] 每次先更新範圍，包括持倉及等待掛單期間。
        self.previous_range = current_range
        if ctx.order is not None:
            if identity is None or identity != self.order_range_identity:
                self.order_range_identity = None
                self.order_stop = None
                self.order_target = None
                return CancelOrder(reason="範圍身份改變或失效")
            return None  # [D5] 保留原單，不替換、不另設期限。

        self.order_range_identity = None
        self.order_stop = None
        self.order_target = None
        if ctx.position is not None:
            # [D5] [S2] [X2] 不開新倉，不修改保護價，不分批或另行出場。
            return None
        if current_range is None:
            return None  # [D2] [D5] 無有效範圍，不評估新 FVG。

        h, l, equilibrium = current_range
        hr, lr, er = r(h), r(l), r(equilibrium)
        # [D4] 僅用當前 C 與前兩根的 A；B 不加方向或實體條件。
        a_index = -(2 + 1)
        a_high, a_low = float(high[a_index]), float(low[a_index])
        c_high, c_low = float(high[-1]), float(low[-1])
        close = float(mid["close"][-1])
        ahr, alr = r(a_high), r(a_low)
        chr_, clr, cr = r(c_high), r(c_low), r(close)

        # [D4] [E2] [E3] 嚴格缺口，並在當前收盤仍處於回踩外側時等待。
        if clr > ahr:
            direction = "long"
            zl, zh = a_high, c_low
            zlr, zhr = ahr, clr
            # [F1] [F2] 整個看漲區間在範圍內、嚴格低於平衡線。
            if not (zlr >= lr and zhr < er and cr > zhr):  # [E2]
                return None
            price = zh  # [E1] [E2] 近端回撤掛單，不追價。
            stop = l - p["stop_buffer_points"] * POINT_SIZE  # [S1] [S2]
            target = h  # [X1] [X2] 同範圍另一端，發單時固定。
        elif chr_ < alr:
            direction = "short"
            zl, zh = c_high, a_low
            zlr, zhr = chr_, alr
            # [F1] [F2] 整個看跌區間在範圍內、嚴格高於平衡線。
            if not (zhr <= hr and zlr > er and cr < zlr):  # [E3]
                return None
            price = zl  # [E1] [E3] 近端回撤掛單，不追價。
            stop = h + p["stop_buffer_points"] * POINT_SIZE  # [S1] [S2]
            target = l  # [X1] [X2]
        else:
            return None  # [D4] 取整後無嚴格缺口。

        # 判定快照只記錄，不回流至任何交易條件。包含完整分形比較輸入。
        snapshot = {}
        for name, values, rounded in (("high", high, high_r), ("low", low, low_r)):
            for index, (value, rounded_value) in enumerate(zip(values, rounded)):
                snapshot[f"{name}_window_{index}"] = float(value)
                snapshot[f"{name}_window_{index}_r"] = float(rounded_value)
        for name, values in mid.items():
            snapshot[name] = float(values[-1])
            snapshot[f"{name}_r"] = r(float(values[-1]))
            snapshot[f"{name}_prev"] = float(values[-2])
            snapshot[f"{name}_prev_r"] = r(float(values[-2]))
        for name, value in (("a_high", a_high), ("a_low", a_low),
                            ("H", h), ("L", l), ("equilibrium", equilibrium),
                            ("ZL", zl), ("ZH", zh), ("price", price),
                            ("stop", stop), ("target", target)):
            snapshot[name] = value
            snapshot[f"{name}_r"] = r(value)
        for index, name in enumerate(("H", "L", "equilibrium")):
            value = None if previous_range is None else previous_range[index]
            snapshot[f"{name}_prev"] = value
            snapshot[f"{name}_prev_r"] = None if value is None else r(value)
        snapshot["high_centre_time"] = str(identity[0])
        snapshot["low_centre_time"] = str(identity[1])

        # [D5] 保存該張掛單所屬的範圍及原始保護價。
        self.order_range_identity = identity
        self.order_stop = stop
        self.order_target = target
        # [E1] [E2] [E3] [P1] 回撤掛單，基礎倉位比例固定；無到期設定。
        return PlaceOrder(kind="limit", direction=direction, price=price,
                          stop=stop, target=target,
                          size_factor=p["position_fraction"], indicators=snapshot)
