"""日線突破後 BFF 三分支回調波段策略；規則編號對應同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr


DEFAULTS = {
    "ma_period": 20,
    "atr_period": 20,
    "pivot_span": 2,
    "deep_atr": 2.0,
    "body_max": 0.35,
    "wick_body": 2.0,
    "close_fraction": 0.75,
    "stop_atr": 0.1,
    "size_ratio": 1.0,
}


class Strategy:
    title = "日線突破後 BFF 三分支回調波段策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 為固定參數，只接受 {default!r}")
            p[name] = default

        self.params = p
        self.last_close_time = None
        self.latest_high = None
        self.latest_low = None
        self.used_high_centers = set()
        self.used_low_centers = set()
        self.candidate = None

    def rounded_values(self, ctx, values):
        # [D2] 所有價格及價格衍生量各自取整；原值仍供後續公式計算。
        return {name: ctx.round_price(value) for name, value in values.items()
                if math.isfinite(value)}

    def snapshot(self, values, rounded, metadata):
        # [D2] 僅在指令已決定後記錄，快照不參與交易判斷。
        result = {name: float(value) for name, value in values.items()
                  if math.isfinite(value)}
        result.update({name + "_r": float(value) for name, value in rounded.items()})
        result.update(metadata)
        return result

    def collect_pivot(self, ctx, mid, opened, closed, center):
        # [D4] 只確認這一個新中心；初始化時才遍歷首個窗口的歷史中心。
        span = self.params["pivot_span"]
        high = mid["high"][center - span:center + span + 1]
        low = mid["low"][center - span:center + span + 1]
        high_r = np.array([ctx.round_price(float(value)) for value in high])
        low_r = np.array([ctx.round_price(float(value)) for value in low])
        if (np.all(high_r[span] > high_r[:span])
                and np.all(high_r[span] > high_r[span + 1:])):
            self.latest_high = {
                "price": float(mid["high"][center]),
                "center_time": opened[center],
                "confirm_time": closed[center + span],
            }
        if (np.all(low_r[span] < low_r[:span])
                and np.all(low_r[span] < low_r[span + 1:])):
            self.latest_low = {
                "price": float(mid["low"][center]),
                "center_time": opened[center],
                "confirm_time": closed[center + span],
            }

    def start_candidate(self, direction, pivot, values, opened, closed):
        # [D5] 啟動即消耗擺動點；基準價、突破 ATR 及突破時刻此後固定。
        if direction == "long":
            self.used_high_centers.add(pivot["center_time"])
        else:
            self.used_low_centers.add(pivot["center_time"])
        self.candidate = {
            "direction": direction,
            "breakout_time": closed[-1],
            "breakout_center": pivot["center_time"],
            "breakout_confirm": pivot["confirm_time"],
            "z": pivot["price"],
            "a": values["atr"],
            "run_high": values["high"],
            "run_low": values["low"],
            "pullback_start": None,
            "extreme": None,
            "pullback_low": None,
            "pullback_high": None,
            "deep": False,
            "shallow_valid": True,
            "ma_touched": False,
            "touch_values": None,
            "touch_time": None,
        }

    def decide(self, ctx, values, opened, closed):
        p = self.params
        rounded = self.rounded_values(ctx, values)
        position = ctx.position

        if position is not None:
            # [D5] 持倉不建立候選、不反手。
            self.candidate = None
            # [X1] 僅用前根已確認、中心開盤不早於實際入場的最近反向擺動。
            pivot = self.latest_low if position.direction == "long" else self.latest_high
            if pivot is None or pivot["center_time"] < position.entry_time:
                return None
            values["exit_level"] = pivot["price"]
            rounded["exit_level"] = ctx.round_price(pivot["price"])
            should_close = (
                rounded["close"] < rounded["exit_level"]
                if position.direction == "long"
                else rounded["close"] > rounded["exit_level"]
            )
            if should_close:
                metadata = {
                    "rule": "X1",
                    "signal_time": str(closed[-1]),
                    "pivot_center_time": str(pivot["center_time"]),
                    "pivot_confirm_time": str(pivot["confirm_time"]),
                    "entry_time": str(position.entry_time),
                }
                return Close("X1 結構反向穿越", indicators=self.snapshot(values, rounded, metadata))
            # [S2] [X1] 保留原始止損，不移動、不增設止盈或持倉期限。
            return None

        # [F1] 入場及候選啟動只在空倉、無掛單且指定指標可算時進行。
        if ctx.order is not None:
            return None
        if not all(math.isfinite(values[name]) for name in ("ma", "ma_prev", "atr")):
            return None

        # [D4] 這裡的 latest 尚未追加本根新確認的擺動點。
        if self.latest_high is not None:
            values["breakout_high"] = self.latest_high["price"]
            rounded["breakout_high"] = ctx.round_price(values["breakout_high"])
        if self.latest_low is not None:
            values["breakout_low"] = self.latest_low["price"]
            rounded["breakout_low"] = ctx.round_price(values["breakout_low"])

        # [D5] 每次均以同一個本次可用結構價比較前根與當根收盤。
        up = (
            self.latest_high is not None
            and self.latest_high["center_time"] not in self.used_high_centers
            and rounded["close_prev"] <= rounded["breakout_high"]
            and rounded["close"] > rounded["breakout_high"]
        )
        down = (
            self.latest_low is not None
            and self.latest_low["center_time"] not in self.used_low_centers
            and rounded["close_prev"] >= rounded["breakout_low"]
            and rounded["close"] < rounded["breakout_low"]
        )
        if up and down:
            self.used_high_centers.add(self.latest_high["center_time"])
            self.used_low_centers.add(self.latest_low["center_time"])
            self.candidate = None
            return None

        direction = "long" if up else "short" if down else None
        if direction is not None:
            if self.candidate is None or self.candidate["direction"] != direction:
                # [D3] [D5] 反向事件先清舊候選；ATR 取整後高於零才可啟動。
                self.candidate = None
                if rounded["atr"] > 0:
                    pivot = self.latest_high if up else self.latest_low
                    self.start_candidate(direction, pivot, values, opened, closed)
                return None  # [D5] 突破當根不入場。
            # [D5] 已有同向候選時忽略新突破，不消耗其擺動點識別碼。

        candidate = self.candidate
        if candidate is None:
            return None
        direction = candidate["direction"]
        previous = dict(candidate)

        # [D6] 原值計算突破以來極值；回調首根包含在固定 U 或 V 之內。
        if candidate["pullback_start"] is None:
            candidate["run_high"] = max(candidate["run_high"], values["high"])
            candidate["run_low"] = min(candidate["run_low"], values["low"])
            if direction == "long":
                begins = (rounded["low"] <= rounded["low_prev"]
                          or rounded["close"] <= rounded["close_prev"])
            else:
                begins = (rounded["high"] >= rounded["high_prev"]
                          or rounded["close"] >= rounded["close_prev"])
            if not begins:
                return None
            candidate["pullback_start"] = opened[-1]
            candidate["extreme"] = (candidate["run_high"] if direction == "long"
                                    else candidate["run_low"])
            candidate["pullback_low"] = values["low"]
            candidate["pullback_high"] = values["high"]
        else:
            candidate["pullback_low"] = min(candidate["pullback_low"], values["low"])
            candidate["pullback_high"] = max(candidate["pullback_high"], values["high"])

        # [D6] [D7] 先更新整段極值及深度，再作不可逆的深回調切換。
        extreme_name = "u" if direction == "long" else "v"
        values.update({
            "z": candidate["z"],
            "a": candidate["a"],
            "deep_limit": p["deep_atr"] * candidate["a"],
            extreme_name: candidate["extreme"],
            "pullback_low": candidate["pullback_low"],
            "pullback_high": candidate["pullback_high"],
        })
        values["depth"] = max(
            0, candidate["extreme"] - candidate["pullback_low"]
            if direction == "long" else candidate["pullback_high"] - candidate["extreme"]
        )
        if previous["pullback_start"] is not None:
            values.update({
                extreme_name + "_prev": previous["extreme"],
                "pullback_low_prev": previous["pullback_low"],
                "pullback_high_prev": previous["pullback_high"],
                "depth_prev": max(
                    0, previous["extreme"] - previous["pullback_low"]
                    if direction == "long"
                    else previous["pullback_high"] - previous["extreme"]
                ),
            })
        rounded.update(self.rounded_values(ctx, values))
        if rounded["depth"] > rounded["deep_limit"]:
            candidate["deep"] = True

        # [D7] 全段條件逐根累積；先保存先前觸及狀態，當根觸及不得當根入場。
        touched_before = candidate["ma_touched"]
        touch_values_before = candidate["touch_values"]
        touch_time_before = candidate["touch_time"]
        if direction == "long":
            candidate["shallow_valid"] = (
                candidate["shallow_valid"] and rounded["low"] > rounded["z"]
                and rounded["close"] >= rounded["ma"]
            )
            touches = (rounded["low"] <= rounded["ma"]
                       and rounded["close"] >= rounded["ma"]
                       and rounded["ma"] > rounded["ma_prev"])
        else:
            candidate["shallow_valid"] = (
                candidate["shallow_valid"] and rounded["high"] < rounded["z"]
                and rounded["close"] <= rounded["ma"]
            )
            touches = (rounded["high"] >= rounded["ma"]
                       and rounded["close"] <= rounded["ma"]
                       and rounded["ma"] < rounded["ma_prev"])
        if touches:
            candidate["ma_touched"] = True
            candidate["touch_time"] = closed[-1]
            candidate["touch_values"] = {
                name: values[name] for name in
                ("low", "high", "close", "ma", "ma_prev", "low_prev", "high_prev", "close_prev")
            }

        # [D8] 幾何公式先用原值計算，每個價格量的比較均使用其各自取整值。
        for suffix in ("", "_prev"):
            high = values["high" + suffix]
            low = values["low" + suffix]
            open_px = values["open_px" + suffix]
            close_px = values["close" + suffix]
            total = high - low
            body = abs(close_px - open_px)
            values.update({
                "total" + suffix: total,
                "body" + suffix: body,
                "lower_wick" + suffix: min(open_px, close_px) - low,
                "upper_wick" + suffix: high - max(open_px, close_px),
                "body_limit" + suffix: p["body_max"] * total,
                "wick_limit" + suffix: p["wick_body"] * body,
                "close_upper" + suffix: low + p["close_fraction"] * total,
                "close_lower" + suffix: high - p["close_fraction"] * total,
            })
        rounded.update(self.rounded_values(ctx, values))
        has_range = rounded["total"] > 0
        lower_rejection = (
            has_range and rounded["body"] <= rounded["body_limit"]
            and rounded["lower_wick"] >= rounded["wick_limit"]
            and rounded["close"] >= rounded["close_upper"]
        )
        upper_rejection = (
            has_range and rounded["body"] <= rounded["body_limit"]
            and rounded["upper_wick"] >= rounded["wick_limit"]
            and rounded["close"] <= rounded["close_lower"]
        )
        bullish_engulfing = (
            has_range and rounded["close_prev"] < rounded["open_px_prev"]
            and rounded["close"] > rounded["open_px"]
            and rounded["open_px"] <= rounded["close_prev"]
            and rounded["close"] >= rounded["open_px_prev"]
            and rounded["close"] >= rounded["close_upper"]
        )
        bearish_engulfing = (
            has_range and rounded["close_prev"] > rounded["open_px_prev"]
            and rounded["close"] < rounded["open_px"]
            and rounded["open_px"] >= rounded["close_prev"]
            and rounded["close"] <= rounded["open_px_prev"]
            and rounded["close"] <= rounded["close_lower"]
        )

        branch = None
        tested_pivot = None
        if candidate["deep"]:
            # [E5] [E6] 深回調僅檢查回調區間內、前根已確認的最近擺動。
            pivot = self.latest_low if direction == "long" else self.latest_high
            if pivot is not None and pivot["center_time"] >= candidate["pullback_start"]:
                tested_pivot = pivot
                level_name = "j" if direction == "long" else "k"
                values[level_name] = pivot["price"]
                rounded[level_name] = ctx.round_price(pivot["price"])
                if direction == "long":
                    if (rounded["low"] < rounded["j"] and rounded["close"] > rounded["j"]
                            and lower_rejection):
                        branch = "E5"  # [E5]
                elif (rounded["high"] > rounded["k"] and rounded["close"] < rounded["k"]
                      and upper_rejection):
                    branch = "E6"  # [E6]
        elif direction == "long":
            if (rounded["low"] <= rounded["z"] and rounded["close"] > rounded["z"]
                    and (lower_rejection or bullish_engulfing)):
                branch = "E1"  # [E1]
            elif (candidate["shallow_valid"] and touched_before
                  and rounded["close"] > rounded["u"] and rounded["close_prev"] <= rounded["u"]):
                branch = "E3"  # [E3]
        else:
            if (rounded["high"] >= rounded["z"] and rounded["close"] < rounded["z"]
                    and (upper_rejection or bearish_engulfing)):
                branch = "E2"  # [E2]
            elif (candidate["shallow_valid"] and touched_before
                  and rounded["close"] < rounded["v"] and rounded["close_prev"] >= rounded["v"]):
                branch = "E4"  # [E4]

        if branch is not None:
            # [S1] 只有淺回調以整段極值作參考；其餘以信號 K 線極值作參考。
            if direction == "long":
                reference = candidate["pullback_low"] if branch == "E3" else values["low"]
            else:
                reference = candidate["pullback_high"] if branch == "E4" else values["high"]
            # [S2] 使用信號當根 ATR；提交未取整止損，跳空拒單不補救。
            buffer = p["stop_atr"] * values["atr"]
            stop = reference - buffer if direction == "long" else reference + buffer
            values.update({"stop_reference": reference, "stop_buffer": buffer, "stop": stop})
            if touch_values_before is not None:
                values.update({"touch_" + name: value for name, value in touch_values_before.items()})
            rounded.update(self.rounded_values(ctx, values))
            metadata = {
                "rule": branch,
                "signal_time": str(closed[-1]),
                "breakout_time": str(candidate["breakout_time"]),
                "breakout_pivot_center": str(candidate["breakout_center"]),
                "breakout_pivot_confirm": str(candidate["breakout_confirm"]),
                "pullback_start": str(candidate["pullback_start"]),
                "deep": candidate["deep"],
                "shallow_valid": candidate["shallow_valid"],
                "ma_touched_before": touched_before,
                "touch_time": str(touch_time_before) if touch_time_before is not None else None,
            }
            if tested_pivot is not None:
                metadata.update({"tested_pivot_center": str(tested_pivot["center_time"]),
                                 "tested_pivot_confirm": str(tested_pivot["confirm_time"])})
            indicators = self.snapshot(values, rounded, metadata)
            self.candidate = None  # [D5] 發單即清空，拒單亦不恢復。
            # [P1] 基礎倉位乘固定比例；[S2] [X1] 不設止盈。
            return Open(direction, stop=stop, target=None, indicators=indicators,
                        size_factor=p["size_ratio"])

        # [D7] 全部分支檢查後，恢復突破前極值卻未入場即消耗候選。
        ended = (rounded["close"] > rounded["u"] if direction == "long"
                 else rounded["close"] < rounded["v"])
        if ended:
            self.candidate = None
        return None

    def on_bar(self, ctx):
        # [D1] [F1] 固定 D1，僅請求規則指定的最小已收盤窗口。
        p = self.params
        need = max(p["ma_period"] + 1, p["atr_period"] + 1, 2 * p["pivot_span"] + 2)
        bars = ctx.bars("D1", need)
        if len(bars) < need:
            return None
        opened = bars["open_time"].to_numpy()
        closed = bars["close_time"].to_numpy()
        if self.last_close_time is not None and closed[-1] <= self.last_close_time:
            return None  # [D1] 每根已收盤 D1 只推進一次。

        # [D2] 先轉 NumPy；OHLC 全部使用同欄買賣價的算術平均。
        mid = {
            field: (bars["bid_" + field].to_numpy(dtype=float)
                    + bars["ask_" + field].to_numpy(dtype=float)) / 2
            for field in ("open", "high", "low", "close")
        }
        span = p["pivot_span"]
        if self.last_close_time is None:
            # [D4] 首次初始化只納入前根已確認的中心；不重放歷史交易決策。
            for center in range(span, len(closed) - span - 1):
                self.collect_pivot(ctx, mid, opened, closed, center)

        # [D3] MA 當根及前根分別取各自最近 N 根；ATR 使用 N 個完整 TR。
        values = {
            "ma": float(mid["close"][-p["ma_period"]:].mean()),
            "ma_prev": float(mid["close"][-p["ma_period"] - 1:-1].mean()),
            "atr": atr(mid["high"], mid["low"], mid["close"], p["atr_period"]),
        }
        for field in ("open", "high", "low", "close"):
            name = "open_px" if field == "open" else field
            values[name] = float(mid[field][-1])
            values[name + "_prev"] = float(mid[field][-2])

        instruction = self.decide(ctx, values, opened, closed)
        # [D4] 本根新確認的擺動點最後追加，下一根收盤才可用於任何決策。
        self.collect_pivot(ctx, mid, opened, closed, len(closed) - span - 1)
        self.last_close_time = closed[-1]
        return instruction
