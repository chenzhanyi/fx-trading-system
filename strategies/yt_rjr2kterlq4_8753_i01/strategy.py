"""高低位掃掠與訂單塊嵌套 FVG／IFVG，按同目錄規則單實現。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "htf_window": 100,
    "ltf_window": 60,
    "swing_left": 2,
    "swing_right": 2,
    "ob_search": 10,
    "bos_wait": 1,
    "mss_fvg_wait": 1,
    "fvg_fraction": 0.5,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}

# [D1] 基本信息給定的固定價格單位，以十進制文字表示。
POINT_SIZE = float("0.0001")


@dataclass
class Bar:
    index: int
    start: np.datetime64
    end: np.datetime64
    open_px: float
    high: float
    low: float
    close: float
    open_r: float
    high_r: float
    low_r: float
    close_r: float
    bid_close: float
    ask_close: float


@dataclass
class Swing:
    side: str
    bar: Bar
    neighbors: tuple
    confirmed: np.datetime64
    price: float
    price_r: float
    after_high: float
    after_high_r: float
    after_low: float
    after_low_r: float
    touched: bool = False


@dataclass
class Sweep:
    direction: str
    bar: Bar
    previous: Bar | None
    high_swing: Swing
    low_swing: Swing
    ob: Bar | None
    ob_previous: Bar | None
    ob_checked: tuple
    segment_low: float
    segment_high: float


@dataclass
class Mss:
    bar: Bar
    previous: Bar
    start_bar: Bar
    start_swing: Swing | None
    deadline: int


@dataclass
class Zone:
    sweep: Sweep
    bos: Bar
    bos_previous: Bar | None
    retest: Bar | None = None
    retest_previous: Bar | None = None
    locked_swing: Swing | None = None
    mss: Mss | None = None


@dataclass
class Gap:
    direction: str
    a: Bar
    b: Bar
    c: Bar
    lower: float
    upper: float
    lower_r: float
    upper_r: float
    used_fvg: bool = False
    used_ifvg: bool = False


@dataclass
class Pending:
    zone: Zone
    gap: Gap
    direction: str
    signal_bar: Bar
    target_r: float
    cancel_reason: str | None = None


class Strategy:
    title = "高低位掃掠與訂單塊嵌套 FVG／IFVG"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 為固定參數，只接受 {default}")
            values[name] = default

        self.params = values
        # [D2] 每個週期只保存規則所需窗口及其已確認擺點。
        self.htf_bars = []
        self.ltf_bars = []
        self.htf_highs = []
        self.htf_lows = []
        self.ltf_highs = []
        self.ltf_lows = []
        self.htf_count = 0
        self.ltf_count = 0
        self.last_htf_close = None
        self.last_ltf_close = None
        # [D3] 每個方向各一個尚未確認 BOS 的候選。
        self.long_sweep = None
        self.short_sweep = None
        # [D5] [D6] [D7] 觀察區內含回踩與 MSS 的鎖定快照。
        self.zone = None
        self.gaps = []
        # [X2] 最新 M15 收盤以後，由已收盤 M1 補齊的區間極值。
        self.tail_high = None
        self.tail_high_r = None
        self.tail_low = None
        self.tail_low_r = None
        # [D9] 已提交掛單的固定快照，拒單後仍保留缺口已用標記。
        self.pending = None

    def collect_new(self, ctx, frame, last_close, count):
        """[D1] [D9] 只轉換並推進本次 ctx 新交出的已收盤資料。"""
        ends = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        if len(ends) == 0 or (last_close is not None and ends[-1] <= last_close):
            return []
        first = 0 if last_close is None else int(ends.searchsorted(last_close, side="right"))
        ends = ends[first:]
        starts = frame["open_time"].to_numpy(dtype="datetime64[ns]")[first:]
        bid_close = frame["bid_close"].to_numpy()[first:]
        ask_close = frame["ask_close"].to_numpy()[first:]
        open_values = (frame["bid_open"].to_numpy()[first:] + frame["ask_open"].to_numpy()[first:]) / 2
        highs = (frame["bid_high"].to_numpy()[first:] + frame["ask_high"].to_numpy()[first:]) / 2
        lows = (frame["bid_low"].to_numpy()[first:] + frame["ask_low"].to_numpy()[first:]) / 2
        closes = (bid_close + ask_close) / 2
        result = []
        r = ctx.round_price
        for offset in range(len(ends)):
            open_px = float(open_values[offset])
            high = float(highs[offset])
            low = float(lows[offset])
            close = float(closes[offset])
            result.append(Bar(
                count + offset, starts[offset], ends[offset], open_px, high, low, close,
                r(open_px), r(high), r(low), r(close),
                float(bid_close[offset]), float(ask_close[offset]),
            ))
        return result

    def confirm_swings(self, bars, highs, lows, window):
        """[D2] 每根新收盤只確認一個剛取得足夠右側 K 線的候選。"""
        left = self.params["swing_left"]
        right = self.params["swing_right"]
        width = left + 1 + right
        edge = bars[-1].index - window + 1
        while highs and highs[0].bar.index - left < edge:
            highs.pop(0)
        while lows and lows[0].bar.index - left < edge:
            lows.pop(0)
        if len(bars) < width:
            return
        local = bars[-width:]
        candidate = local[left]
        if candidate.index - left < edge:
            return
        neighbors = tuple(local[:left] + local[left + 1:])
        is_high = all(candidate.high_r > neighbor.high_r for neighbor in neighbors)
        is_low = all(candidate.low_r < neighbor.low_r for neighbor in neighbors)
        following = local[left + 1:]
        after_high = max(bar.high for bar in following)
        after_high_r = max(bar.high_r for bar in following)
        after_low = min(bar.low for bar in following)
        after_low_r = min(bar.low_r for bar in following)
        if is_high:
            highs.append(Swing(
                "high", candidate, neighbors, bars[-1].end, candidate.high, candidate.high_r,
                after_high, after_high_r, after_low, after_low_r,
            ))
        if is_low:
            lows.append(Swing(
                "low", candidate, neighbors, bars[-1].end, candidate.low, candidate.low_r,
                after_high, after_high_r, after_low, after_low_r,
            ))

    def make_sweep(self, direction, bar, previous, high_swing, low_swing):
        """[D3] [D4] 鎖定掃掠時可見的 OB 搜尋資料與兩側結構。"""
        ob = None
        ob_previous = None
        checked = []
        first = max(0, len(self.htf_bars) - self.params["ob_search"])
        for index in range(len(self.htf_bars) - 1, first - 1, -1):
            candidate = self.htf_bars[index]
            checked.append(candidate)
            opposite = candidate.close_r < candidate.open_r if direction == "long" else candidate.close_r > candidate.open_r
            if opposite:
                ob = candidate
                ob_previous = self.htf_bars[index - 1] if index > 0 else None
                break
        return Sweep(
            direction, bar, previous, high_swing, low_swing, ob, ob_previous,
            tuple(checked), bar.low, bar.high,
        )

    def check_bos(self, sweep, bar, previous):
        """[D3] [D4] [E1] [E2] 返回是否結束候選及可建立的區域。"""
        age = bar.index - sweep.bar.index
        if age > self.params["bos_wait"]:
            return True, None
        # [D4] 原始極值只用來計算價格，條件比較使用已取整數值。
        sweep.segment_low = min(sweep.segment_low, bar.low)
        sweep.segment_high = max(sweep.segment_high, bar.high)
        # [E1] 收盤突破鎖定的反向結構，確認掃掠方向。
        broken = (
            bar.close_r > sweep.high_swing.price_r
            if sweep.direction == "long"
            else bar.close_r < sweep.low_swing.price_r
        )
        if not broken:
            return False, None
        ob = sweep.ob
        if ob is None or ob.high_r <= ob.low_r:
            return True, None
        # [E2] BOS 還須已收在所選 OB 的另一側，才建立觀察區。
        beyond_ob = (
            bar.close_r > ob.high_r
            if sweep.direction == "long"
            else bar.close_r < ob.low_r
        )
        if not beyond_ob:
            return True, None
        return True, Zone(sweep, bar, previous)

    def advance_htf(self, bar):
        """[D3] [D4] [D9] 先處理既存 BOS，再登記本根掃掠與同根 BOS。"""
        previous = self.htf_bars[-1] if self.htf_bars else None
        # [D2] [D3] 此時擺點仍屬於本根之前的 htf_window 窗口。
        high_swing = self.htf_highs[-1] if self.htf_highs else None
        low_swing = self.htf_lows[-1] if self.htf_lows else None
        self.htf_bars.append(bar)
        if len(self.htf_bars) > self.params["htf_window"] + 1:
            self.htf_bars.pop(0)
        self.htf_count += 1
        self.last_htf_close = bar.end
        zones = []

        if self.long_sweep is not None:
            finished, zone = self.check_bos(self.long_sweep, bar, previous)
            if finished:
                self.long_sweep = None
            if zone is not None:
                zones.append(zone)
        if self.short_sweep is not None:
            finished, zone = self.check_bos(self.short_sweep, bar, previous)
            if finished:
                self.short_sweep = None
            if zone is not None:
                zones.append(zone)

        # [D3] [E1] 基準必須在掃掠根開盤前或當時已確認，且 H > L。
        if (high_swing is not None and low_swing is not None
                and high_swing.confirmed <= bar.start and low_swing.confirmed <= bar.start
                and high_swing.price_r > low_swing.price_r):
            if bar.low_r < low_swing.price_r and bar.close_r > low_swing.price_r:
                self.long_sweep = self.make_sweep("long", bar, previous, high_swing, low_swing)
                finished, zone = self.check_bos(self.long_sweep, bar, previous)
                if finished:
                    self.long_sweep = None
                if zone is not None:
                    zones.append(zone)
            if bar.high_r > high_swing.price_r and bar.close_r < high_swing.price_r:
                self.short_sweep = self.make_sweep("short", bar, previous, high_swing, low_swing)
                finished, zone = self.check_bos(self.short_sweep, bar, previous)
                if finished:
                    self.short_sweep = None
                if zone is not None:
                    zones.append(zone)

        # [X2] 只以本根更新既有擺點的觸及狀態，剛確認者的右側由 D2 檢查。
        for swing in self.htf_highs:
            swing.after_high = max(swing.after_high, bar.high)
            swing.after_high_r = max(swing.after_high_r, bar.high_r)
            if bar.high_r >= swing.price_r:
                swing.touched = True
        for swing in self.htf_lows:
            swing.after_low = min(swing.after_low, bar.low)
            swing.after_low_r = min(swing.after_low_r, bar.low_r)
            if bar.low_r <= swing.price_r:
                swing.touched = True
        self.confirm_swings(self.htf_bars, self.htf_highs, self.htf_lows, self.params["htf_window"])
        # [X2] 新 M15 已覆蓋之前的補齊區間，之後再收集 M1。
        self.tail_high = None
        self.tail_high_r = None
        self.tail_low = None
        self.tail_low_r = None
        return zones

    def advance_ltf(self, bar):
        """[D2] [D6] [D8] [D9] 逐根確認擺點、結束舊缺口並登記新缺口。"""
        self.ltf_bars.append(bar)
        if len(self.ltf_bars) > self.params["ltf_window"] + 2:
            self.ltf_bars.pop(0)
        self.ltf_count += 1
        self.last_ltf_close = bar.end
        self.confirm_swings(self.ltf_bars, self.ltf_highs, self.ltf_lows, self.params["ltf_window"])

        edge = bar.index - self.params["ltf_window"] + 1
        survivors = []
        inversions = []
        # [D6] [D8] 僅更新仍有同向用途的缺口，已終止者不再重建。
        for gap in self.gaps:
            if gap.c.index < edge:
                continue
            ended = bar.close_r < gap.lower_r if gap.direction == "long" else bar.close_r > gap.upper_r
            if ended:
                inversions.append(gap)
            else:
                survivors.append(gap)
        self.gaps = survivors

        if len(self.ltf_bars) >= 2 + 1:
            a, b, c = self.ltf_bars[-(2 + 1):]
            if c.low_r > a.high_r:
                self.gaps.append(Gap("long", a, b, c, a.high, c.low, a.high_r, c.low_r))
            elif c.high_r < a.low_r:
                self.gaps.append(Gap("short", a, b, c, c.high, a.low, c.high_r, a.low_r))

        # [X2] 只補最近已收盤 M15 之後開盤的已收盤 M1。
        if self.last_htf_close is not None and bar.start >= self.last_htf_close:
            if self.tail_high is None:
                self.tail_high = bar.high
                self.tail_high_r = bar.high_r
                self.tail_low = bar.low
                self.tail_low_r = bar.low_r
            else:
                self.tail_high = max(self.tail_high, bar.high)
                self.tail_high_r = max(self.tail_high_r, bar.high_r)
                self.tail_low = min(self.tail_low, bar.low)
                self.tail_low_r = min(self.tail_low_r, bar.low_r)
        return inversions

    def update_zone(self, bar, previous):
        """[D5] [D7] [F1] 先失效、再回踩，最後處理後續 MSS 跨越。"""
        zone = self.zone
        if zone is None or bar.end <= zone.bos.end:
            return
        direction = zone.sweep.direction
        ob = zone.sweep.ob
        invalid = bar.close_r < ob.low_r if direction == "long" else bar.close_r > ob.high_r
        if invalid:
            self.zone = None
            return
        if zone.retest is None:
            if bar.start >= zone.bos.end and bar.low_r <= ob.high_r and bar.high_r >= ob.low_r:
                zone.retest = bar
                zone.retest_previous = previous
                references = self.ltf_highs if direction == "long" else self.ltf_lows
                zone.locked_swing = references[-1] if references else None
            # [D5] [D7] [D9] 首次回踩本根不產生微觀事件。
            return
        if zone.mss is not None and bar.index > zone.mss.deadline:
            zone.mss = None
        if zone.locked_swing is None or previous is None:
            return
        level_r = zone.locked_swing.price_r
        # [D7] [E3] [E4] 鎖定價位的收盤跨越，前根包含相等，本根嚴格越過。
        crossed = (
            previous.close_r <= level_r and bar.close_r > level_r
            if direction == "long"
            else previous.close_r >= level_r and bar.close_r < level_r
        )
        if not crossed:
            return
        starts = self.ltf_lows if direction == "long" else self.ltf_highs
        start_swing = None
        for swing in reversed(starts):
            if (zone.retest.index <= swing.bar.index < bar.index
                    and swing.confirmed <= bar.end):
                start_swing = swing
                break
        start_bar = start_swing.bar if start_swing is not None else zone.retest
        zone.mss = Mss(bar, previous, start_bar, start_swing, bar.index + self.params["mss_fvg_wait"])

    def check_pending(self, bar):
        """[D9] 固定掛單快照的撤銷條件，等於缺口邊界時保留。"""
        pending = self.pending
        if pending.cancel_reason is not None or bar.index <= pending.signal_bar.index:
            return
        if self.zone is not pending.zone:
            pending.cancel_reason = "掛單所屬 OB 已替換或失效"
            return
        if pending.direction == "long":
            if bar.close_r < pending.gap.lower_r:
                pending.cancel_reason = "收盤低於掛單缺口下界"
            elif bar.high_r >= pending.target_r:
                pending.cancel_reason = "多方目標流動性已觸及"
        else:
            if bar.close_r > pending.gap.upper_r:
                pending.cancel_reason = "收盤高於掛單缺口上界"
            elif bar.low_r <= pending.target_r:
                pending.cancel_reason = "空方目標流動性已觸及"

    def conservative_gap(self):
        """[D6] [D7] [E3] [E4] 最新合格、仍存續且未提交的同向 FVG。"""
        zone = self.zone
        event = zone.mss
        if event is None:
            return None
        for gap in reversed(self.gaps):
            if (gap.direction == zone.sweep.direction and not gap.used_fvg
                    and gap.a.index >= event.start_bar.index
                    and gap.b.index <= event.bar.index
                    and gap.c.index <= event.deadline):
                return gap
        return None

    def aggressive_gap(self, bar, inversions):
        """[D8] [E5] [E6] 回踩之後本次判定有效的最新反穿事件。"""
        zone = self.zone
        if zone.retest is None or bar.index <= zone.retest.index:
            return None
        for gap in reversed(inversions):
            if gap.direction != zone.sweep.direction and not gap.used_ifvg:
                return gap
        return None

    def target_swing(self, direction, price_r):
        """[D2] [X1] [X2] 當前窗口內、盈利側、至今尚未觸及的最近 M15 擺點。"""
        swings = self.htf_highs if direction == "long" else self.htf_lows
        for swing in reversed(swings):
            if swing.touched:
                continue
            if direction == "long":
                if swing.price_r > price_r and (self.tail_high_r is None or self.tail_high_r < swing.price_r):
                    return swing
            elif swing.price_r < price_r and (self.tail_low_r is None or self.tail_low_r > swing.price_r):
                return swing
        return None

    def snapshot_bar(self, snapshot, prefix, bar):
        """[D1] 記錄已用資料，快照不參與信號判斷。"""
        if bar is None:
            return
        snapshot[f"{prefix}_open_time"] = str(bar.start) + "Z"
        snapshot[f"{prefix}_close_time"] = str(bar.end) + "Z"
        for name, raw, rounded in (
            ("open_px", bar.open_px, bar.open_r),
            ("high", bar.high, bar.high_r),
            ("low", bar.low, bar.low_r),
            ("close", bar.close, bar.close_r),
        ):
            snapshot[f"{prefix}_{name}"] = raw
            snapshot[f"{prefix}_{name}_r"] = rounded

    def snapshot_swing(self, snapshot, prefix, swing):
        """[D1] [D2] 保留擺點本身與實際參與嚴格極值比較的兩側價格。"""
        if swing is None:
            return
        snapshot[prefix] = swing.price
        snapshot[f"{prefix}_r"] = swing.price_r
        snapshot[f"{prefix}_close_time"] = str(swing.bar.end) + "Z"
        snapshot[f"{prefix}_confirmed_time"] = str(swing.confirmed) + "Z"
        for index, neighbor in enumerate(swing.neighbors):
            raw = neighbor.high if swing.side == "high" else neighbor.low
            rounded = neighbor.high_r if swing.side == "high" else neighbor.low_r
            snapshot[f"{prefix}_neighbor_{index}"] = raw
            snapshot[f"{prefix}_neighbor_{index}_r"] = rounded
            snapshot[f"{prefix}_neighbor_{index}_time"] = str(neighbor.end) + "Z"

    def entry_snapshot(self, ctx, bar, previous, gap, path, price, price_r, stop, stop_r, target):
        """[D1] 掛單時凍結所有判定價格的原值、取整值及事件來源。"""
        zone = self.zone
        sweep = zone.sweep
        ob = sweep.ob
        snapshot = {"path": path, "direction": sweep.direction}
        self.snapshot_bar(snapshot, "m1", bar)
        self.snapshot_bar(snapshot, "m1_prev", previous)
        # [F2] 當前與前根的買賣價原值及取整值。
        for prefix, candle in (("", bar), ("_prev", previous)):
            if candle is not None:
                snapshot[f"bid_close{prefix}"] = candle.bid_close
                snapshot[f"bid_close{prefix}_r"] = ctx.round_price(candle.bid_close)
                snapshot[f"ask_close{prefix}"] = candle.ask_close
                snapshot[f"ask_close{prefix}_r"] = ctx.round_price(candle.ask_close)
        self.snapshot_swing(snapshot, "sweep_h", sweep.high_swing)
        self.snapshot_swing(snapshot, "sweep_l", sweep.low_swing)
        self.snapshot_bar(snapshot, "sweep", sweep.bar)
        self.snapshot_bar(snapshot, "sweep_prev", sweep.previous)
        self.snapshot_bar(snapshot, "bos", zone.bos)
        self.snapshot_bar(snapshot, "bos_prev", zone.bos_previous)
        self.snapshot_bar(snapshot, "ob", ob)
        self.snapshot_bar(snapshot, "ob_prev", sweep.ob_previous)
        # [D4] 包括從最新候選至入選 OB 之間實際比較過的實體。
        for index, candle in enumerate(sweep.ob_checked):
            snapshot[f"ob_search_{index}_open_px"] = candle.open_px
            snapshot[f"ob_search_{index}_open_px_r"] = candle.open_r
            snapshot[f"ob_search_{index}_close"] = candle.close
            snapshot[f"ob_search_{index}_close_r"] = candle.close_r
        snapshot["segment_low"] = sweep.segment_low
        snapshot["segment_low_r"] = ctx.round_price(sweep.segment_low)
        snapshot["segment_high"] = sweep.segment_high
        snapshot["segment_high_r"] = ctx.round_price(sweep.segment_high)
        self.snapshot_bar(snapshot, "retest", zone.retest)
        self.snapshot_bar(snapshot, "retest_prev", zone.retest_previous)
        self.snapshot_swing(snapshot, "retest_locked_swing", zone.locked_swing)
        self.snapshot_bar(snapshot, "fvg_a", gap.a)
        self.snapshot_bar(snapshot, "fvg_b", gap.b)
        self.snapshot_bar(snapshot, "fvg_c", gap.c)
        snapshot["fvg_direction"] = gap.direction
        snapshot["fvg_lower"] = gap.lower
        snapshot["fvg_lower_r"] = gap.lower_r
        snapshot["fvg_upper"] = gap.upper
        snapshot["fvg_upper_r"] = gap.upper_r
        if path == "FVG":
            event = zone.mss
            self.snapshot_bar(snapshot, "mss", event.bar)
            self.snapshot_bar(snapshot, "mss_prev", event.previous)
            self.snapshot_bar(snapshot, "push_start", event.start_bar)
            self.snapshot_swing(snapshot, "push_start_swing", event.start_swing)
            snapshot["mss_level"] = zone.locked_swing.price
            snapshot["mss_level_r"] = zone.locked_swing.price_r
            snapshot["mss_level_prev"] = zone.locked_swing.price
            snapshot["mss_level_prev_r"] = zone.locked_swing.price_r
        snapshot["entry"] = price
        snapshot["entry_r"] = price_r
        snapshot["stop"] = stop
        snapshot["stop_r"] = stop_r
        snapshot["target"] = target.price
        snapshot["target_r"] = target.price_r
        self.snapshot_swing(snapshot, "target_swing", target)
        if sweep.direction == "long":
            snapshot["target_after_high"] = target.after_high
            snapshot["target_after_high_r"] = target.after_high_r
            if self.tail_high is not None:
                snapshot["target_tail_high"] = self.tail_high
                snapshot["target_tail_high_r"] = self.tail_high_r
        else:
            snapshot["target_after_low"] = target.after_low
            snapshot["target_after_low_r"] = target.after_low_r
            if self.tail_low is not None:
                snapshot["target_tail_low"] = self.tail_low
                snapshot["target_tail_low_r"] = self.tail_low_r
        return snapshot

    def submit_gap(self, ctx, bar, previous, gap, path):
        """[E7] [F2] [S1] [X2] [P1] 通過價格側檢查後提交一次固定回撤掛單。"""
        if self.htf_count < self.params["htf_window"] or self.ltf_count < self.params["ltf_window"]:
            return None
        zone = self.zone
        sweep = zone.sweep
        ob = sweep.ob
        direction = sweep.direction
        price = gap.lower + self.params["fvg_fraction"] * (gap.upper - gap.lower)
        price_r = ctx.round_price(price)
        buffer = self.params["stop_buffer"] * POINT_SIZE
        if direction == "long":
            stop = min(ob.low, sweep.segment_low) - buffer
        else:
            stop = max(ob.high, sweep.segment_high) + buffer
        stop_r = ctx.round_price(stop)
        target = self.target_swing(direction, price_r)
        if target is None:
            return None
        # [F2] 所有價格側判斷均使用引擎取整後的比較值。
        if direction == "long":
            valid = stop_r < price_r < target.price_r and price_r <= ctx.round_price(bar.ask_close)
        else:
            valid = target.price_r < price_r < stop_r and price_r >= ctx.round_price(bar.bid_close)
        if not valid:
            return None
        snapshot = self.entry_snapshot(ctx, bar, previous, gap, path, price, price_r, stop, stop_r, target)
        self.pending = Pending(zone, gap, direction, bar, target.price_r)
        # [D7] [D8] [E7] 提交即消耗該用途，拒單、撤單後也不重新提交。
        if path == "FVG":
            gap.used_fvg = True
            zone.mss = None
        else:
            gap.used_ifvg = True
        # [S1] [X1] [X2] 持倉期間由引擎按這些固定原始價格出場。
        # [P1] 倉位由平台基礎倉位乘 size_factor。
        return PlaceOrder(
            kind="limit", direction=direction, price=price, stop=stop, target=target.price,
            size_factor=self.params["size_factor"], indicators=snapshot,
        )

    def on_bar(self, ctx):
        # [D1] [D2] [D6] 所需數據表指定的最小回看根數，判定週期固定 M1。
        htf_frame = ctx.bars("M15", self.params["htf_window"] + 1)
        ltf_frame = ctx.bars("M1", self.params["ltf_window"] + 2)
        htf_new = self.collect_new(ctx, htf_frame, self.last_htf_close, self.htf_count)
        ltf_new = self.collect_new(ctx, ltf_frame, self.last_ltf_close, self.ltf_count)
        if not ltf_new:
            return None
        if ctx.order is None:
            self.pending = None

        htf_index = 0
        inversions = []
        previous = None
        for bar in ltf_new:
            # [D5] [D9] 按收盤時序更新 M15，然後更新這根 M1。
            new_zones = []
            while htf_index < len(htf_new) and htf_new[htf_index].end <= bar.end:
                new_zones.extend(self.advance_htf(htf_new[htf_index]))
                htf_index += 1
            if new_zones:
                # [D5] 最新掃掠優先，同一掃掠時刻取多方，替換時重置微觀狀態。
                self.zone = max(new_zones, key=lambda zone: (zone.sweep.bar.end, zone.sweep.direction == "long"))
            previous = self.ltf_bars[-1] if self.ltf_bars else None
            inversions = self.advance_ltf(bar)
            self.update_zone(bar, previous)
            # [D9] 持倉或掛單期間，當次存續或新生的 MSS 事件都結束。
            if ctx.position is not None or ctx.order is not None:
                if self.zone is not None:
                    self.zone.mss = None
            if ctx.order is not None:
                self.check_pending(bar)

        # [D9] 撤單優先且發出後結束本次判定，其他掛單保持既定快照。
        if ctx.order is not None:
            if self.pending.cancel_reason is not None:
                return CancelOrder(reason=self.pending.cancel_reason)
            return None
        # [S1] [X1] [X2] 持倉固定止損止盈交由引擎管理。
        if ctx.position is not None:
            return None
        # [D5] [F1] 必須有仍存續且已回踩的 OB。
        if self.zone is None or self.zone.retest is None:
            return None
        bar = ltf_new[-1]
        # [D7] [E3] [E4] [E7] 保守路徑先通過 F2 時優先使用。
        gap = self.conservative_gap()
        if gap is not None:
            instruction = self.submit_gap(ctx, bar, previous, gap, "FVG")
            if instruction is not None:
                return instruction
        # [D8] [E5] [E6] [E7] 反穿事件僅在本次判定有效。
        gap = self.aggressive_gap(bar, inversions)
        if gap is not None:
            return self.submit_gap(ctx, bar, previous, gap, "IFVG")
        return None
