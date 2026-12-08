"""PD Array 折價／溢價空間過濾；僅使用已收盤 M15。"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "range_bars": 120,
    "swing_wing": 2,
    "equilibrium_fraction": 0.5,
    "stop_buffer_points": 1,
    "position_fraction": 1.0,
}
RANGES = {'range_bars': (96, 192), 'swing_wing': (1, 4), 'stop_buffer_points': (1, 3), 'position_fraction': (0.5, 1.0)}
# [S2] 規則單指定的點與價格換算單位，並非可調參數。
POINT = float("0.0001")


@dataclass(frozen=True)
class Bar:
    index: int
    time: object
    high: float
    low: float
    close: float
    high_r: float
    low_r: float
    close_r: float


class Strategy:
    title = "PD Array 折價／溢價空間過濾策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        # [D2] [D3] [S2] [P1] 依參數表檢查型別與允許值。
        for name, default in DEFAULTS.items():
            value = params.get(name, default)
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 只接受布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 只接受數值")

            bounds = RANGES.get(name)
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = bounds
            if (isinstance(lower, int) and isinstance(upper, int)
                    and not isinstance(value, int)):
                raise ValueError(f"{name} 只接受整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            self.params[name] = value

        # [D2] 只保存已見資料及最新分形，不重掃歷史候選。
        self.index = -1
        self.last_time = None
        self.recent = []
        self.swing_high = None
        self.swing_low = None
        self.range_values = None
        self.previous_range = None
        # [D5] 發單當時的範圍身份。
        self.order_identity = None

    def advance(self, bar, ctx):
        """[D2] 每根新收盤只確認一個中心，窗口左端按索引淘汰。"""
        p = self.params
        wing = p["swing_wing"]
        width = wing * 2 + 1
        self.previous_range = self.range_values
        self.recent.append(bar)
        if len(self.recent) > width:
            del self.recent[0]

        # [D2] max/min 聚合保留原始極值，所有判定使用另存的取整值。
        if self.swing_high is not None:
            self.swing_high["extreme"] = float(np.maximum(
                self.swing_high["extreme"], bar.high))
        if self.swing_low is not None:
            self.swing_low["extreme"] = float(np.minimum(
                self.swing_low["extreme"], bar.low))

        if len(self.recent) == width:
            center = self.recent[wing]
            others = self.recent[:wing] + self.recent[wing + 1:]
            # [D2] 嚴格分形；同一中心可同時是高、低分形。
            if all(center.high_r > other.high_r for other in others):
                self.swing_high = {
                    "center": center,
                    "extreme": float(np.max([
                        row.high for row in self.recent[wing:]])),
                    "witnesses": tuple(self.recent),
                }
            if all(center.low_r < other.low_r for other in others):
                self.swing_low = {
                    "center": center,
                    "extreme": float(np.min([
                        row.low for row in self.recent[wing:]])),
                    "witnesses": tuple(self.recent),
                }

        # [D2] 中心的左側翼也必須完整位於當前 range_bars 窗口。
        first_center = bar.index - p["range_bars"] + 1 + wing
        if (self.swing_high is not None
                and self.swing_high["center"].index < first_center):
            self.swing_high = None
        if (self.swing_low is not None
                and self.swing_low["center"].index < first_center):
            self.swing_low = None

        self.range_values = None
        if (bar.index + 1 < p["range_bars"]
                or self.swing_high is None or self.swing_low is None):
            return
        # [D1] [D2] H/L 是最新兩類中心各自起算的延伸極值。
        high = self.swing_high["extreme"]
        low = self.swing_low["extreme"]
        high_r, low_r = ctx.round_price(high), ctx.round_price(low)
        if high_r <= low_r:
            return
        # [D3] 平衡線以原值計算，再取整供比較。
        equilibrium = low + p["equilibrium_fraction"] * (high - low)
        self.range_values = {
            "H": high, "H_r": high_r, "L": low, "L_r": low_r,
            "equilibrium": equilibrium,
            "equilibrium_r": ctx.round_price(equilibrium),
        }

    def snapshot(self, zone_low, zone_high, ctx):
        """記錄實際比較的原值與取整值；快照不參與交易判定。"""
        snap = dict(self.range_values)
        for name in ("H", "L", "equilibrium"):
            previous = self.previous_range
            snap[f"{name}_prev"] = None if previous is None else previous[name]
            snap[f"{name}_prev_r"] = (
                None if previous is None else previous[f"{name}_r"])
        for row, suffix in ((self.recent[-1], ""),
                            (self.recent[-2], "_prev"),
                            (self.recent[-(2 + 1)], "_a")):
            for name, value, value_r in (
                    ("high", row.high, row.high_r),
                    ("low", row.low, row.low_r),
                    ("close", row.close, row.close_r)):
                snap[f"{name}{suffix}"] = value
                snap[f"{name}{suffix}_r"] = value_r
        for name, value in (("ZL", zone_low), ("ZH", zone_high)):
            snap[name] = value
            snap[f"{name}_r"] = ctx.round_price(value)
        # [D2] 保存所選分形的整個確認鄰域，便於核對嚴格比較。
        for name, swing in (("swing_high", self.swing_high),
                            ("swing_low", self.swing_low)):
            snap[f"{name}_time"] = str(swing["center"].time)
            for offset, row in enumerate(swing["witnesses"]):
                key = f"{name}_wing_{offset}"
                if name == "swing_high":
                    snap[key] = row.high
                    snap[f"{key}_r"] = row.high_r
                else:
                    snap[key] = row.low
                    snap[f"{key}_r"] = row.low_r
        return snap

    def on_bar(self, ctx):
        # [D2] 固定 M15，不宣告可切換判定週期。
        bars = ctx.bars("M15", self.params["range_bars"])
        times = bars["close_time"].to_numpy()
        start = (0 if self.last_time is None else
                 int(np.searchsorted(times, self.last_time, side="right")))
        if start == len(times):
            return None
        # [D2] 先轉 NumPy，只逐根處理尚未見過的已收盤資料。
        mid = {
            field: (bars[f"bid_{field}"].to_numpy()
                    + bars[f"ask_{field}"].to_numpy()) / 2
            for field in ("high", "low", "close")
        }
        for offset in range(start, len(times)):
            self.index += 1
            high, low, close = (float(mid[field][offset])
                                for field in ("high", "low", "close"))
            row = Bar(self.index, times[offset], high, low, close,
                      ctx.round_price(high), ctx.round_price(low),
                      ctx.round_price(close))
            self.advance(row, ctx)
            self.last_time = times[offset]

        # [D5] [S2] [X2] 持倉時只更新範圍，不改保護價、不另行出場。
        if ctx.position is not None:
            self.order_identity = None
            return None
        values = self.range_values
        identity = None
        if values is not None:
            identity = (self.swing_high["center"].time,
                        self.swing_low["center"].time,
                        values["H_r"], values["L_r"])
        # [D5] 有單時只能保留或撤銷；撤銷當次不再評估 FVG。
        if ctx.order is not None:
            if identity is None or identity != self.order_identity:
                self.order_identity = None
                return CancelOrder(reason="波段範圍身份改變或失效")
            return None
        self.order_identity = None
        # [D2] [D5] 不足窗口或範圍無效不產生信號。
        if len(bars) < self.params["range_bars"] or values is None:
            return None

        a, c = self.recent[-(2 + 1)], self.recent[-1]
        # [D4] 僅當前 C 與 A 的嚴格缺口，不要求 B 的方向。
        if c.low_r > a.high_r:
            direction = "long"
            zone_low, zone_high = a.high, c.low
            # [E2] [F1] [F2] 整區間折價，且收盤仍在近端上方。
            if not (a.high_r >= values["L_r"]
                    and c.low_r < values["equilibrium_r"]
                    and c.close_r > c.low_r):
                return None
            price = zone_high
            # [S1] [S2] [X1] [X2] 發單時鎖定未取整的保護價。
            stop = values["L"] - self.params["stop_buffer_points"] * POINT
            target = values["H"]
        elif c.high_r < a.low_r:
            direction = "short"
            zone_low, zone_high = c.high, a.low
            # [E3] [F1] [F2] 整區間溢價，且收盤仍在近端下方。
            if not (a.low_r <= values["H_r"]
                    and c.high_r > values["equilibrium_r"]
                    and c.close_r < c.high_r):
                return None
            price = zone_low
            # [S1] [S2] [X1] [X2]
            stop = values["H"] + self.params["stop_buffer_points"] * POINT
            target = values["L"]
        else:
            return None

        self.order_identity = identity
        snap = self.snapshot(zone_low, zone_high, ctx)
        snap.update({"entry": price, "entry_r": ctx.round_price(price),
                     "stop": stop, "stop_r": ctx.round_price(stop),
                     "target": target, "target_r": ctx.round_price(target)})
        # [E1] [E2] [E3] 回撤掛單等待觸及，不直接市價追入。
        # [D5] 不設到期時間，不保留或替換歷史 FVG。
        # [P1] 基礎倉位的固定比例，不加倉、不按訊號縮放。
        return PlaceOrder(kind="limit", direction=direction, price=price,
                          stop=stop, target=target,
                          size_factor=self.params["position_fraction"],
                          indicators=snap)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
