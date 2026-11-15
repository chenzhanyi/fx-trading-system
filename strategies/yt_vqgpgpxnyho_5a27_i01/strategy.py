"""H4 雙重結構突破、清掃與供需區回撤；規則單為唯一交易依據。"""
from __future__ import annotations

import math

from fx.backtest.strategy import CancelOrder, Modify, PlaceOrder


DEFAULTS = {
    "pivot_span": 1,
    "bos_count": 2,
    "fib_level": 0.5,
    "liquidity_count": 3,
    "macro_liquidity_count": 3,
    "stop_buffer": 1,
    "price_per_point": 0.0001,
    "reward_multiple": 2,
    "risk_percent": 2,
    "position_factor": 1,
    "h4_history": 1200,
    "daily_history": 1500,
}


def snapshot(r, values):
    """快照只記錄；每一個價格都同時留下原值與規整值。"""
    out = {}
    for name, value in values.items():
        if value is not None:
            out[name] = float(value)
            out[name + "_r"] = r(value)
    return out


class Structure:
    """[D1] 增量結構，不隨 ctx 回看窗口移動而重建。"""

    def __init__(self, params):
        self.params = params
        self.bars = []
        self.highs = []
        self.lows = []
        self.direction = None
        self.count = 0
        self.first = None
        self.background = None

    def reset_count(self):
        # [D3] [D4] 已完成組、失效機會與持倉不留下可重用計數。
        self.direction = None
        self.count = 0
        self.first = None

    def step(self, bar, r):
        # [D3] 先用本根開始前的已確認分型判突破，再確認新分型。
        hi = self.highs[-1] if self.highs else None
        lo = self.lows[-1] if self.lows else None
        up = hi is not None and not hi["broken"] and r(bar["close"]) > r(hi["price"])
        down = lo is not None and not lo["broken"] and r(bar["close"]) < r(lo["price"])
        bos = None
        group = None
        if up and down:
            self.reset_count()
        elif up or down:
            direction, pivot = ("long", hi) if up else ("short", lo)
            pivot["broken"] = True
            bos = {"direction": direction, "pivot": pivot, "bar": bar}
            if self.direction != direction:
                self.reset_count()
                self.direction = direction
            if self.count == 0:
                self.first = bos
            self.count += 1
            if self.count == self.params["bos_count"]:
                group = (self.first, bos)
                self.reset_count()
        self.bars.append(bar)
        # [D2] 固定跨度、嚴格比較；同中心允許同時確認高低分型。
        span = self.params["pivot_span"]
        width = span * 2 + 1
        if len(self.bars) >= width:
            center_index = len(self.bars) - span - 1
            center = self.bars[center_index]
            neighbors = self.bars[center_index - span:center_index] + self.bars[center_index + 1:]
            for field, pivots, is_high in (("high", self.highs, True), ("low", self.lows, False)):
                price = r(center[field])
                valid = all(price > r(b[field]) if is_high else price < r(b[field]) for b in neighbors)
                if valid:
                    pivots.append({"price": center[field], "index": center_index,
                                   "time": center["open_time"], "confirmed": bar["close_time"],
                                   "bar": center, "broken": False})
        return bos, group

    def interval(self, group, r):
        # [D4] [D8] 起點必須在第一次突破參考中心之前，且首次 BOS 前已確認。
        first, last = group
        direction = first["direction"]
        opposite = self.lows if direction == "long" else self.highs
        starts = [p for p in opposite if p["time"] < first["pivot"]["time"]
                  and p["confirmed"] < first["bar"]["close_time"]]
        if not starts:
            return None
        start = starts[-1]
        segment = self.bars[start["index"]:]
        extreme = "high" if direction == "long" else "low"
        best = max(r(b[extreme]) for b in segment) if direction == "long" else min(r(b[extreme]) for b in segment)
        # [D4] 相同的規整極值選最後一根。
        end = next(b for b in reversed(segment) if r(b[extreme]) == best)
        if end["open_time"] <= start["time"]:
            return None
        h = end["high"] if direction == "long" else start["price"]
        l = start["price"] if direction == "long" else end["low"]
        if r(h) <= r(l):
            return None
        if direction == "long" and any(r(b["low"]) < r(l) for b in segment):
            return None
        if direction == "short" and any(r(b["high"]) > r(h) for b in segment):
            return None
        return {"direction": direction, "start": start, "end": end, "h": h, "l": l,
                "middle": l + self.params["fib_level"] * (h - l),
                "created": last["bar"]["close_time"], "group": group}


