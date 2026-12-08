"""前日高低價與次日模型的 H1 缺口策略；僅依本目錄規則單實現。"""

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "d1_lookback": 20,
    "h1_lookback": 48,
    "swing_side": 2,
    "fvg_bars": 3,
    "entry_fraction": 0.5,
    "stop_buffer": 0.1,
    "session_open_hour": 8,
    "session_close_hour": 17,
    "size_factor": 1,
}

# [S2] 基本信息指定的 EURUSD 點價換算；不是可調參數。
PIP_PRICE = float("0.0001")


class Strategy:
    title = "前日高低價與次日模型的 H1 缺口策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            p[name] = int(value) if isinstance(default, int) else float(value)
        self.params = p
        self.d1_bars = []
        self.h1_bars = []
        self.d1_swings = {"high": [], "low": []}
        self.h1_swings = {"high": [], "low": []}
        self.last_d1_close_time = None
        self.last_h1_close_time = None
        self.bias_a = None
        self.bias_y = None
        self.bias_direction = None
        self.bias_mode = None
        self.gaps = []
        self.used_gaps = set()
        self.pending = None

    def collect_new(self, ctx, timeframe, count, last_close):
        # [D1] 只從本次窗口取數；欄位先轉成數組，只處理新收盤資料。
        frame = ctx.bars(timeframe, count)
        if len(frame) == 0:
            return []
        starts = frame["open_time"]
        ends = frame["close_time"]
        starts = (starts.dt.tz_localize("UTC") if starts.dt.tz is None
                  else starts.dt.tz_convert("UTC")).to_numpy()
        ends = (ends.dt.tz_localize("UTC") if ends.dt.tz is None
                else ends.dt.tz_convert("UTC")).to_numpy()
        first = 0 if last_close is None else int(np.searchsorted(ends, last_close, side="right"))
        if first == len(frame):
            return []
        bid = frame[["bid_high", "bid_low", "bid_close"]].to_numpy(dtype=float)
        ask = frame[["ask_high", "ask_low", "ask_close"]].to_numpy(dtype=float)
        mid = (bid + ask) / 2
        result = []
        for index in range(first, len(frame)):
            high, low, close = (float(value) for value in mid[index])
            result.append({
                "start": starts[index], "end": ends[index],
                "high": high, "low": low, "close": close,
                "high_r": ctx.round_price(high), "low_r": ctx.round_price(low),
                "close_r": ctx.round_price(close),
            })
        return result

    def extreme(self, bars, field, upper):
        # [D1] 先按取整值選極值，同價才按規則保留原值極值。
        select = max if upper else min
        bar = select(bars, key=lambda item: (item[field + "_r"], item[field]))
        return bar[field], bar[field + "_r"]

    def advance_window(self, window, swings, bar, count):
        # [D1] [D6] 窗口與擺點增量推進，僅確認本次新取得右側的中心。
        window.append(bar)
        if len(window) > count:
            del window[0]
        earliest = window[0]["start"]
        for field in ("high", "low"):
            swings[field][:] = [item for item in swings[field] if item["first_start"] >= earliest]
        side = self.params["swing_side"]
        if len(window) < 2 * side + 1:
            return
        center_index = len(window) - side - 1
        center = window[center_index]
        left = window[center_index - side:center_index]
        right = window[center_index + 1:]
        for field, upper in (("high", True), ("low", False)):
            left_value, left_r = self.extreme(left, field, upper)
            right_value, right_r = self.extreme(right, field, upper)
            price_r = center[field + "_r"]
            confirmed = (price_r > left_r and price_r > right_r) if upper else (
                price_r < left_r and price_r < right_r)
            if confirmed:
                swings[field].append({
                    "center": center, "first_start": left[0]["start"],
                    "confirmed": right[-1]["end"], "field": field,
                    "left": left_value, "left_r": left_r,
                    "right": right_value, "right_r": right_r,
                })

    def update_bias(self):
        # [D2] [D4] [D5] 最新兩根已收盤日線；外部收盤優先。
        self.bias_direction = None
        self.bias_mode = None
        if len(self.d1_bars) < 2:
            return
        self.bias_a, self.bias_y = self.d1_bars[-2:]
        a, y = self.bias_a, self.bias_y
        if y["close_r"] > a["high_r"]:
            self.bias_direction, self.bias_mode = "long", "continuation"
        elif y["close_r"] < a["low_r"]:
            self.bias_direction, self.bias_mode = "short", "continuation"
        elif y["high_r"] > a["high_r"] and y["low_r"] >= a["low_r"]:
            self.bias_direction, self.bias_mode = "short", "reversal"
        elif y["low_r"] < a["low_r"] and y["high_r"] <= a["high_r"]:
            self.bias_direction, self.bias_mode = "long", "reversal"

    def advance_h1(self, bar):
        self.advance_window(self.h1_bars, self.h1_swings, bar, self.params["h1_lookback"])
        earliest = self.h1_bars[0]["start"]
        remaining = []
        # [D8] 每根新收盤只推進已登記缺口，不重掃舊的形成形態。
        for gap in self.gaps:
            if gap["bars"][0]["start"] < earliest:
                continue
            gap["min_close_prev"] = gap["min_close"]
            gap["max_close_prev"] = gap["max_close"]
            close_pair = (bar["close_r"], bar["close"])
            gap["min_close"] = min(gap["min_close"], close_pair)
            gap["max_close"] = max(gap["max_close"], close_pair)
            valid = (bar["close_r"] >= gap["lower_r"] if gap["direction"] == "long"
                     else bar["close_r"] <= gap["upper_r"])
            if valid:
                remaining.append(gap)
        self.gaps = remaining
        # [D7] 只檢查以新收盤 K 線為丙的三根結構。
        if len(self.h1_bars) < self.params["fvg_bars"]:
            return
        triple = tuple(self.h1_bars[-self.params["fvg_bars"]:])
        first, last = triple[0], triple[-1]
        if last["low_r"] > first["high_r"]:
            direction = "long"
            lower, upper = first["high"], last["low"]
            lower_r, upper_r = first["high_r"], last["low_r"]
        elif last["high_r"] < first["low_r"]:
            direction = "short"
            lower, upper = last["high"], first["low"]
            lower_r, upper_r = last["high_r"], first["low_r"]
        else:
            return
        pair = (last["close_r"], last["close"])
        self.gaps.append({
            "key": (last["end"], direction), "direction": direction,
            "bars": triple, "formed": last["end"],
            "lower": lower, "upper": upper, "lower_r": lower_r, "upper_r": upper_r,
            "min_close": pair, "max_close": pair,
            "min_close_prev": pair, "max_close_prev": pair,
        })

    def session_interval(self, instant):
        # [F2] 本地日期、具名時區及夏令時間；相接或重疊的區間合併。
        intervals = []
        for zone in ("Europe/London", "America/New_York"):
            local = instant.tz_convert(zone)
            start = local.replace(hour=self.params["session_open_hour"], minute=0,
                                  second=0, microsecond=0, nanosecond=0).tz_convert("UTC")
            end = local.replace(hour=self.params["session_close_hour"], minute=0,
                                second=0, microsecond=0, nanosecond=0).tz_convert("UTC")
            intervals.append((start, end))
        intervals.sort(key=lambda item: item[0])
        merged = []
        for start, end in intervals:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        for start, end in merged:
            if start <= instant < end:
                return start, end
        return None

    def target_candidates(self, now, direction):
        # [X1] [X2] 日線候選只取反轉 A/Y 或已確認、仍在窗口內的擺點。
        upper = direction == "long"
        field = "high" if upper else "low"
        candidates = []
        if self.bias_mode == "reversal":
            for bar in (self.bias_a, self.bias_y):
                candidates.append({
                    "price": bar[field], "price_r": bar[field + "_r"],
                    "kind": "daily", "reference": bar["start"],
                    "cutoff": bar["end"], "swing": None,
                })
        else:
            for swing in self.d1_swings[field]:
                bar = swing["center"]
                candidates.append({
                    "price": bar[field], "price_r": bar[field + "_r"],
                    "kind": "daily", "reference": bar["start"],
                    "cutoff": bar["end"], "swing": swing,
                })
        # [D3] [X2] UTC 完整前週；窗口必須覆蓋週起點。
        utc = now.tz_convert("UTC")
        week_end = utc.normalize() - np.timedelta64(utc.dayofweek, "D")
        week_start = week_end - np.timedelta64(1, "W")
        if self.d1_bars[0]["start"] <= week_start:
            week = [bar for bar in self.d1_bars if week_start <= bar["start"] < week_end]
            if week:
                price, price_r = self.extreme(week, field, upper)
                candidates.append({
                    "price": price, "price_r": price_r, "kind": "weekly",
                    "reference": week_start, "cutoff": week_end, "swing": None,
                })
        return candidates

    def masked_extremes(self, raw, rounded, mask, upper):
        # [D1] [X2] 同時向量化各候選的參考期後極值；空區間另以 present 標記。
        sentinel = -np.inf if upper else np.inf
        reduction = np.max if upper else np.min
        rounded_values = reduction(np.where(mask, rounded[None, :], sentinel), axis=1)
        ties = mask & (rounded[None, :] == rounded_values[:, None])
        raw_values = reduction(np.where(ties, raw[None, :], sentinel), axis=1)
        return raw_values, rounded_values, np.any(mask, axis=1)

    def choose_target(self, now, direction, entry_r):
        # [X2] 已收盤 D1 檢查完整日線部分，其後只用 H1，包含訊號根。
        candidates = self.target_candidates(now, direction)
        if not candidates:
            return None, []
        upper = direction == "long"
        field = "high" if upper else "low"
        cutoffs = np.array([item["cutoff"] for item in candidates], dtype=object)
        tails = np.array([max(item["cutoff"], self.d1_bars[-1]["end"])
                          for item in candidates], dtype=object)
        daily_starts = np.array([bar["start"] for bar in self.d1_bars], dtype=object)
        hourly_starts = np.array([bar["start"] for bar in self.h1_bars], dtype=object)
        daily_mask = daily_starts[None, :] >= cutoffs[:, None]
        hourly_mask = hourly_starts[None, :] >= tails[:, None]
        daily_raw = np.array([bar[field] for bar in self.d1_bars])
        daily_r = np.array([bar[field + "_r"] for bar in self.d1_bars])
        hourly_raw = np.array([bar[field] for bar in self.h1_bars])
        hourly_r = np.array([bar[field + "_r"] for bar in self.h1_bars])
        d_raw, d_r, d_present = self.masked_extremes(daily_raw, daily_r, daily_mask, upper)
        h_raw, h_r, h_present = self.masked_extremes(hourly_raw, hourly_r, hourly_mask, upper)
        hourly_prev_mask = hourly_mask.copy()
        hourly_prev_mask[:, -1] = False
        hp_raw, hp_r, hp_present = self.masked_extremes(
            hourly_raw, hourly_r, hourly_prev_mask, upper)
        price_r = np.array([item["price_r"] for item in candidates])
        covered = ((self.d1_bars[0]["start"] <= cutoffs)
                   & (self.h1_bars[0]["start"] <= tails))
        if upper:
            touched = (d_present & (d_r >= price_r)) | (h_present & (h_r >= price_r))
            forward = price_r > entry_r
        else:
            touched = (d_present & (d_r <= price_r)) | (h_present & (h_r <= price_r))
            forward = price_r < entry_r
        eligible = covered & ~touched & forward
        choices = [item for index, item in enumerate(candidates) if eligible[index]]
        chosen = None
        if choices:
            # [X2] 取整同價：日線先於週線；日線時間最新者優先。
            chosen = min(choices, key=lambda item: (
                item["price_r"] if upper else -item["price_r"],
                item["kind"] != "daily", -item["reference"].value))
        # 核對快照獨立於 eligible 及排序，不參與判斷。
        audit = []
        for index, item in enumerate(candidates):
            audit.append({
                "candidate": item,
                "daily": (float(d_raw[index]), float(d_r[index])) if d_present[index] else None,
                "hourly": (float(h_raw[index]), float(h_r[index])) if h_present[index] else None,
                "hourly_prev": ((float(hp_raw[index]), float(hp_r[index]))
                                if hp_present[index] else None),
                "covered": bool(covered[index]), "touched": bool(touched[index]),
                "eligible": bool(eligible[index]),
            })
        return chosen, audit

    def snapshot_bar(self, snap, prefix, bar, suffix=""):
        # [D1] 快照只記錄，包含原值、取整值與 UTC 開收盤時間。
        snap[prefix + "_start" + suffix] = bar["start"].isoformat()
        snap[prefix + "_end" + suffix] = bar["end"].isoformat()
        for field in ("high", "low", "close"):
            name = prefix + "_" + field + suffix
            snap[name] = bar[field]
            snap[name + "_r"] = bar[field + "_r"]

    def snapshot_swing(self, snap, prefix, swing):
        # [D6] 中心與兩側實際比較的極值；保留確認時刻。
        field = swing["field"]
        snap[prefix] = swing["center"][field]
        snap[prefix + "_r"] = swing["center"][field + "_r"]
        for side in ("left", "right"):
            snap[prefix + "_" + side] = swing[side]
            snap[prefix + "_" + side + "_r"] = swing[side + "_r"]
        snap[prefix + "_center_time"] = swing["center"]["start"].isoformat()
        snap[prefix + "_first_time"] = swing["first_start"].isoformat()
        snap[prefix + "_confirmed"] = swing["confirmed"].isoformat()

    def entry_snapshot(self, gap, swing, entry, entry_r, stop, stop_r,
                       pattern, pattern_r, target, audit, session):
        # [D1] [D5] 當前及前一根 H1、D1 的原值與取整值。
        snap = {"direction": self.bias_direction, "bias_mode": self.bias_mode}
        self.snapshot_bar(snap, "h1", self.h1_bars[-1])
        self.snapshot_bar(snap, "h1", self.h1_bars[-2], "_prev")
        self.snapshot_bar(snap, "d1", self.bias_y)
        self.snapshot_bar(snap, "d1", self.bias_a, "_prev")
        self.snapshot_swing(snap, "sweep_swing", swing)
        # [D7] [D8] 被選缺口及形成用三根 K 線，含有效性比較的收盤極值。
        for index, bar in enumerate(gap["bars"]):
            self.snapshot_bar(snap, f"gap_bar_{index}", bar)
        for name in ("lower", "upper"):
            snap["gap_" + name] = gap[name]
            snap["gap_" + name + "_r"] = gap[name + "_r"]
        for name in ("min_close", "max_close", "min_close_prev", "max_close_prev"):
            rounded, raw = gap[name]
            snap["gap_" + name] = raw
            snap["gap_" + name + "_r"] = rounded
        snap["gap_formed"] = gap["formed"].isoformat()
        # [E4] [F4] [S2] [X2] 實際提交及保護價方向比較。
        snap.update({
            "entry": entry, "entry_r": entry_r, "stop": stop, "stop_r": stop_r,
            "pattern_extreme": pattern, "pattern_extreme_r": pattern_r,
            "target": target["price"], "target_r": target["price_r"],
            "target_kind": target["kind"], "target_reference": target["reference"].isoformat(),
            "session_start": session[0].isoformat(), "expire_at": session[1].isoformat(),
        })
        for index, item in enumerate(audit):
            prefix = f"target_candidate_{index}"
            candidate = item["candidate"]
            snap[prefix] = candidate["price"]
            snap[prefix + "_r"] = candidate["price_r"]
            snap[prefix + "_kind"] = candidate["kind"]
            snap[prefix + "_reference"] = candidate["reference"].isoformat()
            snap[prefix + "_cutoff"] = candidate["cutoff"].isoformat()
            for name in ("daily", "hourly", "hourly_prev"):
                pair = item[name]
                snap[prefix + "_" + name] = None if pair is None else pair[0]
                snap[prefix + "_" + name + "_r"] = None if pair is None else pair[1]
            for name in ("covered", "touched", "eligible"):
                snap[prefix + "_" + name] = item[name]
            if candidate["swing"] is not None:
                self.snapshot_swing(snap, prefix + "_swing", candidate["swing"])
        return snap

    def on_bar(self, ctx):
        # [D1] 判定週期固定 H1，沒有可調優的其他週期。
        if ctx.timeframe != "H1":
            raise ValueError("本策略的判定週期固定為 H1")
        new_d1 = self.collect_new(ctx, "D1", self.params["d1_lookback"], self.last_d1_close_time)
        for bar in new_d1:
            self.advance_window(self.d1_bars, self.d1_swings, bar, self.params["d1_lookback"])
            self.last_d1_close_time = bar["end"]
        if new_d1:
            self.update_bias()
        new_h1 = self.collect_new(ctx, "H1", self.params["h1_lookback"], self.last_h1_close_time)
        for bar in new_h1:
            self.advance_h1(bar)
            self.last_h1_close_time = bar["end"]
        if not new_h1:
            return None
        now = ctx.now
        # [F1] [S2] [X3] 持倉只維持固定保護單，無策略主動平倉或改單。
        if ctx.position is not None:
            self.pending = None
            return None
        if ctx.order is not None:
            # [F1] [F2] [X4] 有掛單時只檢查到期及撤單，當次不另開新單。
            reason = None
            if self.session_interval(now) is None or (
                    ctx.order.expire_at is not None and now >= ctx.order.expire_at):
                reason = "F2：已退出開放時段或到期"
            elif self.pending is not None:
                pending = self.pending
                if self.last_d1_close_time != pending["d1_end"]:
                    reason = "X4：新的 D1 已收盤"
                elif not any(gap["key"] == pending["gap_key"] for gap in self.gaps):
                    reason = "X4：原缺口失效或退出窗口"
                else:
                    for bar in new_h1:
                        if bar["end"] <= pending["submitted"]:
                            continue
                        touched = (bar["high_r"] >= pending["target_r"]
                                   if pending["direction"] == "long"
                                   else bar["low_r"] <= pending["target_r"])
                        if touched:
                            reason = "X4：原固定目標已被 H1 觸及"
                            break
            if reason is not None:
                self.pending = None
                return CancelOrder(reason=reason)
            return None
        self.pending = None
        # [F4] 必須具備指定的完整窗口。
        if (len(self.d1_bars) < self.params["d1_lookback"]
                or len(self.h1_bars) < self.params["h1_lookback"]):
            return None
        # [F3] 無日線偏見不另猜方向。
        direction = self.bias_direction
        if direction is None:
            return None
        signal = self.h1_bars[-1]
        # [F2] 訊號整根位於連續開放聯集，提交時刻亦須仍在其中。
        session = self.session_interval(now)
        if session is None or signal["start"] < session[0] or signal["end"] > session[1]:
            return None
        field = "low" if direction == "long" else "high"
        # [D6] 訊號開盤時已確認的最新擺點，不能用訊號自身確認。
        swing = next((item for item in reversed(self.h1_swings[field])
                      if item["confirmed"] <= signal["start"]), None)
        if swing is None:
            return None
        swing_r = swing["center"][field + "_r"]
        # [E1] [E2] [E3] 逆向掃損並收回；兩方向的嚴格與包含相等比較。
        if direction == "long":
            swept = signal["low_r"] < swing_r and signal["close_r"] >= swing_r
        else:
            swept = signal["high_r"] > swing_r and signal["close_r"] <= swing_r
        if not swept:
            return None
        # [D8] [E2] [E3] 已形成、未使用、有效並與訊號相交者中取最新。
        gaps = [gap for gap in self.gaps if gap["direction"] == direction
                and gap["key"] not in self.used_gaps and gap["formed"] <= signal["start"]
                and signal["high_r"] >= gap["lower_r"]
                and signal["low_r"] <= gap["upper_r"]]
        if not gaps:
            return None
        gap = gaps[-1]
        # [E4] 回撤掛單用原值缺口中點，保留原值提交。
        entry = gap["lower"] + self.params["entry_fraction"] * (gap["upper"] - gap["lower"])
        entry_r = ctx.round_price(entry)
        # [S1] [S2] 甲乙丙與訊號形態極值之外加固定點數。
        pattern, pattern_r = self.extreme(gap["bars"] + (signal,), field, direction == "short")
        buffer_price = self.params["stop_buffer"] * PIP_PRICE
        stop = pattern - buffer_price if direction == "long" else pattern + buffer_price
        stop_r = ctx.round_price(stop)
        target, audit = self.choose_target(now, direction, entry_r)
        # [F4] 目標必須存在；比較保護價方向時一律使用取整值。
        if target is None:
            return None
        if direction == "long":
            protective = stop_r < entry_r and target["price_r"] > entry_r
        else:
            protective = stop_r > entry_r and target["price_r"] < entry_r
        if not protective:
            return None
        snap = self.entry_snapshot(gap, swing, entry, entry_r, stop, stop_r,
                                   pattern, pattern_r, target, audit, session)
        # [D8] 提交即永久消耗；被拒、撤單或到期也不恢復。
        self.used_gaps.add(gap["key"])
        # [D5] [X4] 保存本次掛單所用日線、缺口及固定價格快照。
        self.pending = {
            "gap_key": gap["key"], "d1_end": self.last_d1_close_time,
            "direction": direction, "submitted": now,
            "entry": entry, "stop": stop, "target": target["price"],
            "target_r": target["price_r"], "indicators": snap,
        }
        # [E4] [F2] [P1] 原值限價、固定保護價、時段終點到期及基礎倉位比例。
        return PlaceOrder(kind="limit", direction=direction, price=entry,
                          stop=stop, target=target["price"],
                          size_factor=self.params["size_factor"], expire_at=session[1],
                          indicators=snap)
