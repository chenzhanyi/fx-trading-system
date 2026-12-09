"""六步 FVG 回踩確認策略；規則依據為同目錄規則單。"""
from __future__ import annotations

from fx.backtest.strategy import Open


DEFAULTS = {"pivot_span": 2, "sr_lookback": 200, "stop_buffer": 0.1, "size_factor": 1.0}
RANGES = {'pivot_span': (1, 4), 'sr_lookback': (100, 300), 'stop_buffer': (0.1, 0.5), 'size_factor': (0.5, 1.0)}
# [S1] 規則單基本信息指定的每點價格，不是可調參數。
PIP_SIZE = 0.0001


def record(snap, name, value, ctx):
    """只記錄比較輸入，不將快照用於交易判斷。"""
    snap[name] = float(value)
    snap[name + "_r"] = ctx.round_price(float(value))


class Strategy:
    title = "六步 FVG 回踩確認策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            bounds = RANGES.get(name)
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            elif isinstance(value, bool):
                valid_type = False
            elif bounds is not None and all(isinstance(bound, int) for bound in bounds):
                valid_type = isinstance(value, int)
            else:
                valid_type = isinstance(value, (int, float))

            if bounds is None:
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                self.params[name] = default
                continue

            lower, upper = bounds
            if not valid_type or not lower <= value <= upper:
                raise ValueError(f"{name} 的值或型別不符合允許範圍 [{lower}, {upper}]")
        # [D1] 所有狀態僅由已觀測 K 線建立，窗口外的活動結構繼續保留。
        self.history = []
        self.pivots = {"high": [], "low": []}
        self.broken = {"high": set(), "low": set()}
        self.wave = None
        self.gaps = []

    def on_bar(self, ctx):
        # [D1] 固定 M15；首次從給定窗口最早一根重放，僅最新一根可發指令。
        if ctx.timeframe != "M15" or ctx.symbol != "EURUSD":
            raise ValueError("本策略只接受 EURUSD / M15")
        p = self.params
        need = max(p["sr_lookback"], p["pivot_span"] * 2 + 1) + 1
        bars = ctx.bars("M15", need)
        result = None
        for row in range(len(bars)):
            time = bars["close_time"].iloc[row]
            if self.history and time <= self.history[-1]["time"]:
                continue
            bar = {field: float((bars["bid_" + field].iloc[row]
                                 + bars["ask_" + field].iloc[row]) / 2)
                   for field in ("high", "low", "close")}
            bar["time"] = time
            bar["open_time"] = bars["open_time"].iloc[row]
            self.history.append(bar)
            signal = self.step(ctx)
            if row == len(bars) - 1:
                result = signal
        return result

    def step(self, ctx):
        # [D1] 逐根執行；重放時也消耗歷史首次接觸，但不補發指令。
        h = self.history
        i = len(h) - 1
        bar = h[i]
        r = ctx.round_price
        snap = {}
        for field in ("high", "low", "close"):
            record(snap, field, bar[field], ctx)
            if i:
                record(snap, field + "_prev", h[i - 1][field], ctx)

        # [D2] 保存判定前已確認的樞紐；本根剛確認者不能用於本根 BOS。
        old_high = self.pivots["high"][-1] if self.pivots["high"] else None
        old_low = self.pivots["low"][-1] if self.pivots["low"] else None
        span = self.params["pivot_span"]
        if i >= span * 2:
            center = i - span
            pivot_snap = {}
            for field in ("high", "low"):
                value = h[center][field]
                record(pivot_snap, "pivot_" + field, value, ctx)
                neighbors = [j for j in range(center - span, i + 1) if j != center]
                for offset, j in enumerate(neighbors):
                    record(pivot_snap, f"pivot_{field}_neighbor_{offset}", h[j][field], ctx)
                strict = (all(r(value) > r(h[j][field]) for j in neighbors)
                          if field == "high" else
                          all(r(value) < r(h[j][field]) for j in neighbors))
                if strict:
                    self.pivots[field].append({"index": center, "confirmed": i,
                                               "price": value, "audit": dict(pivot_snap)})
            snap.update(pivot_snap)

        # [D3] 同一樞紐僅突破一次，收盤及前收盤與同一樞紐比較。
        up = down = False
        for name, pivot in (("high", old_high), ("low", old_low)):
            if pivot is not None:
                record(snap, "bos_" + name, pivot["price"], ctx)
                record(snap, "bos_" + name + "_prev", pivot["price"], ctx)
                snap.update({"bos_" + name + "_" + k: v for k, v in pivot["audit"].items()})
        if i and old_high is not None and old_high["index"] not in self.broken["high"]:
            up = r(bar["close"]) > r(old_high["price"]) >= r(h[i - 1]["close"])
        if i and old_low is not None and old_low["index"] not in self.broken["low"]:
            down = r(bar["close"]) < r(old_low["price"]) <= r(h[i - 1]["close"])
        if up != down:
            direction = "long" if up else "short"
            pivot = old_high if up else old_low
            self.broken["high" if up else "low"].add(pivot["index"])
            # [D4] 每個 BOS 廢棄舊波段和缺口；無起點時不建立活動波段。
            self.wave = None
            self.gaps = []
            start = old_low if up else old_high
            if start is not None:
                field = "high" if up else "low"
                values = [b[field] for b in h[start["index"]:i]]
                extreme = max(values) if up else min(values)
                self.wave = {"direction": direction, "bos": i, "start": start["price"],
                             "extreme": extreme, "audit": dict(snap)}

        wave = self.wave
        if wave is None:
            return None
        long = wave["direction"] == "long"
        # [D5] [F1] A、B、C 依次三根；B 不早於當前活動 BOS。
        if i >= 2 and i - 1 >= wave["bos"]:
            a, b = h[i - 2], h[i - 1]
            lower = a["high"] if long else bar["high"]
            upper = bar["low"] if long else a["low"]
            record(snap, "formation_lower", lower, ctx)
            record(snap, "formation_upper", upper, ctx)
            if r(lower) < r(upper):
                # [D7] 凍結 C 的回看窗口內、所在和確認時刻均早於 A 的樞紐。
                levels = [pivot["price"] for pivot in self.pivots["high" if long else "low"]
                          if pivot["index"] >= i - self.params["sr_lookback"] + 1
                          and pivot["index"] < i - 2 and pivot["confirmed"] < i - 2]
                self.gaps.append({"created": i, "bos": wave["bos"], "lower": lower,
                                  "upper": upper, "b_high": b["high"], "b_low": b["low"],
                                  "levels": levels, "audit": dict(snap)})

        # [D6] [D8] 先剔除反向收盤失效者，包含跳空未接觸者。
        valid = []
        for gap in self.gaps:
            key = "lower" if long else "upper"
            record(snap, f"gap_{gap['created']}_invalidation", gap[key], ctx)
            invalid = (r(bar["close"]) < r(gap["lower"]) if long
                       else r(bar["close"]) > r(gap["upper"]))
            if not invalid:
                valid.append(gap)
        # [D8] [F5] 不先套用半波段或支撐阻力過濾；同價取最早 C。
        for gap in valid:
            record(snap, f"gap_{gap['created']}_rank", gap["lower" if long else "upper"], ctx)
        ranked = sorted(valid, key=lambda g: (r(g["lower"]) if long else -r(g["upper"]),
                                             g["created"]))
        candidate = ranked[0] if ranked else None
        touched = []
        for gap in valid:
            if gap["created"] == i:
                continue  # [D6] C 本身不算回踩。
            record(snap, f"gap_{gap['created']}_lower", gap["lower"], ctx)
            record(snap, f"gap_{gap['created']}_upper", gap["upper"], ctx)
            if r(bar["low"]) <= r(gap["upper"]) and r(bar["high"]) >= r(gap["lower"]):
                touched.append(gap)
        # [D6] [E1] 首次接觸即消耗，包括持倉、過濾不合格、指令拒絕。
        touched_ids = {g["created"] for g in touched}
        self.gaps = [g for g in valid if g["created"] not in touched_ids]

        signal = None
        if candidate is not None and candidate["created"] in touched_ids:
            signal = self.entry(ctx, candidate, snap)
        # [D4] 本次回踩用到前一根的極值；完成判定後才納入當前根。
        field = "high" if long else "low"
        wave["extreme"] = (max(wave["extreme"], bar[field]) if long
                           else min(wave["extreme"], bar[field]))
        # [S2] [X2] 只發初始開倉，不修改止損止盈，也不主動平倉。
        return signal

    def entry(self, ctx, gap, audit):
        wave = self.wave
        long = wave["direction"] == "long"
        r = ctx.round_price
        bar = self.history[-1]
        # [E2] [E3] 首次接觸當次收盤確認；持倉期間不預留入場信號。
        confirmed = (r(bar["close"]) >= r(gap["lower"]) if long
                     else r(bar["close"]) <= r(gap["upper"]))
        # [D4] [F2] [F3] 整個缺口位於折價／溢價半部，包含中點相等。
        midpoint = (wave["start"] + wave["extreme"]) / 2
        half = r(gap["upper"]) <= r(midpoint) if long else r(gap["lower"]) >= r(midpoint)
        # [D7] [F4] 凍結的水平價至少一條位於缺口閉區間，不加容差。
        overlap = any(r(gap["lower"]) <= r(level) <= r(gap["upper"])
                      for level in gap["levels"])
        # [S1] 保留原始 B 極值，原始止損交給引擎。
        buffer = self.params["stop_buffer"] * PIP_SIZE
        stop = gap["b_low"] - buffer if long else gap["b_high"] + buffer
        stop_ok = r(stop) < r(bar["close"]) if long else r(stop) > r(bar["close"])
        # [X1] [X2] 信號時凍結波段極值作整筆止盈，成交拒絕不重試。
        target = wave["extreme"]
        target_ok = r(target) > r(bar["close"]) if long else r(target) < r(bar["close"])
        if not (confirmed and half and overlap and stop_ok and target_ok) or ctx.position is not None:
            return None

        snap = {"bos_event_" + k: v for k, v in wave["audit"].items()}
        snap.update({"formation_" + k: v for k, v in gap["audit"].items()})
        snap.update(audit)
        for name, value in (("lower", gap["lower"]), ("upper", gap["upper"]),
                            ("b_high", gap["b_high"]), ("b_low", gap["b_low"]),
                            ("wave_start", wave["start"]), ("wave_extreme", target),
                            ("midpoint", midpoint), ("stop", stop), ("target", target)):
            record(snap, name, value, ctx)
        for index, level in enumerate(gap["levels"]):
            record(snap, f"sr_{index}", level, ctx)
        snap["bos_index"] = wave["bos"]
        snap["gap_index"] = gap["created"]
        # [P1] 固定基礎倉位比例，不加倉、不依前筆輸贏改變。
        return Open(wave["direction"], stop=stop, target=target,
                    size_factor=self.params["size_factor"], indicators=snap)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