class Strategy:
    title = "H4 雙重結構突破、清掃與供需區回撤掛單"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為固定數值 {default}")
            if not math.isfinite(value) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = default
        # [D1] 三個週期各自保留已見歷史、分型及消耗狀態。
        self.h4 = Structure(self.params)
        self.daily = Structure(self.params)
        self.weekly = Structure(self.params)
        self.initialized = False
        self.last_h4 = None
        self.last_daily = None
        self.week = None
        self.first_week = True
        self.candidate = None
        self.sent = False
        self.entry_time = None
        self.break_even_done = False
        self.closed_count = 0
        self.audit = {}
        self.background_values = {}
        self.background_previous = {}

    def records(self, frame, now):
        # [D1] 中間價；時間用資料欄位，不以整數索引當時間。
        fields = ("open", "high", "low", "close")
        mid = {f: ((frame["bid_" + f] + frame["ask_" + f]) / 2).to_numpy() for f in fields}
        records = []
        for i in range(len(frame)):
            close_time = frame["close_time"].iloc[i]
            if close_time <= now:
                bar = {f: float(mid[f][i]) for f in fields}
                bar.update(open_time=frame["open_time"].iloc[i], close_time=close_time)
                records.append(bar)
        return records

    def publish_week(self, now, r):
        # [D8] 週末邊界已過，且所有已納入 D1 已收盤，才能發布。
        if self.week is None or now <= self.week["boundary"]:
            return
        if self.first_week:
            self.first_week = False
        else:
            bar = self.week["bar"].copy()
            bar["close_time"] = self.week["boundary"] + self.week["boundary"].resolution
            _, group = self.weekly.step(bar, r)
            if group is not None:
                self.weekly.background = self.weekly.interval(group, r)
        self.week = None

    def process_daily(self, bar, r):
        # [D8] UTC 週一日曆週；不補造缺失日線。
        period = bar["open_time"].tz_convert("UTC").tz_localize(None).to_period("W-SUN")
        start = period.start_time.tz_localize("UTC")
        boundary = period.end_time.tz_localize("UTC")
        if self.week is not None and self.week["start"] != start:
            self.publish_week(bar["close_time"], r)
        if self.week is None:
            aggregate = bar.copy()
            aggregate["open_time"] = start
            self.week = {"start": start, "boundary": boundary, "bar": aggregate}
        else:
            aggregate = self.week["bar"]
            aggregate["high"] = max((aggregate["high"], bar["high"]), key=r)
            aggregate["low"] = min((aggregate["low"], bar["low"]), key=r)
            aggregate["close"] = bar["close"]
            aggregate["close_time"] = bar["close_time"]
        _, group = self.daily.step(bar, r)
        if group is not None:
            self.daily.background = self.daily.interval(group, r)
        self.last_daily = bar["close_time"]
        self.publish_week(bar["close_time"], r)

    def allowed(self, r):
        # [D9] 已發布背景優先同向，其次週中線位置，最後未清掃階梯分型。
        daily, weekly = self.daily.background, self.weekly.background
        self.background_previous = self.background_values
        self.background_values = {}
        for tf, structure in (("daily", self.daily), ("weekly", self.weekly)):
            if structure.background is not None:
                for name in ("h", "l", "middle"):
                    self.background_values[tf + "_" + name] = structure.background[name]
            if structure.bars:
                self.background_values[tf + "_close"] = structure.bars[-1]["close"]
        if daily is None or weekly is None:
            return None
        if daily["direction"] == weekly["direction"]:
            return daily["direction"]
        close = self.daily.bars[-1]["close"]
        if daily["direction"] == "long" and r(close) <= r(weekly["middle"]):
            return "long"
        if daily["direction"] == "short" and r(close) >= r(weekly["middle"]):
            return "short"
        short = weekly["direction"] == "short"
        pivots = self.daily.lows if short else self.daily.highs
        count = self.params["macro_liquidity_count"]
        if len(pivots) < count:
            return None
        pivots = pivots[-count:]
        values = [r(p["price"]) for p in pivots]
        if not all(a < b if short else a > b for a, b in zip(values, values[1:])):
            return None
        for pivot in pivots:
            later = (b for b in self.daily.bars if b["close_time"] > pivot["confirmed"])
            if any(r(b["low"]) < r(pivot["price"]) if short else r(b["high"]) > r(pivot["price"])
                   for b in later):
                return None
        return weekly["direction"]

    def drop_candidate(self):
        # [D4] [E3] 放棄、撤單、拒單、成交均消耗本候選，不重掛。
        self.candidate = None
        self.sent = False
        self.h4.reset_count()

    def make_candidate(self, group, r):
        # [D4] 無候選、掛單或持倉時才由新 Double BOS 建立固定脈衝。
        candidate = self.h4.interval(group, r)
        if candidate is None:
            self.drop_candidate()
            return
        short = candidate["direction"] == "short"
        pivots = self.h4.highs if short else self.h4.lows
        # [D5] 起終點間、已確認、反色分型；由新至舊固定最多指定個數。
        liquidity = []
        for pivot in reversed(pivots):
            b = pivot["bar"]
            opposite_color = r(b["close"]) > r(b["open"]) if short else r(b["close"]) < r(b["open"])
            if (candidate["start"]["time"] < pivot["time"] < candidate["end"]["open_time"]
                    and pivot["confirmed"] <= candidate["created"] and opposite_color):
                liquidity.append(pivot)
                if len(liquidity) == self.params["liquidity_count"]:
                    break
        if not liquidity:
            self.drop_candidate()
            return
        candidate.update(liquidity=liquidity, reached=False, sweep=None, lock=None, target=None)
        self.candidate = candidate
        self.audit = {}

    def remember_bar(self, prefix, bar, r):
        values = {prefix + "_" + f: bar[f] for f in ("open", "high", "low", "close")}
        index = next((i for i in range(len(self.h4.bars) - 1, -1, -1)
                      if self.h4.bars[i]["open_time"] == bar["open_time"]), None)
        if index is not None and index > 0:
            prev = self.h4.bars[index - 1]
            values.update({prefix + "_" + f + "_prev": prev[f]
                           for f in ("open", "high", "low", "close")})
        self.audit.update(snapshot(r, values))

    def remember_pivot(self, prefix, pivot, structure, r):
        # [D2] 快照保留該分型的左右比較資料，不參與信號。
        span = self.params["pivot_span"]
        index = pivot["index"]
        values = {prefix: pivot["price"]}
        for offset in range(-span, span + 1):
            b = structure.bars[index + offset]
            for field in ("open", "high", "low", "close"):
                values[f"{prefix}_neighbor_{offset}_{field}"] = b[field]
        self.audit.update(snapshot(r, values))

    def order_snapshot(self, bar, candidate, zone, stop, target, risk, r):
        # 開倉快照含本根／前根、所有固定比較線及形成事件的實際價格。
        values = {f: bar[f] for f in ("open", "high", "low", "close")}
        prev = self.h4.bars[-2]
        values.update({f + "_prev": prev[f] for f in ("open", "high", "low", "close")})
        for name in ("h", "l", "middle"):
            values[name] = candidate[name]
            values[name + "_prev"] = candidate[name]
        values.update(lock=candidate["lock"]["price"], lock_prev=candidate["lock"]["price"],
                      zone_high=zone["high"], zone_low=zone["low"], stop=stop, target=target, risk=risk)
        for i, pivot in enumerate(candidate["liquidity"]):
            values[f"liquidity_{i}"] = pivot["price"]
            values[f"liquidity_{i}_prev"] = pivot["price"]
            self.remember_bar(f"liquidity_{i}_bar", pivot["bar"], r)
            self.remember_pivot(f"liquidity_{i}_pivot", pivot, self.h4, r)
        values.update(self.background_values)
        values.update({name + "_prev": value for name, value in self.background_previous.items()})
        # [D9] 例外所用階梯及各分型確認後的最低／最高也可核對。
        for field, pivots in (("low", self.daily.lows), ("high", self.daily.highs)):
            for i, pivot in enumerate(pivots[-self.params["macro_liquidity_count"]:]):
                values[f"daily_pivot_{field}_{i}"] = pivot["price"]
                self.remember_pivot(f"daily_pivot_{field}_{i}", pivot, self.daily, r)
                later = [b[field] for b in self.daily.bars if b["close_time"] > pivot["confirmed"]]
                if later:
                    values[f"daily_after_{field}_{i}"] = min(later, key=r) if field == "low" else max(later, key=r)
        self.remember_bar("zone", zone, r)
        self.remember_bar("impulse_start", candidate["start"]["bar"], r)
        self.remember_bar("impulse_end", candidate["end"], r)
        self.remember_bar("locked_pivot", candidate["lock"]["bar"], r)
        self.remember_pivot("lock_pivot", candidate["lock"], self.h4, r)
        self.remember_pivot("start_pivot", candidate["start"], self.h4, r)
        for i, bos in enumerate(candidate["group"]):
            self.remember_bar(f"bos_{i}", bos["bar"], r)
            values[f"bos_{i}_pivot"] = bos["pivot"]["price"]
            self.remember_pivot(f"bos_{i}_pivot", bos["pivot"], self.h4, r)
        return {**self.audit, **snapshot(r, values)}

    def consider_candidate(self, bar, allowed, ctx):
        candidate = self.candidate
        r = ctx.round_price
        short = candidate["direction"] == "short"
        # [F2] 每根先檢查背景及起點失效；相等不失效。
        invalid = (r(bar["high"]) > r(candidate["h"]) if short
                   else r(bar["low"]) < r(candidate["l"]))
        if invalid or allowed != candidate["direction"]:
            cancel = ctx.order is not None
            self.drop_candidate()
            return CancelOrder("F2：起點或背景失效") if cancel else None
        if ctx.order is not None:
            # [F3] 未成交先觸及固定目標即撤；其餘無時限。
            target = candidate["target"]
            touched = r(bar["low"]) <= r(target) if short else r(bar["high"]) >= r(target)
            if touched:
                self.drop_candidate()
                return CancelOrder("F3：未成交已達固定止盈")
            return None
        # [D6] 建立根不算位置或清掃，只有後續 H4 依次鎖定。
        if bar["close_time"] <= candidate["created"]:
            return None
        if not candidate["reached"]:
            candidate["reached"] = (r(bar["high"]) >= r(candidate["middle"]) if short
                                    else r(bar["low"]) <= r(candidate["middle"]))
            if candidate["reached"]:
                self.remember_bar("location", bar, r)
        if not candidate["reached"]:
            return None
        if candidate["sweep"] is None:
            # [D5] [D6] 影線越過任一固定路障；鎖定本根開始前已確認的分型。
            swept = any(r(bar["high"]) > r(p["price"]) if short else r(bar["low"]) < r(p["price"])
                        for p in candidate["liquidity"])
            if not swept:
                return None
            pivots = self.h4.lows if short else self.h4.highs
            locks = [p for p in pivots if p["time"] > candidate["end"]["open_time"]
                     and p["confirmed"] <= bar["open_time"]]
            if locks:
                candidate["sweep"] = bar
                candidate["lock"] = locks[-1]
                self.remember_bar("sweep", bar, r)
            return None
        # [D6] 清掃後至少下一根收盤才可 CHoCH，不更新鎖定值。
        changed = r(bar["close"]) < r(candidate["lock"]["price"]) if short else r(bar["close"]) > r(candidate["lock"]["price"])
        if not changed:
            return None
        # [D7] 首次 CHoCH 只選清掃至前一根間最後一根反色完整 K 線。
        segment = [b for b in self.h4.bars if b["open_time"] >= candidate["sweep"]["open_time"]]
        zones = [b for b in segment[:-1] if (r(b["close"]) > r(b["open"]) if short
                                            else r(b["close"]) < r(b["open"]))]
        if not zones:
            self.drop_candidate()
            return None
        zone = zones[-1]
        entry = zone["low"] if short else zone["high"]
        # [S1] [S2] 清掃至 CHoCH 包絡極值加固定點緩衝，提交原值。
        extreme = max((b["high"] for b in segment), key=r) if short else min((b["low"] for b in segment), key=r)
        extreme = max((extreme, zone["high"]), key=r) if short else min((extreme, zone["low"]), key=r)
        buffer = self.params["stop_buffer"] * self.params["price_per_point"]
        stop = extreme + buffer if short else extreme - buffer
        # [X1] [X2] 固定倍數、固定初始風險，目標必須超過脈衝端點。
        risk = abs(entry - stop)
        target = entry - self.params["reward_multiple"] * risk if short else entry + self.params["reward_multiple"] * risk
        valid = r(risk) > r(0)
        valid = valid and (r(target) < r(entry) < r(stop) and r(target) < r(candidate["l"]) if short
                           else r(stop) < r(entry) < r(target) and r(target) > r(candidate["h"]))
        # [E3] [F3] 限價回撤側才送單，失敗不改用其他訂單種類。
        valid = valid and (r(bar["close"]) < r(entry) if short else r(bar["close"]) > r(entry))
        if not valid:
            self.drop_candidate()
            return None
        # [E1] [E2] [E3] [F1] [F4] 全天 H4；只送一次，不加倉。
        if ctx.position is not None or ctx.order is not None:
            return None
        candidate["target"] = target
        # [D7] [S2] 留下本次區域選擇、保護極值比較實際掃過的各根資料。
        for i, item in enumerate(segment):
            self.remember_bar(f"protection_bar_{i}", item, r)
        indicators = self.order_snapshot(bar, candidate, zone, stop, target, risk, r)
        indicators.update(snapshot(r, {"entry": entry, "protection_extreme": extreme}))
        self.sent = True
        self.h4.reset_count()
        # [P1] 基礎倉位由平台設為每筆權益風險 risk_percent%，策略不自算手數。
        # [P2] 固定完整基礎倉位比例，成本與觸發後重算交給平台。
        return PlaceOrder(kind="limit", direction=candidate["direction"], price=entry,
                          stop=stop, target=target, size_factor=self.params["position_factor"],
                          indicators=indicators)

    def manage_position(self, bar, bos, ctx):
        # [S3] [S4] 僅用成交後形成、確認的新同向內部 BOS 移一次保本。
        pos = ctx.position
        r = ctx.round_price
        if self.entry_time != pos.entry_time:
            self.entry_time = pos.entry_time
            self.break_even_done = False
        if self.break_even_done or bos is None or bos["direction"] != pos.direction:
            return None
        pivot = bos["pivot"]
        if pivot["time"] <= pos.entry_time or pivot["confirmed"] <= pos.entry_time:
            return None
        if pos.direction == "long":
            valid = r(bar["close"]) > r(pos.entry_price) and r(pos.entry_price) > r(pos.stop)
        else:
            valid = r(bar["close"]) < r(pos.entry_price) and r(pos.entry_price) < r(pos.stop)
        if valid:
            self.break_even_done = True
            # [X2] 只改止損，原止盈不變；不分批、不發市價平倉。
            return Modify(stop=pos.entry_price)
        return None

    def on_bar(self, ctx):
        # [E1] [E2] [F4] 規則僅指定 EURUSD、H4；不宣告可調週期。
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":
            raise ValueError("本策略僅適用 EURUSD H4")
        r = ctx.round_price
        h4 = self.records(ctx.bars("H4", self.params["h4_history"]), ctx.now)
        daily = self.records(ctx.bars("D1", self.params["daily_history"]), ctx.now)
        # [D1] 同時刻先 D1／合成週線、再 H4；只處理新資料。
        events = [(b["close_time"], 0, b) for b in daily
                  if self.last_daily is None or b["close_time"] > self.last_daily]
        events += [(b["close_time"], 1, b) for b in h4
                   if self.last_h4 is None or b["close_time"] > self.last_h4]
        events.sort(key=lambda event: (event[0], event[1]))
        initializing = not self.initialized
        # [D4] 觀察成交、拒單或平倉後清零，不用權益變化推測成交結果。
        if not initializing:
            if len(ctx.closed_trades) != self.closed_count:
                self.drop_candidate()
                self.entry_time = None
                self.break_even_done = False
            if self.sent and ctx.order is None:
                self.drop_candidate()
            if self.entry_time is not None and ctx.position is None:
                self.h4.reset_count()
                self.entry_time = None
                self.break_even_done = False
        self.closed_count = len(ctx.closed_trades)
        instruction = None
        for time, kind, bar in events:
            if kind == 0:
                self.process_daily(bar, r)
                continue
            self.publish_week(time, r)
            bos, group = self.h4.step(bar, r)
            self.last_h4 = time
            if initializing:
                continue
            if ctx.position is not None:
                # [D4] [F1] 持倉期間突破只用於 S4，不補建候選。
                self.drop_candidate()
                result = self.manage_position(bar, bos, ctx)
                if result is not None:
                    instruction = result
                continue
            allowed = self.allowed(r)
            if self.candidate is not None:
                self.h4.reset_count()
                result = self.consider_candidate(bar, allowed, ctx)
                if result is not None:
                    instruction = result
            elif ctx.order is None and group is not None:
                self.make_candidate(group, r)
                # [F2] 建立時背景亦須允許原方向；建立根不記位置或清掃。
                if self.candidate is not None:
                    self.consider_candidate(bar, allowed, ctx)
            elif ctx.order is not None:
                self.h4.reset_count()
        self.publish_week(ctx.now, r)
        if initializing:
            # [D1] 首次重放只建結構與背景，結束清零，下一根才等新候選。
            self.h4.reset_count()
            self.initialized = True
            return None
        return instruction
