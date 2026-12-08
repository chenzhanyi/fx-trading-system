"""失效訂單塊轉破位塊的首次回踩；唯一依據為同目錄規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "structure_lookback": 200,
    "ob_search": 20,
    "break_wait": 20,
    "min_body_fraction": 0.5,
    "max_gap_points": 0,
    "stop_buffer_points": 2,
    "size_factor": 1.0,
}
RANGES = {'swing_span': (1, 4), 'structure_lookback': (120, 280), 'ob_search': (12, 32), 'break_wait': (12, 28), 'min_body_fraction': (0.5, 0.75), 'max_gap_points': (0, 2), 'stop_buffer_points': (1, 4), 'size_factor': (0.5, 1.0)}
# [D1] 基本信息中固定的點值，並非可調參數。
POINT = 0.0001
FIELDS = ("open", "high", "low", "close")


class Strategy:
    title = "失效訂單塊轉破位塊的首次回踩策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        self.params.update(params)
        for name, value in self.params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if (isinstance(lower, int) and isinstance(upper, int)
                    and not isinstance(value, int)):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
        # [D4] [D6] 同方向、同中心時間 OB 在本次運行永久耗用。
        self.used_obs = set()
        self.candidate = None
        self.pending = None
        self.last_time = None

    def snapshot(self, bars, mid, rounded):
        """只記錄；保留窗口可逐項核對分形、未測試及 OB 顏色比較。"""
        snap = {"window_open_times": [str(t) for t in bars["open_time"]]}
        for field in FIELDS:
            raw, values = mid[field], rounded[field]
            snap[f"window_{field}"] = raw.tolist()
            snap[f"window_{field}_r"] = values.tolist()
            snap[field] = float(raw[-1])
            snap[f"{field}_r"] = float(values[-1])
            if len(raw) >= 2:
                snap[f"{field}_prev"] = float(raw[-2])
                snap[f"{field}_prev_r"] = float(values[-2])
        return snap

    def swings(self, mid, rounded, end):
        # [D2] end 是可見窗口的右開端；D3 使用信號之前的 end。
        span = self.params["swing_span"]
        start = max(span, end - self.params["structure_lookback"])
        result = {"high": [], "low": []}
        for center in range(start, end - span):
            for field in ("high", "low"):
                values = rounded[field]
                value = values[center]
                neighbors = np.concatenate((values[center - span:center],
                                            values[center + 1:center + span + 1]))
                is_swing = (np.all(value > neighbors) if field == "high"
                            else np.all(value < neighbors))
                if is_swing:
                    result[field].append((center, float(mid[field][center]), float(value)))
        return result

    def target(self, mid, rounded, entry_r, direction):
        # [X1] [X2] [D2] 所有後續已收盤 K 線均不可測試目標，含相等。
        field = "high" if direction == "long" else "low"
        points = self.swings(mid, rounded, len(mid[field]))[field]
        chosen = None
        for center, raw, value in points:
            subsequent = rounded[field][center + 1:]
            if direction == "long":
                valid = value > entry_r and np.all(subsequent < value)
                better = chosen is None or value <= chosen[2]
            else:
                valid = value < entry_r and np.all(subsequent > value)
                better = chosen is None or value >= chosen[2]
            # 中心由舊至新遍歷，同價時由最新者覆蓋。
            if valid and better:
                chosen = (center, raw, value)
        return chosen

    def on_bar(self, ctx):
        # [D1] 固定 M15，只使用 ctx 提供的已收盤窗口。
        p = self.params
        need = max(p["structure_lookback"] + p["swing_span"] + 1,
                   p["ob_search"] + 1, 2 + 1)
        bars = ctx.bars("M15", need)
        if len(bars) == 0:
            return None
        current_time = bars["close_time"].iloc[-1]
        if current_time == self.last_time:
            return None
        self.last_time = current_time
        mid = {field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
               for field in FIELDS}
        r = ctx.round_price
        rounded = {field: np.asarray([r(float(v)) for v in mid[field]]) for field in FIELDS}
        o, h, low, close = (float(rounded[field][-1]) for field in FIELDS)

        # [S2] [X2] [D6] 持倉只有引擎固定止損、止盈管理，不改單。
        if ctx.position is not None:
            self.pending = None
            return None
        if ctx.order is not None:
            # [F3] 掛單固定資料於提交時保存；中間價觸及也耗用入口。
            fixed = self.pending
            if fixed["direction"] == "long":
                retest = low <= r(fixed["ob_high"])
                invalid = close < r(fixed["ob_low"])
                tested = h >= r(fixed["target"])
            else:
                retest = h >= r(fixed["ob_low"])
                invalid = close > r(fixed["ob_high"])
                tested = low <= r(fixed["target"])
            if retest or invalid or tested:
                self.pending = None
                return CancelOrder(reason="F3：首次回踩、收盤失效或固定目標已測試")
            return None
        # [D6] 拒單、成交後平倉等情況均不重新提交原 OB。
        self.pending = None
        if len(bars) < need:  # [D1] 不建立新形態，掛單管理已在上方完成。
            return None

        candidate = self.candidate
        if candidate is not None:
            # [D4] 有候選時忽略新清掃，失效當次亦不重新搜尋。
            if candidate["b"] is None:
                candidate["age"] += 1
                boundary = r(candidate["ob_high"] if candidate["direction"] == "long"
                             else candidate["ob_low"])
                body = abs(float(mid["close"][-1]) - float(mid["open"][-1]))
                body_required = p["min_body_fraction"] * (
                    float(mid["high"][-1]) - float(mid["low"][-1]))
                # [E3] [F1] 第一根實體跨界且實體佔比達標者為 b。
                crossed = (o <= boundary and close > boundary
                           if candidate["direction"] == "long"
                           else o >= boundary and close < boundary)
                if crossed and h > low and r(body) >= r(body_required):
                    candidate["b"] = current_time
                    candidate["a_high"] = float(mid["high"][-2])
                    candidate["a_low"] = float(mid["low"][-2])
                    candidate["snapshot"]["b"] = self.snapshot(bars, mid, rounded)
                    candidate["snapshot"]["body"] = body
                    candidate["snapshot"]["body_r"] = r(body)
                    candidate["snapshot"]["body_required"] = body_required
                    candidate["snapshot"]["body_required_r"] = r(body_required)
                elif candidate["age"] >= p["break_wait"]:
                    self.candidate = None
                return None

            # [D5] [D6] b 的下一根即唯一 c，無論結果如何清除候選。
            self.candidate = None
            direction = candidate["direction"]
            ob_low, ob_high = candidate["ob_low"], candidate["ob_high"]
            if direction == "long":
                fvg_low, fvg_high = candidate["a_high"], float(mid["low"][-1])
                has_fvg = r(fvg_high) > r(fvg_low)
                retest = low <= r(ob_high)
                entry = ob_high  # [E1] 原供給 OB 上沿回撤做多。
            else:
                fvg_low, fvg_high = float(mid["high"][-1]), candidate["a_low"]
                has_fvg = r(fvg_low) < r(fvg_high)
                retest = h >= r(ob_low)
                entry = ob_low  # [E2] 原需求 OB 下沿回撤做空。
            if not has_fvg or retest:  # [F2] c 已回踩或無伴生 FVG 即放棄。
                return None
            # [D5] 公式使用原值，距離及門檻比較前取整。
            gap_left = ob_low - fvg_high
            gap_right = fvg_low - ob_high
            gap = max(gap_left, gap_right, 0)
            max_gap = p["max_gap_points"] * POINT
            if r(gap) > r(max_gap):  # [F2] 須相鄰。
                return None
            # [S1] [S2] FVG 外固定間隔，保留原值提交。
            buffer = p["stop_buffer_points"] * POINT
            stop = fvg_low - buffer if direction == "long" else fvg_high + buffer
            target_point = self.target(mid, rounded, r(entry), direction)
            if target_point is None:  # [F4] 不替代目標。
                return None
            center, target, target_r = target_point
            ordered = (r(stop) < r(entry) < target_r if direction == "long"
                       else target_r < r(entry) < r(stop))
            if not ordered:  # [F4] 三價須嚴格有序。
                return None

            snap = self.snapshot(bars, mid, rounded)
            snap["sweep"] = candidate["snapshot"]["sweep"]
            snap["b"] = candidate["snapshot"]["b"]
            snap["sweep_time"] = str(candidate["sweep_time"])
            snap["b_time"] = str(candidate["b"])
            snap["ob_time"] = str(candidate["ob_time"])
            snap["target_time"] = str(bars["open_time"].iloc[center])
            for name in ("body", "body_required"):
                snap[name] = candidate["snapshot"][name]
                snap[f"{name}_r"] = candidate["snapshot"][f"{name}_r"]
            values = {"ob_low": ob_low, "ob_high": ob_high,
                      "a_high": candidate["a_high"], "a_low": candidate["a_low"],
                      "fvg_low": fvg_low, "fvg_high": fvg_high,
                      "gap_left": gap_left, "gap_right": gap_right,
                      "gap": gap, "max_gap": max_gap, "entry": entry,
                      "stop": stop, "target": target}
            for name, value in values.items():
                snap[name] = value
                snap[f"{name}_r"] = r(value)
            # [D6] [X2] 提交前固定區域、目標；拒單亦不恢復候選。
            self.pending = {"direction": direction, "ob_low": ob_low,
                            "ob_high": ob_high, "fvg_low": fvg_low,
                            "fvg_high": fvg_high, "target": target}
            # [E1] [E2] [P1] 無有效期，不加倉，使用平台基礎倉位比例。
            return PlaceOrder(kind="limit", direction=direction, price=entry,
                              stop=stop, target=target, size_factor=p["size_factor"],
                              indicators=snap)

        # [D3] 信號開盤前已確認者；不要求參考點未測試。
        points = self.swings(mid, rounded, len(bars) - 1)
        upper = points["high"][-1] if points["high"] else None
        lower = points["low"][-1] if points["low"] else None
        up_sweep = upper is not None and h > upper[2] and close < upper[2]
        down_sweep = lower is not None and low < lower[2] and close > lower[2]
        if up_sweep == down_sweep:
            return None
        direction = "long" if down_sweep else "short"
        # [D4] 清掃之前最近 ob_search 根的最後一根指定顏色，十字線不選。
        ob_index = None
        for index in range(len(bars) - 2, len(bars) - p["ob_search"] - 2, -1):
            bullish = rounded["close"][index] > rounded["open"][index]
            bearish = rounded["close"][index] < rounded["open"][index]
            if (direction == "long" and bullish) or (direction == "short" and bearish):
                ob_index = index
                break
        if ob_index is None:
            return None
        ob_time = bars["open_time"].iloc[ob_index]
        identity = (direction, ob_time)
        if identity in self.used_obs:  # [D4] 不改選較舊的 OB。
            return None
        self.used_obs.add(identity)
        sweep_snap = self.snapshot(bars, mid, rounded)
        for name, point in (("reference_high", upper), ("reference_low", lower)):
            if point is not None:
                sweep_snap[name] = point[1]
                sweep_snap[f"{name}_r"] = point[2]
                sweep_snap[f"{name}_time"] = str(bars["open_time"].iloc[point[0]])
        # [D3] [D4] 候選參考點、清掃、OB 固定，突破只能從下一根開始。
        self.candidate = {
            "direction": direction, "ob_time": ob_time,
            "ob_low": float(mid["low"][ob_index]),
            "ob_high": float(mid["high"][ob_index]),
            "reference_high": upper, "reference_low": lower,
            "sweep_time": current_time, "age": 0, "b": None,
            "snapshot": {"sweep": sweep_snap},
        }
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
