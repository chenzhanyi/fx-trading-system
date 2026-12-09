"""H4 FVG 方向破局與雙高／雙低清掃回補波段策略。"""

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "context_bars": 60,
    "swing_span": 2,
    "equal_range_bars": 6,
    "equal_fraction": 0.05,
    "stop_buffer": 1,
    "size_factor": 1.0,
}
RANGES = {'context_bars': (36, 84), 'swing_span': (1, 4), 'equal_range_bars': (4, 12), 'equal_fraction': (0.02, 0.08), 'stop_buffer': (1, 20), 'size_factor': (0.5, 1.0)}

# [D1] 基本信息規定的固定點值，並非可調參數。
POINT_VALUE = float("0.01")


class Strategy:
    title = "H4 FVG 方向破局與雙高／雙低清掃回補波段策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if name not in RANGES:
                if isinstance(default, bool):
                    valid = isinstance(value, bool) and value == default
                else:
                    valid = (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and value == default
                    )
                if not valid:
                    raise ValueError(f"{name} 固定為 {default}")
                values[name] = default
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            expected_type = int if integer_range else (int, float)
            if isinstance(value, bool) or not isinstance(value, expected_type):
                raise ValueError(f"{name} 必須為{'整數' if integer_range else '數值'}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            values[name] = int(value) if integer_range else float(value)

        self.params = values
        # [D7] 所需數據表的窗口及定義前綴。
        self.required_bars = values["context_bars"] + max(
            values["swing_span"], values["equal_range_bars"], 2
        )
        self.last_close_time = None
        self.n_seen = 0
        self.candles = []
        self.blocks = {"long": [], "short": []}
        self.zones = {"long": [], "short": []}
        self.swings = {"high": [], "low": []}
        self.pools = {"high": [], "low": []}
        self.breaks = {"long": [], "short": []}
        self.reactions = {"long": [], "short": []}
        self.sweeps = {"long": None, "short": None}
        self.entry_zones = {"long": None, "short": None}
        self.current_range = None

    def on_bar(self, ctx):
        # [D1] 固定使用已收盤 H4，買賣價先轉為數組，再計算中間價。
        frame = ctx.bars("H4", self.required_bars)
        if len(frame) == 0:
            return None
        fields = ("open", "high", "low", "close")
        columns = [f"bid_{field}" for field in fields] + [
            f"ask_{field}" for field in fields
        ]
        quotes = frame[columns].to_numpy(dtype=float)
        bid = quotes[:, :len(fields)]
        ask = quotes[:, len(fields):]
        mid = (bid + ask) / 2
        close_times = frame["close_time"].to_numpy()
        if self.last_close_time is None:
            new_rows = range(len(frame))
        else:
            new_rows = np.flatnonzero(close_times > self.last_close_time)

        # [D7] 每根新收盤資料只推進一次，持倉期間也更新事件及消耗狀態。
        for row in new_rows:
            candle = {"index": self.n_seen, "time": str(close_times[row])}
            for column, field in enumerate(fields):
                value = float(mid[row, column])
                candle[field] = value
                candle[f"{field}_r"] = ctx.round_price(value)
            candle["bid_close"] = float(bid[row, -1])
            candle["ask_close"] = float(ask[row, -1])
            candle["bid_close_r"] = ctx.round_price(candle["bid_close"])
            candle["ask_close_r"] = ctx.round_price(candle["ask_close"])
            self.candles.append(candle)
            self.candles = self.candles[-self.required_bars:]
            self.n_seen += 1
            self.advance(ctx.round_price, candle)
            self.last_close_time = close_times[row]

        # [F1] 資料備齊、空倉且無掛單才允許入場。
        if len(frame) < self.required_bars or ctx.position is not None or ctx.order is not None:
            return None
        if len(new_rows) == 0:
            return None

        candidates = []
        for direction in ("short", "long"):
            candidate = self.entry_candidate(ctx.round_price, direction)
            if candidate is not None:
                candidates.append(candidate)
        if not candidates:
            return None

        # [E9] 依 s、r、c 取最新，完全同時採做空。
        chosen = max(
            candidates,
            key=lambda item: (
                item["sweep"]["index"],
                item["reaction"]["index"],
                item["zone"]["index"],
                item["direction"] == "short",
            ),
        )
        snapshot = self.snapshot(ctx.round_price, chosen)
        chosen["sweep"]["consumed"] = True  # [E9] 發出即消耗，拒單亦不重試。
        # [S3] [X3] 開倉提交原值，持倉一直沿用初始止損及止盈。
        # [P1] 手數由平台基礎倉位乘固定比例。
        return Open(
            chosen["direction"],
            stop=chosen["sweep"]["stop"],
            target=chosen["target"]["price"],
            indicators=snapshot,
            size_factor=self.params["size_factor"],
        )

    def advance(self, rounder, candle):
        # [D7] 按根數推進事件窗口，前綴只留作定義之用。
        start = candle["index"] - self.params["context_bars"] + 1
        self.expire(start)
        self.current_range = self.local_range(rounder)
        previous = self.candles[-2] if len(self.candles) > 1 else None

        if previous is not None:
            # [E1] [E2] [E3] 先以本根之前的存續狀態選區，再判定破局及反應。
            self.direction_events(candle, previous)

        # [E4] [E5] [E6] 既有池先檢查本根首次掃取，再確認本根的新擺點。
        self.advance_liquidity(rounder, candle)
        self.confirm_swings(rounder, candle)

        for direction in ("short", "long"):
            # [E7] [E8] 先選最新且此前未回補的區域，同根 FVG 優先。
            sweep = self.sweeps[direction]
            self.entry_zones[direction] = None
            if sweep is not None:
                self.entry_zones[direction] = next(
                    (
                        zone for zone in reversed(self.zones[direction])
                        if zone["fresh"] and zone["index"] >= sweep["index"]
                    ),
                    None,
                )

            # [D2] [E8] 每個區域只以這根新資料更新失守及首次回補狀態。
            for zone in self.zones[direction]:
                if direction == "long":
                    zone["broken"] = zone["broken"] or candle["close_r"] < zone["lower_r"]
                    touched = candle["low_r"] <= zone["upper_r"]
                    value = candle["low"]
                    combine = min
                else:
                    zone["broken"] = zone["broken"] or candle["close_r"] > zone["upper_r"]
                    touched = candle["high_r"] >= zone["lower_r"]
                    value = candle["high"]
                    combine = max
                if zone["fresh"]:
                    # 本根前的極值單獨保留，快照包含首次回補的歷史條件。
                    zone["approach_before"] = zone["approach_extreme"]
                    if zone["approach_extreme"] is None:
                        zone["approach_extreme"] = value
                    else:
                        zone["approach_extreme"] = combine(zone["approach_extreme"], value)
                    if touched:
                        zone["fresh"] = False

            # [D3] 訂單塊自 j 後逐根記錄首次收盤失守。
            for block in self.blocks[direction]:
                source = block["candle"]
                breached = (
                    candle["close_r"] < source["low_r"]
                    if direction == "long"
                    else candle["close_r"] > source["high_r"]
                )
                block["broken"] = block["broken"] or breached

        if previous is not None:
            self.register_zones(rounder, candle, previous)

        # [D3] 反色根登記在最後，FVG 配對另要求 j <= c-2。
        if candle["close_r"] < candle["open_r"]:
            self.blocks["long"].append({"candle": candle, "broken": False})
        if candle["close_r"] > candle["open_r"]:
            self.blocks["short"].append({"candle": candle, "broken": False})

    def expire(self, start):
        # [D7] 事件及其必要根均須仍在當前窗口，已發生的事件不重新掃歷史。
        for direction in ("short", "long"):
            self.blocks[direction] = [
                block for block in self.blocks[direction] if block["candle"]["index"] >= start
            ]
            self.zones[direction] = [
                zone for zone in self.zones[direction] if zone["index"] >= start
            ]
            self.breaks[direction] = [
                event for event in self.breaks[direction] if event["start"] >= start
            ]
            self.reactions[direction] = [
                event for event in self.reactions[direction] if event["start"] >= start
            ]
            sweep = self.sweeps[direction]
            if sweep is not None:
                sweep["pairs"] = [
                    pool for pool in sweep["pairs"] if pool["first"]["index"] >= start
                ]
                # [E9] 最新清掃退出窗口後亦等待新清掃，舊機會不會恢復。
                if sweep["index"] < start or not sweep["pairs"]:
                    self.sweeps[direction] = None
        for kind in ("high", "low"):
            self.swings[kind] = [
                swing for swing in self.swings[kind] if swing["index"] >= start
            ]
            self.pools[kind] = [
                pool for pool in self.pools[kind] if pool["first"]["index"] >= start
            ]

    def local_range(self, rounder):
        # [D5] a 前的固定根數，排除 a 本根，以原值計算範圍及容差。
        length = self.params["equal_range_bars"]
        if len(self.candles) <= length:
            return None
        preceding = self.candles[-length - 1:-1]
        highs = np.asarray([bar["high"] for bar in preceding])
        lows = np.asarray([bar["low"] for bar in preceding])
        highest = float(highs.max())
        lowest = float(lows.min())
        price_range = highest - lowest
        tolerance = price_range * self.params["equal_fraction"]
        return {
            "range_high": highest,
            "range_low": lowest,
            "range": price_range,
            "tolerance": tolerance,
            "tolerance_r": rounder(tolerance),
        }

    def direction_events(self, candle, previous):
        # [E1] [E2] [E3] 最新反向配對只檢查一次，失敗時不改取舊區。
        start = candle["index"] - self.params["context_bars"] + 1
        for direction in ("short", "long"):
            opposite = "long" if direction == "short" else "short"
            zone = next(
                (
                    item for item in reversed(self.zones[opposite])
                    if item["kind"] == "fvg"
                    and not item["broken"]
                    and item["block"] is not None
                    and not item["block"]["broken"]
                    and item["block"]["candle"]["index"] >= start
                ),
                None,
            )
            if zone is not None:
                source = zone["block"]["candle"]
                if direction == "short":
                    crossed = candle["close_r"] < zone["lower_r"] and candle["close_r"] < source["low_r"]
                else:
                    crossed = candle["close_r"] > zone["upper_r"] and candle["close_r"] > source["high_r"]
                if crossed:
                    self.breaks[direction].append({
                        "index": candle["index"],
                        "start": min(zone["index"], source["index"]),
                        "candle": candle,
                        "prev": previous,
                        "zone": zone,
                    })

            # [E3] 反應使用 r-1 尚未失守的最新順向 FVG，與 OB 無關。
            zone = next(
                (
                    item for item in reversed(self.zones[direction])
                    if item["kind"] == "fvg" and not item["broken"]
                ),
                None,
            )
            if zone is None:
                continue
            if direction == "short":
                reacted = (
                    previous["close_r"] <= zone["lower_r"]
                    and candle["high_r"] >= zone["lower_r"]
                    and candle["close_r"] < zone["lower_r"]
                )
            else:
                reacted = (
                    previous["close_r"] >= zone["upper_r"]
                    and candle["low_r"] <= zone["upper_r"]
                    and candle["close_r"] > zone["upper_r"]
                )
            if reacted:
                self.reactions[direction].append({
                    "index": candle["index"],
                    "start": zone["index"],
                    "candle": candle,
                    "prev": previous,
                    "zone": zone,
                })

    def advance_liquidity(self, rounder, candle):
        # [E9] 已有清掃的止損存續條件逐根累積，失效及消耗不會被重置。
        for direction in ("short", "long"):
            sweep = self.sweeps[direction]
            if sweep is not None:
                value = candle["high"] if direction == "short" else candle["low"]
                combine = max if direction == "short" else min
                if sweep["post_extreme"] is None:
                    sweep["post_extreme"] = value
                else:
                    sweep["post_extreme"] = combine(sweep["post_extreme"], value)
                intact = (
                    candle["high_r"] < sweep["stop_r"]
                    if direction == "short"
                    else candle["low_r"] > sweep["stop_r"]
                )
                sweep["valid"] = sweep["valid"] and intact

        for kind in ("high", "low"):
            # [X3] 單一擺點形成後的極值增量更新，觸及仍屬未掃取。
            combine = max if kind == "high" else min
            for swing in self.swings[kind]:
                swing["after_extreme"] = combine(swing["after_extreme"], candle[kind])
                breached = (
                    candle["high_r"] > swing["price_r"]
                    if kind == "high"
                    else candle["low_r"] < swing["price_r"]
                )
                swing["intact"] = swing["intact"] and not breached

            retained = []
            swept_pairs = []
            for pool in self.pools[kind]:
                # [D5] 每個雙點池只登記第二個擺點之後的首次嚴格掃取。
                breached = (
                    candle["high_r"] > pool["price_r"]
                    if kind == "high"
                    else candle["low_r"] < pool["price_r"]
                )
                if not breached:
                    retained.append(pool)
                    continue
                if self.current_range is None:
                    continue
                equal = pool["difference_r"] <= self.current_range["tolerance_r"]
                reclaimed = (
                    candle["close_r"] < pool["inner_r"]
                    if kind == "high"
                    else candle["close_r"] > pool["inner_r"]
                )
                # [E4] [E5] [E6] 池的兩個擺點已在本根以前確認。
                if equal and reclaimed:
                    swept_pairs.append(pool)
            self.pools[kind] = retained
            if swept_pairs:
                direction = "short" if kind == "high" else "long"
                # [S1] [S2] [S3] 清掃極值外移固定點數，保留未取整原值。
                buffer = self.params["stop_buffer"] * POINT_VALUE
                stop = candle[kind] + buffer if direction == "short" else candle[kind] - buffer
                self.sweeps[direction] = {
                    "index": candle["index"],
                    "candle": candle,
                    "pairs": swept_pairs,
                    "range": self.current_range,
                    "stop": stop,
                    "stop_r": rounder(stop),
                    "post_extreme": None,
                    "valid": True,
                    "consumed": False,
                }

    def confirm_swings(self, rounder, candle):
        # [D4] 每根只確認恰好位於 swing_span 根之前的中心。
        span = self.params["swing_span"]
        width = span * 2 + 1
        if len(self.candles) < width:
            return
        window = self.candles[-width:]
        center = window[span]
        for kind in ("high", "low"):
            neighbors = np.asarray([
                item[f"{kind}_r"] for offset, item in enumerate(window) if offset != span
            ])
            extreme = float(neighbors.max()) if kind == "high" else float(neighbors.min())
            confirmed = center[f"{kind}_r"] > extreme if kind == "high" else center[f"{kind}_r"] < extreme
            if not confirmed:
                continue
            right_values = np.asarray([item[kind] for item in window[span + 1:]])
            after_extreme = float(right_values.max()) if kind == "high" else float(right_values.min())
            swing = {
                "index": center["index"],
                "confirmed": candle["index"],
                "candle": center,
                "price": center[kind],
                "price_r": center[f"{kind}_r"],
                "neighbors": window,
                "after_extreme": after_extreme,
                "intact": True,
            }
            # [D5] 新擺點只與已登記擺點配對一次；容差在 s 或 t 才套用。
            # 右側確認根均未越過第二點，故新池此時尚未被掃取。
            for first in self.swings[kind]:
                combine = max if kind == "high" else min
                inside = min if kind == "high" else max
                price = combine(first["price"], swing["price"])
                inner = inside(first["price"], swing["price"])
                difference = abs(first["price"] - swing["price"])
                self.pools[kind].append({
                    "first": first,
                    "second": swing,
                    "price": price,
                    "price_r": rounder(price),
                    "inner": inner,
                    "inner_r": rounder(inner),
                    "difference": difference,
                    "difference_r": rounder(difference),
                })
            self.swings[kind].append(swing)

    def register_zones(self, rounder, candle, previous):
        # [D6] 同根先登記開收盤失衡，再登記 FVG，反向遍歷時 FVG 優先。
        if candle["close_r"] < candle["open_r"] and candle["open_r"] < previous["close_r"]:
            self.add_zone(rounder, "short", "imbalance", candle["open"], previous["close"], candle, previous, None)
        if candle["close_r"] > candle["open_r"] and candle["open_r"] > previous["close_r"]:
            self.add_zone(rounder, "long", "imbalance", previous["close"], candle["open"], candle, previous, None)
        if len(self.candles) <= 2:
            return
        two_back = self.candles[-1 - 2]
        # [D2] 隔根影線的嚴格缺口定義。
        if candle["low_r"] > two_back["high_r"]:
            self.add_zone(rounder, "long", "fvg", two_back["high"], candle["low"], candle, previous, two_back)
        if candle["high_r"] < two_back["low_r"]:
            self.add_zone(rounder, "short", "fvg", candle["high"], two_back["low"], candle, previous, two_back)

    def add_zone(self, rounder, direction, kind, lower, upper, candle, previous, two_back):
        # [D2] [D6] 區域形成根不參與形成後的失守或首次回補檢查。
        block = None
        if kind == "fvg":
            # [D3] 只選 c-1 之前最近的反色根，即 j <= c-2。
            block = next(
                (
                    item for item in reversed(self.blocks[direction])
                    if item["candle"]["index"] <= candle["index"] - 2
                ),
                None,
            )
        self.zones[direction].append({
            "index": candle["index"],
            "kind": kind,
            "lower": lower,
            "upper": upper,
            "lower_r": rounder(lower),
            "upper_r": rounder(upper),
            "candle": candle,
            "prev": previous,
            "two_back": two_back,
            "block": block,
            "broken": False,
            "fresh": True,
            "approach_extreme": None,
            "approach_before": None,
        })

    def entry_candidate(self, rounder, direction):
        # [E9] 僅看窗口內最新清掃，失效或消耗時不改用更早清掃。
        sweep = self.sweeps[direction]
        if sweep is None or not sweep["valid"] or sweep["consumed"]:
            return None
        zone = self.entry_zones[direction]
        if zone is None:
            return None
        candle = self.candles[-1]
        previous = self.candles[-2]
        # [E7] [E8] 最新首次回補候選選定後才檢查本根觸發。
        if direction == "short":
            triggered = (
                previous["close_r"] <= zone["lower_r"]
                and candle["high_r"] >= zone["lower_r"]
                and candle["close_r"] < zone["lower_r"]
            )
        else:
            triggered = (
                previous["close_r"] >= zone["upper_r"]
                and candle["low_r"] <= zone["upper_r"]
                and candle["close_r"] > zone["upper_r"]
            )
        if not triggered or not self.reactions[direction]:
            return None

        # [E3] 最新 r 若沒有 b <= r，較早 r 也不可能具有可用 b。
        reaction = self.reactions[direction][-1]
        breakout = next(
            (
                event for event in reversed(self.breaks[direction])
                if event["index"] <= reaction["index"]
            ),
            None,
        )
        if breakout is None:
            return None

        # [F1] 訊號根賣價／買價收盤作開倉參考，止損相等亦不成立。
        reference = candle["ask_close"] if direction == "long" else candle["bid_close"]
        reference_r = rounder(reference)
        stop_ok = sweep["stop_r"] < reference_r if direction == "long" else sweep["stop_r"] > reference_r
        if not stop_ok:
            return None
        target, target_audit = self.choose_target(rounder, direction, sweep, reference, reference_r)
        if target is None:
            return None
        return {
            "direction": direction,
            "sweep": sweep,
            "zone": zone,
            "breakout": breakout,
            "reaction": reaction,
            "reference": reference,
            "reference_r": reference_r,
            "target": target,
            "target_audit": target_audit,
        }

    def choose_target(self, rounder, direction, sweep, reference, reference_r):
        # [X1] [X2] [X3] 先未掃取雙點池，再未掃取單點，且均在清掃前確認。
        kind = "low" if direction == "short" else "high"
        choices = []
        audit = []
        for pool in self.pools[kind]:
            if pool["second"]["confirmed"] >= sweep["index"]:
                continue
            distance = abs(reference - pool["price"])
            distance_r = rounder(distance)
            audit.append({"kind": "pair", "pool": pool, "distance": distance, "distance_r": distance_r})
            equal = pool["difference_r"] <= self.current_range["tolerance_r"]
            price_ok = pool["price_r"] < reference_r if direction == "short" else pool["price_r"] > reference_r
            if equal and price_ok:
                choices.append({
                    "kind": "pair", "pool": pool,
                    "price": pool["price"], "price_r": pool["price_r"],
                    "distance": distance, "distance_r": distance_r,
                    "rank": (distance_r, -pool["second"]["index"], -pool["first"]["index"]),
                })
        if choices:
            return min(choices, key=lambda item: item["rank"]), audit

        for swing in self.swings[kind]:
            if swing["confirmed"] >= sweep["index"] or not swing["intact"]:
                continue
            distance = abs(reference - swing["price"])
            distance_r = rounder(distance)
            audit.append({"kind": "single", "swing": swing, "distance": distance, "distance_r": distance_r})
            price_ok = swing["price_r"] < reference_r if direction == "short" else swing["price_r"] > reference_r
            if price_ok:
                choices.append({
                    "kind": "single", "swing": swing,
                    "price": swing["price"], "price_r": swing["price_r"],
                    "distance": distance, "distance_r": distance_r,
                    "rank": (distance_r, -swing["index"]),
                })
        return (min(choices, key=lambda item: item["rank"]) if choices else None), audit

    def snapshot(self, rounder, candidate):
        # [D1] 快照僅記錄，判斷使用的原值及取整值成對保留。
        snapshot = {"direction": candidate["direction"]}
        for lag, candle in enumerate(reversed(self.candles)):
            # [D7] 完整定義窗口可核對事件初始化、首次失守與未掃取歷史。
            prefix = "mid" if lag == 0 else "mid_prev" if lag == 1 else f"mid_lag_{lag}"
            self.snapshot_candle(snapshot, prefix, candle)
        for name in ("reference",):
            self.snapshot_value(snapshot, name, candidate[name], rounder)
        sweep = candidate["sweep"]
        self.snapshot_candle(snapshot, "sweep", sweep["candle"])
        self.snapshot_value(snapshot, "stop", sweep["stop"], rounder)
        self.snapshot_value(snapshot, "sweep_post_extreme", sweep["post_extreme"], rounder)
        for name, value in sweep["range"].items():
            if not name.endswith("_r"):
                self.snapshot_value(snapshot, f"sweep_{name}", value, rounder)
        for name, value in self.current_range.items():
            if not name.endswith("_r"):
                self.snapshot_value(snapshot, f"target_{name}", value, rounder)

        # [D7] [E6] 同一清掃根的配對按第二點、第一點時刻取最新。
        sweep_pool = max(sweep["pairs"], key=lambda item: (item["second"]["index"], item["first"]["index"]))
        self.snapshot_pool(snapshot, "sweep_pool", sweep_pool, rounder)
        for name in ("breakout", "reaction"):
            event = candidate[name]
            self.snapshot_candle(snapshot, name, event["candle"])
            self.snapshot_candle(snapshot, f"{name}_prev", event["prev"])
            self.snapshot_zone(snapshot, f"{name}_zone", event["zone"], rounder)
        self.snapshot_zone(snapshot, "entry_zone", candidate["zone"], rounder)

        target = candidate["target"]
        snapshot["target_kind"] = target["kind"]
        self.snapshot_value(snapshot, "target", target["price"], rounder)
        self.snapshot_value(snapshot, "target_distance", target["distance"], rounder)
        if target["kind"] == "pair":
            self.snapshot_pool(snapshot, "target_pool", target["pool"], rounder)
        else:
            self.snapshot_swing(snapshot, "target_swing", target["swing"], rounder)
        # [X3] 保留止盈候選的容差及距離比較，供核對優先序與相等邊界。
        for number, item in enumerate(candidate["target_audit"]):
            prefix = f"target_candidate_{number}"
            self.snapshot_value(snapshot, f"{prefix}_distance", item["distance"], rounder)
            if item["kind"] == "pair":
                pool = item["pool"]
                self.snapshot_value(snapshot, f"{prefix}_price", pool["price"], rounder)
                self.snapshot_value(snapshot, f"{prefix}_difference", pool["difference"], rounder)
                snapshot[f"{prefix}_first_index"] = pool["first"]["index"]
                snapshot[f"{prefix}_second_index"] = pool["second"]["index"]
            else:
                self.snapshot_value(snapshot, f"{prefix}_price", item["swing"]["price"], rounder)
                self.snapshot_value(snapshot, f"{prefix}_after_extreme", item["swing"]["after_extreme"], rounder)
                snapshot[f"{prefix}_index"] = item["swing"]["index"]
        return snapshot

    def snapshot_value(self, snapshot, name, value, rounder):
        # [D1] 純記錄輔助方法，None 表示尚無形成後的根。
        snapshot[name] = value
        snapshot[f"{name}_r"] = None if value is None else rounder(value)

    def snapshot_candle(self, snapshot, prefix, candle):
        # [D1] 當前、前根及歷史事件各保留 OHLC 原值與實際取整值。
        snapshot[f"{prefix}_time"] = candle["time"]
        snapshot[f"{prefix}_index"] = candle["index"]
        for field in ("open", "high", "low", "close", "bid_close", "ask_close"):
            snapshot[f"{prefix}_{field}"] = candle[field]
            snapshot[f"{prefix}_{field}_r"] = candle[f"{field}_r"]

    def snapshot_zone(self, snapshot, prefix, zone, rounder):
        # [D2] [D3] [D6] [E8] 形成及首次回補的比較數值。
        snapshot[f"{prefix}_kind"] = zone["kind"]
        self.snapshot_candle(snapshot, f"{prefix}_formed", zone["candle"])
        self.snapshot_candle(snapshot, f"{prefix}_prev", zone["prev"])
        for field in ("lower", "upper", "approach_before"):
            self.snapshot_value(snapshot, f"{prefix}_{field}", zone[field], rounder)
        if zone["two_back"] is not None:
            self.snapshot_candle(snapshot, f"{prefix}_two_back", zone["two_back"])
        if zone["block"] is not None:
            self.snapshot_candle(snapshot, f"{prefix}_block", zone["block"]["candle"])

    def snapshot_swing(self, snapshot, prefix, swing, rounder):
        # [D4] [X3] 擺點左右嚴格確認及形成後存續的比較數值。
        self.snapshot_candle(snapshot, prefix, swing["candle"])
        snapshot[f"{prefix}_confirmed_index"] = swing["confirmed"]
        self.snapshot_value(snapshot, f"{prefix}_price", swing["price"], rounder)
        self.snapshot_value(snapshot, f"{prefix}_after_extreme", swing["after_extreme"], rounder)
        for number, candle in enumerate(swing["neighbors"]):
            self.snapshot_candle(snapshot, f"{prefix}_confirmation_{number}", candle)

    def snapshot_pool(self, snapshot, prefix, pool, rounder):
        # [D4] [D5] 雙點的原始價差、池價、收回界線與取整值。
        self.snapshot_swing(snapshot, f"{prefix}_first", pool["first"], rounder)
        self.snapshot_swing(snapshot, f"{prefix}_second", pool["second"], rounder)
        for field in ("price", "inner", "difference"):
            self.snapshot_value(snapshot, f"{prefix}_{field}", pool[field], rounder)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
