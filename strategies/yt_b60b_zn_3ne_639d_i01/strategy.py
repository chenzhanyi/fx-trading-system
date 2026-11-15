"""黃金主擺動回撤激活突破；規則編號對應同目錄規則單。"""
from __future__ import annotations

from dataclasses import dataclass, field

from fx.backtest.strategy import Modify, PlaceOrder


DEFAULTS = {
    "left_bars": 12,
    "right_bars": 8,
    "arm_pct": 0.65,
    "stop_pct": 0.50,
    "reward_r": 6,
    "breakeven_r": 1,
    "size_factor": 1,
}
PERCENT = 100  # 百分數的單位換算，並非策略參數。


@dataclass
class Candidate:
    # [D2] 每方向只保留最新中心及其生命週期。
    direction: str
    center_time: object
    price: float
    reverse: float
    reverse_prev: float | None = None
    armed: bool = False
    invalid: bool = False
    submitted: bool = False
    snapshot: dict = field(default_factory=dict)


class Strategy:
    title = "黃金主擺動回撤激活突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            # 參數表全為固定數值；布林值不能充當數字。
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        # [D2] [D5] 狀態只由本次運行已看過的資料建立。
        self.last_h4 = None
        self.candidates = {"long": None, "short": None}
        self.fractal_prev = {}
        self.m1_prev = None
        self.order_center = None
        # [D4] [S2] 每筆持倉僅初始化一次風險及校準一次。
        self.position_key = None
        self.risk = None
        self.breakeven_done = False

    def record(self, snapshot, name, value, ctx):
        """快照只供核對，不用於條件判斷。"""
        snapshot[name] = value
        snapshot[name + "_r"] = None if value is None else ctx.round_price(value)

    def update_h4(self, ctx):
        # [D1] [D2] 只在新 H4 首次可見時確認本次到期中心。
        p = self.params
        need = p["left_bars"] + p["right_bars"] + 1
        bars = ctx.bars("H4", need)
        if len(bars) == 0:
            return
        stamp = bars["close_time"].iloc[-1]
        if stamp == self.last_h4:
            return
        self.last_h4 = stamp
        high = ((bars["bid_high"] + bars["ask_high"]) / 2).to_numpy()
        low = ((bars["bid_low"] + bars["ask_low"]) / 2).to_numpy()

        # [D3] 逐根更新中心之後已收盤 H4 的反向極值。
        for direction, candidate in self.candidates.items():
            if candidate is None or candidate.submitted or candidate.invalid:
                continue
            values = low if direction == "long" else high
            candidate.reverse = float(
                min(candidate.reverse, values[-1]) if direction == "long"
                else max(candidate.reverse, values[-1])
            )
        if len(bars) < need:
            return

        center = p["left_bars"]
        for direction, values in (("long", high), ("short", low)):
            # [D1] 與左右兩側極值比較，等價於嚴格超越每根；先取整。
            reduce = min if direction == "short" else max
            price = float(values[center])
            left = float(reduce(values[:center]))
            right = float(reduce(values[center + 1:]))
            rounded = ctx.round_price
            is_swing = (
                rounded(price) > rounded(left) and rounded(price) > rounded(right)
                if direction == "long" else
                rounded(price) < rounded(left) and rounded(price) < rounded(right)
            )
            snap = {}
            for name, value in (("swing", price), ("left_extreme", left),
                                ("right_extreme", right)):
                self.record(snap, name, value, ctx)
                self.record(snap, name + "_prev", self.fractal_prev.get(direction, {}).get(name), ctx)
            self.fractal_prev[direction] = {"swing": price, "left_extreme": left,
                                           "right_extreme": right}
            if not is_swing:
                continue
            # [D2] 不掃描更早中心；同方向新候選直接取代舊候選。
            reverse_values = low if direction == "long" else high
            reverse = float(min(reverse_values[center + 1:]) if direction == "long"
                            else max(reverse_values[center + 1:]))
            self.candidates[direction] = Candidate(
                direction=direction,
                center_time=bars["open_time"].iloc[center],
                price=price,
                reverse=reverse,
                snapshot=snap,
            )

    def update_candidates(self, ctx, current):
        # [D3] 先失效，後激活；已提交結構交由引擎管理，不取消掛單。
        for direction, candidate in self.candidates.items():
            if candidate is None or candidate.submitted or candidate.invalid:
                continue
            touch = current["high"] if direction == "long" else current["low"]
            price_r = ctx.round_price(candidate.price)
            touch_r = ctx.round_price(touch)
            if (touch_r >= price_r if direction == "long" else touch_r <= price_r):
                candidate.invalid = True
                continue
            sign = -1 if direction == "long" else 1
            threshold = candidate.price * (1 + sign * self.params["arm_pct"] / PERCENT)
            reverse_r = ctx.round_price(candidate.reverse)
            threshold_r = ctx.round_price(threshold)
            # [E1] [E2] 激活後保持激活，相等亦成立。
            reached = (reverse_r <= threshold_r if direction == "long"
                       else reverse_r >= threshold_r)
            candidate.armed = candidate.armed or reached
            self.record(candidate.snapshot, "reverse", candidate.reverse, ctx)
            self.record(candidate.snapshot, "reverse_prev", candidate.reverse_prev, ctx)
            self.record(candidate.snapshot, "arm_threshold", threshold, ctx)
            self.record(candidate.snapshot, "arm_threshold_prev", threshold, ctx)
            self.record(candidate.snapshot, "m1_touch", touch, ctx)
            previous = None if self.m1_prev is None else self.m1_prev[
                "high" if direction == "long" else "low"]
            self.record(candidate.snapshot, "m1_touch_prev", previous, ctx)

    def manage_position(self, ctx, current):
        # [D4] [S1] [S2] 實際成交價建立固定 R，首次可見才校準。
        pos = ctx.position
        key = (pos.entry_time, pos.direction, pos.entry_price)
        first = key != self.position_key
        if first:
            self.position_key = key
            self.risk = pos.entry_price * self.params["stop_pct"] / PERCENT
            self.breakeven_done = False
        entry = pos.entry_price
        sign = 1 if pos.direction == "long" else -1
        # [X1] 固定目標；無其他出場指令。
        target = entry + sign * self.params["reward_r"] * self.risk
        initial_stop = entry - sign * self.risk
        # [S3] 從只讀持倉確認保本改單成功；被拒則仍可在達標時再提交。
        if not first and pos.stop == entry:
            self.breakeven_done = True
        close = current["bid_close"] if sign == 1 else current["ask_close"]
        trigger = entry + sign * self.params["breakeven_r"] * self.risk
        reached = (ctx.round_price(close) >= ctx.round_price(trigger) if sign == 1
                   else ctx.round_price(close) <= ctx.round_price(trigger))
        if first:
            # [S2] 同次達保本門檻直接設入場價；完全相同不發改單。
            stop = entry if reached else initial_stop
            if pos.stop == stop and pos.target == target:
                if reached:
                    self.breakeven_done = True
                return None
            return Modify(stop=stop, target=target)
        # [S3] 每筆只成功推一次保本，保留現有 X1 止盈。
        if not self.breakeven_done and reached:
            if pos.stop == entry:
                self.breakeven_done = True
                return None
            return Modify(stop=entry)
        return None

    def on_bar(self, ctx):
        # [D5] 固定 M1 判定；先更新候選，再管理持倉或選單。
        if ctx.timeframe != "M1":
            raise ValueError("規則單的判定週期固定為 M1")
        bars = ctx.bars("M1", 1)
        if len(bars) == 0:
            return None
        row = bars.iloc[-1]
        current = {
            "high": float((row["bid_high"] + row["ask_high"]) / 2),
            "low": float((row["bid_low"] + row["ask_low"]) / 2),
            "bid_close": float(row["bid_close"]),
            "ask_close": float(row["ask_close"]),
        }
        for candidate in self.candidates.values():
            if candidate is not None:
                candidate.reverse_prev = candidate.reverse
        self.update_h4(ctx)
        self.update_candidates(ctx, current)
        self.m1_prev = current
        if ctx.position is not None:
            return self.manage_position(ctx, current)
        # [D4] [S2] 空倉後清理持倉管理狀態。
        self.position_key = None
        self.risk = None
        self.breakeven_done = False
        if ctx.order is None:
            self.order_center = None
        # [E3] 最近中心優先；同中心高點優先；掛單只能被更晚中心替換。
        eligible = [c for c in self.candidates.values()
                    if c is not None and c.armed and not c.invalid and not c.submitted
                    and (ctx.order is None or c.center_time > self.order_center)]
        if not eligible:
            return None
        candidate = max(eligible, key=lambda c: (c.center_time, c.direction == "long"))
        # [D5] [E3] 發出即消耗候選，包括日後拒單或被替換的情況。
        candidate.submitted = True
        self.order_center = candidate.center_time
        # [S2] [S1] [X1] 名義價格預附風險與目標，價格保留原值。
        sign = 1 if candidate.direction == "long" else -1
        risk = candidate.price * self.params["stop_pct"] / PERCENT
        stop = candidate.price - sign * risk
        target = candidate.price + sign * self.params["reward_r"] * risk
        snap = dict(candidate.snapshot)
        snap["center_time"] = candidate.center_time.isoformat()
        # [P1] 全部入場只用基礎倉位比例，不加倉、不分批。
        return PlaceOrder(kind="stop", direction=candidate.direction,
                          price=candidate.price, stop=stop, target=target,
                          size_factor=self.params["size_factor"], indicators=snap)
