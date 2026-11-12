"""H1 亞盤極值清掃與 ATR 輔助訂單塊；唯一依據為同目錄規則單。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import atr


DEFAULTS = {
    "asia_start": 0,
    "asia_end": 8,
    "pivot_span": 2,
    "structure_lookback": 48,
    "atr_period": 14,
    "atr_multiple": 1.5,
    "reward_ratio": 2.5,
}


class Strategy:
    title = "H1 亞盤極值清掃與 ATR 輔助訂單塊策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            if isinstance(value, bool) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
        self.wait = None                         # [D7] 空閒／等待；掛單及持倉由 ctx 提供
        self.last_bar = None

    @staticmethod
    def record(ctx, snap, name, value):
        """只記錄，不從快照取值參與判斷。"""
        snap[name] = float(value)
        snap[name + "_r"] = ctx.round_price(value)

    def record_bar(self, ctx, snap, prefix, bar, prev=None):
        for field in ("open", "high", "low", "close"):
            self.record(ctx, snap, prefix + field, bar[field])
            if prev is not None:
                self.record(ctx, snap, prefix + field + "_prev", prev[field])

    def region(self, ctx, mid):
        # [D1] 用 UTC 日曆決定本刻應有效的區間；缺任何一小時即無效。
        p = self.params
        now = ctx.now.tz_convert("UTC")
        hour = np.timedelta64(1, "h")
        day = np.timedelta64(1, "D")
        end = now.normalize() + p["asia_end"] * hour
        if now < end:
            end -= day
        start = end.normalize() + p["asia_start"] * hour
        expected = [start + i * hour
                    for i in range(p["asia_end"] - p["asia_start"])]
        if not all(time in mid.index for time in expected):
            return end, None
        session = mid.loc[expected]
        return end, {
            "start": end, "expiry": end + day,
            "high": float(session["high"].max()),
            "low": float(session["low"].min()),
        }

    def pivot(self, ctx, before, direction, snap):
        # [D2] 中心、左右翼均須在清掃前窗口內，從最近中心向前搜尋。
        p = self.params
        if len(before) < p["structure_lookback"]:
            return None
        window = before.iloc[-p["structure_lookback"]:]
        span = p["pivot_span"]
        field = "low" if direction == "short" else "high"
        r = ctx.round_price
        for i in reversed(range(span, len(window) - span)):
            center = window.iloc[i]
            prefix = f"pivot_{i}_"
            self.record_bar(ctx, snap, prefix, center, window.iloc[i - 1])
            value = center[field]
            strict = True
            for j in range(i - span, i + span + 1):
                if j == i:
                    continue
                neighbor = window.iloc[j]
                self.record(ctx, snap, prefix + f"neighbor_{j}_{field}", neighbor[field])
                if j > 0:
                    self.record(ctx, snap, prefix + f"neighbor_{j}_{field}_prev",
                                window.iloc[j - 1][field])
                if direction == "short":
                    strict = strict and r(value) < r(neighbor[field])
                else:
                    strict = strict and r(value) > r(neighbor[field])
            if strict:
                self.record(ctx, snap, "bos_level", value)
                snap["pivot_time"] = window.index[i].isoformat()
                return float(value)
        return None

    def gap(self, ctx, wait, snap):
        # [D3] 三根相鄰 H1；[D6] b >= s，c <= t，選 c 最晚的合格缺口。
        sequence = wait["sequence"]
        r = ctx.round_price
        for i in reversed(range(2, len(sequence))):
            a, b, c = sequence[i - 2:i + 1]
            prefix = f"fvg_{i}_"
            self.record_bar(ctx, snap, prefix + "a_", a)
            self.record_bar(ctx, snap, prefix + "b_", b, a)
            self.record_bar(ctx, snap, prefix + "c_", c, b)
            short = wait["direction"] == "short"
            gap = r(a["low"]) > r(c["high"]) if short else r(c["low"]) > r(a["high"])
            if not gap:
                continue
            # [D6] sequence[0] 為 s 前一根，故訂單塊搜尋由 1 開始。
            for j in reversed(range(1, i)):
                block = sequence[j]
                previous = sequence[j - 1]
                self.record_bar(ctx, snap, prefix + f"block_{j}_", block, previous)
                opposite = (r(block["close"]) > r(block["open"]) if short
                            else r(block["close"]) < r(block["open"]))
                if opposite:
                    snap["fvg_time"] = c["time"].isoformat()
                    snap["order_block_time"] = block["time"].isoformat()
                    return float(c["high"] if short else c["low"])
        return None

    def on_bar(self, ctx):
        # [F1] 全部數據僅取 H1 中間價，無日線偏見。
        p = self.params
        need = max(p["structure_lookback"] + 1, p["atr_period"] + 1,
                   p["asia_end"] - p["asia_start"] + 1)
        bars = ctx.bars("H1", need)
        if bars.empty:
            return None
        mid = bars[["bid_open", "bid_high", "bid_low", "bid_close"]].copy()
        mid.columns = ["open", "high", "low", "close"]
        for field in mid.columns:
            mid[field] = (bars["bid_" + field] + bars["ask_" + field]) / 2
        mid.index = bars["open_time"].dt.tz_convert("UTC")
        current_time = mid.index[-1]
        if self.last_bar is not None and current_time <= self.last_bar:  # [D7] 每根只判定一次
            return None
        self.last_bar = current_time
        current = mid.iloc[-1].to_dict()
        current["time"] = current_time
        previous = mid.iloc[-2].to_dict() if len(mid) >= 2 else None
        if previous is not None:
            previous["time"] = mid.index[-2]
        region_id, active = self.region(ctx, mid)                   # [D1]
        if self.wait is not None and self.wait["region_id"] != region_id:
            self.wait = None                                      # [D7] 新區間切換／缺資料均清等待
        if ctx.position is not None:
            self.wait = None
            return None                                           # [S2] [X2] 固定保護價，無時間退出
        if ctx.order is not None:
            self.wait = None                                      # [D7] 掛單期間不找新清掃
            if ctx.order.expire_at is not None and ctx.now >= ctx.order.expire_at:
                return CancelOrder("亞盤區間失效")                 # [D7]
            return None                                           # [E5] 不改單、不重掛
        if active is None:
            self.wait = None                                      # [D1] 不沿用失效區間
            return None
        r = ctx.round_price
        if self.wait is None:
            # [E1] [E2] 先清掃，且當根須在區間啟用後開盤。
            if current_time < active["start"] or previous is None:
                return None
            high, low, close = (r(current[f]) for f in ("high", "low", "close"))
            ah, al = r(active["high"]), r(active["low"])
            inside = al <= close <= ah
            short = high > ah and inside
            long = low < al and inside
            if short == long:
                return None
            direction = "short" if short else "long"
            snap = {}
            self.record_bar(ctx, snap, "sweep_", current, previous)
            self.record(ctx, snap, "asia_high", active["high"])
            self.record(ctx, snap, "asia_low", active["low"])
            # [D1] 同一鎖定區間的邊界在清掃前一根亦為相同數值。
            self.record(ctx, snap, "asia_high_prev", active["high"])
            self.record(ctx, snap, "asia_low_prev", active["low"])
            level = self.pivot(ctx, mid.iloc[:-1], direction, snap)  # [D2] 清掃前鎖定
            if level is None:
                return None
            self.wait = {"direction": direction, "level": level,
                         "region_id": region_id, "expiry": active["expiry"],
                         "sequence": [previous, current], "snapshot": snap}
            return None                                           # [E3] t 必須晚於 s

        wait = self.wait
        wait["sequence"].append(current)                           # [D6] 保存清掃後已見序列
        short = wait["direction"] == "short"
        broken = r(current["close"]) < r(wait["level"]) if short else r(current["close"]) > r(wait["level"])
        if not broken:
            return None                                           # [E3] 等待第一根嚴格收盤突破
        self.wait = None                                          # [D7] 首次 BOS 消耗此次清掃
        snap = dict(wait["snapshot"])
        self.record_bar(ctx, snap, "", current, previous)
        self.record(ctx, snap, "bos_level_prev", wait["level"])
        price = self.gap(ctx, wait, snap)                           # [E3] 無合格 FVG 亦結束
        if price is None:
            return None
        self.record(ctx, snap, "limit", price)
        if not (r(price) > r(current["close"]) if short else r(price) < r(current["close"])):
            return None                                           # [E5] 邊界須在回撤側
        # [D4] [D5] 最近 TR 算術平均；掛單時鎖定，取整後須大於零。
        a = atr(mid["high"].to_numpy(), mid["low"].to_numpy(),
                mid["close"].to_numpy(), p["atr_period"])
        if not math.isfinite(a) or r(a) <= 0:
            return None
        self.record(ctx, snap, "atr", a)
        a_prev = atr(mid["high"].to_numpy()[:-1], mid["low"].to_numpy()[:-1],
                     mid["close"].to_numpy()[:-1], p["atr_period"])
        if math.isfinite(a_prev):
            self.record(ctx, snap, "atr_prev", a_prev)
        distance = p["atr_multiple"] * a                            # [S1] [S2]
        sign = -1 if short else 1
        stop = price - sign * distance                             # [S2] 原值提交
        target = price + sign * p["reward_ratio"] * distance        # [X1] [X2]
        self.record(ctx, snap, "stop", stop)
        self.record(ctx, snap, "target", target)
        snap["sweep_time"] = wait["sequence"][1]["time"].isoformat()
        snap["bos_time"] = current_time.isoformat()
        # [E4] [E5] 限價單絕對到期；[P1] 不傳倉位比例，使用完整基礎倉位。
        return PlaceOrder(kind="limit", direction=wait["direction"], price=price,
                          stop=stop, target=target, expire_at=wait["expiry"], indicators=snap)
