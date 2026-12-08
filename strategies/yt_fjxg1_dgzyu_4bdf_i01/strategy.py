"""趨勢線突破矩形回踩與觸點分批出場。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "pivot_span": 2,
    "touch_min": 3,
    "touch_tolerance": 2,
    "doji_distance": 2,
    "wick_count": 3,
    "wick_ratio": 0.5,
    "doji_ratio": 0.1,
    "stop_buffer": 0.1,
    "first_exit_fraction": 0.5,
    "min_split_lots": 0.02,
    "reversal_progress": 0.5,
}
RANGES = {'doji_distance': (1, 3), 'doji_ratio': (0.05, 0.15), 'first_exit_fraction': (0.5, 0.65), 'pivot_span': (1, 3), 'reversal_progress': (0.5, 0.8), 'stop_buffer': (0.1, 0.5), 'touch_min': (3, 5), 'touch_tolerance': (1, 3), 'wick_count': (2, 4), 'wick_ratio': (0.45, 0.65)}

# [D1] EURUSD 的點值及報價最小間隔。這些單位和 M1 回看根數由規則單固定。
POINT_VALUE = float("0.0001")
QUOTE_INCREMENT = float("0.00001")
M1_LOOKBACK = int("60")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Hour:
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: Price
    high: Price
    low: Price
    close: Price


@dataclass(frozen=True)
class Pivot:
    index: int
    open_time: np.datetime64
    price: Price


@dataclass
class Trendline:
    first: Pivot
    second: Pivot
    slope: float
    count: int
    c: Pivot
    b: Pivot
    last_value: Price

    def at(self, index):
        return self.second.price.raw + self.slope * (index - self.second.index)


@dataclass(frozen=True)
class Box:
    direction: str
    upper: Price
    lower: Price
    c: Price
    b: Price
    breakout_snapshot: dict


@dataclass(frozen=True)
class Touch:
    open_time: np.datetime64
    close_time: np.datetime64
    price: Price
    previous_price: Price | None


def price(round_price, raw):
    return Price(float(raw), round_price(raw))


def quote_units(rounded):
    # [D1] 價格已由平台取整。轉為最小報價間隔的整數，避免相減破壞等值邊界。
    return int(np.rint(rounded / QUOTE_INCREMENT))


def record_prices(snapshot, **values):
    for name, value in values.items():
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def record_hour(snapshot, bar, suffix=""):
    record_prices(snapshot, **{
        f"mid_open{suffix}": bar.open_px,
        f"mid_high{suffix}": bar.high,
        f"mid_low{suffix}": bar.low,
        f"mid_close{suffix}": bar.close,
    })
    snapshot[f"h1_open_time{suffix}"] = str(bar.open_time)
    snapshot[f"h1_close_time{suffix}"] = str(bar.close_time)


def record_touch(snapshot, name, touch):
    if touch is None:
        return
    record_prices(snapshot, **{f"m1_{name}_quote": touch.price})
    if touch.previous_price is not None:
        record_prices(snapshot, **{f"m1_{name}_quote_prev": touch.previous_price})
    snapshot[f"m1_{name}_open_time"] = str(touch.open_time)
    snapshot[f"m1_{name}_close_time"] = str(touch.close_time)


class Strategy:
    title = "趨勢線突破矩形回踩與觸點分批出場"

    def __init__(self, **params):
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            if name not in RANGES:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
                continue

            lower, upper = RANGES[name]
            # 整數參數的範圍以整數標示，型別約束不隨調優後的預設值改變。
            integer_only = isinstance(lower, int)
            allowed_type = int if integer_only else (int, float)
            if isinstance(value, bool) or not isinstance(value, allowed_type):
                requirement = "整數" if integer_only else "數值"
                raise ValueError(f"{name} 必須為{requirement}，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間，收到 {value!r}")
            self.params[name] = value

        self.pivot_span = self.params["pivot_span"]
        self.touch_units = quote_units(self.params["touch_tolerance"] * POINT_VALUE)
        self.doji_units = quote_units(self.params["doji_distance"] * POINT_VALUE)
        self.stop_distance = self.params["stop_buffer"] * POINT_VALUE
        self.last_close_time = None
        self.index = -1
        self.pivots = {1: None, -1: None}
        self.lines = {1: [], -1: []}
        self.box = None
        self.retesting = False
        self.wick_count = 0
        self.trade_box = None
        self.c_touch = None
        self.b_touch = None
        self.lots_before_split = None

    def on_bar(self, ctx):
        # [D1] 根序只隨實際收盤的 H1 推進。
        if ctx.timeframe != "H1":
            return None
        span = self.pivot_span
        window = ctx.bars("H1", 2 * span + 1)
        if window.empty:
            return None
        closes_at = window["close_time"].to_numpy(dtype="datetime64[ns]")
        if self.last_close_time is not None and closes_at[-1] <= self.last_close_time:
            return None
        self.last_close_time = closes_at[-1]
        self.index += 1
        opens_at = window["open_time"].to_numpy(dtype="datetime64[ns]")
        bid_close = window["bid_close"].to_numpy()
        ask_close = window["ask_close"].to_numpy()
        mid = {
            "open_px": (window["bid_open"].to_numpy() + window["ask_open"].to_numpy()) / 2,
            "high": (window["bid_high"].to_numpy() + window["ask_high"].to_numpy()) / 2,
            "low": (window["bid_low"].to_numpy() + window["ask_low"].to_numpy()) / 2,
            "close": (bid_close + ask_close) / 2,
        }
        round_price = ctx.round_price

        def hour(offset):
            return Hour(opens_at[offset], closes_at[offset], price(round_price, mid["open_px"][offset]),
                        price(round_price, mid["high"][offset]), price(round_price, mid["low"][offset]),
                        price(round_price, mid["close"][offset]))

        current = hour(-1)
        previous = hour(-2) if len(window) > 1 else None
        position = ctx.position
        # [D4] [E2] 先檢查並淘汰舊線，再讓新分型更新下一根可用的線。
        breakout = self.advance_lines(round_price, current, previous, position is None)
        pivot_changes = self.confirm_pivots(round_price, mid, opens_at)

        if position is not None:
            # [E3] 有持倉時不建框。
            quote = bid_close[-1] if position.direction == "long" else ask_close[-1]
            return self.manage_position(ctx, current, previous, position, quote, pivot_changes)

        # [E7] [X2] 開倉未成交或倉位已結清時，舊出場狀態隨之終止。
        self.trade_box = None
        self.c_touch = None
        self.b_touch = None
        self.lots_before_split = None
        if breakout is not None:
            self.box = self.make_box(breakout, current, previous)
            self.retesting = False
            self.wick_count = 0
        if self.box is None:
            return None

        # [F1] [F2] 從建框當根查失效，優先於回踩及任何確認形態。
        box = self.box
        long = box.direction == "long"
        if long:
            invalid = current.high.rounded >= box.c.rounded or current.close.rounded < box.lower.rounded
        else:
            invalid = current.low.rounded <= box.c.rounded or current.close.rounded > box.upper.rounded
        if invalid:
            self.box = None
            self.retesting = False
            self.wick_count = 0
            return None
        if breakout is not None:  # [E1] [E3] 下一根才開始判回踩。
            return None
        entry_side = ask_close if long else bid_close
        return self.check_entry(round_price, current, previous, entry_side)

    def advance_lines(self, round_price, current, previous, flat):
        best = None
        best_rank = None
        tied = False
        for side, lines in self.lines.items():
            survivors = []
            for line in lines:
                current_value = price(round_price, line.at(self.index))
                if side * current.close.rounded >= side * current_value.rounded:
                    line.last_value = current_value
                    survivors.append(line)
                    continue

                # [E2] 穿線才可能突破。line.last_value 是上一根的線值。
                if not flat or previous is None or line.count < self.params["touch_min"]:
                    continue
                if side * previous.close.rounded < side * line.last_value.rounded:
                    continue
                rank = (line.c.index, line.second.index, line.first.index)
                if best_rank is None or rank > best_rank:
                    best = (side, line, current_value)
                    best_rank = rank
                    tied = False
                elif rank == best_rank and side != best[0]:
                    tied = True
            self.lines[side] = survivors  # [D4] 淘汰當前根收盤穿過的候選線。
        return None if tied else best

    def confirm_pivots(self, round_price, mid, opens_at):
        # [D2] 每類只確認當前窗口的中心根，嚴格排除等價的極值。
        span = self.pivot_span
        changes = {}
        if len(opens_at) < 2 * span + 1:
            return changes
        pivot_index = self.index - span
        close_window = None
        for side, field in ((1, "low"), (-1, "high")):
            levels = mid[field]
            pivot_price = price(round_price, levels[span])
            others = np.concatenate((levels[:span], levels[span + 1:]))
            if not all(side * pivot_price.rounded < side * round_price(level) for level in others):
                continue
            pivot = Pivot(pivot_index, opens_at[span], pivot_price)
            prior = self.pivots[side]
            changes[side] = (pivot, prior)
            self.pivots[side] = pivot

            # [D3] [D4] 既有候選只處理這次新確認的同類分型。
            survivors = []
            for line in self.lines[side]:
                projected = round_price(line.at(pivot.index))
                distance = abs(quote_units(pivot.price.rounded) - quote_units(projected))
                if (distance <= self.touch_units
                        and side * pivot.price.rounded > side * line.c.price.rounded):
                    line.b, line.c = line.c, pivot
                    line.count += 1
                    survivors.append(line)

            # [D4] 新線只用相鄰分型。逐根檢查從第二錨點到確認根的收盤。
            if prior is not None and side * pivot.price.rounded > side * prior.price.rounded:
                slope = (pivot.price.raw - prior.price.raw) / (pivot.index - prior.index)
                projected = [price(round_price, pivot.price.raw + slope * offset)
                             for offset in range(span + 1)]
                if close_window is None:
                    close_window = [round_price(level) for level in mid["close"][span:]]
                if all(side * close_px >= side * line_px.rounded
                       for close_px, line_px in zip(close_window, projected)):
                    survivors.append(Trendline(prior, pivot, slope, 2, pivot, prior, projected[-1]))
            self.lines[side] = survivors
        return changes

    def make_box(self, breakout, current, previous):
        # [E3] 只有前一根晚於 C 且影線越過趨勢線才納入。框沿用原價構造。
        side, line, current_value = breakout
        long = side == -1
        previous_extreme = previous.high if long else previous.low
        include_previous = (self.index - 1 > line.c.index
                            and -side * previous_extreme.rounded > -side * line.last_value.rounded)
        upper, lower = current.high, current.low
        if include_previous:
            upper = max(upper, previous.high, key=lambda level: level.raw)
            lower = min(lower, previous.low, key=lambda level: level.raw)
        snapshot = {
            "breakout_h1_index": self.index,
            "first_anchor_h1_index": line.first.index,
            "second_anchor_h1_index": line.second.index,
            "last_touch_h1_index": line.c.index,
            "previous_touch_h1_index": line.b.index,
            "touch_count": line.count,
            "box_includes_previous": include_previous,
        }
        record_hour(snapshot, current, "_breakout")
        record_hour(snapshot, previous, "_breakout_prev")
        record_prices(snapshot, trendline=current_value, trendline_prev=line.last_value,
                      first_anchor=line.first.price, second_anchor=line.second.price)
        return Box("long" if long else "short", upper, lower, line.c.price, line.b.price, snapshot)

    def check_entry(self, round_price, current, previous, entry_side):
        box = self.box
        long = box.direction == "long"
        direction = 1 if long else -1
        front = box.upper if long else box.lower
        back = box.lower if long else box.upper
        nearest = current.low if long else current.high

        # [E4] 接觸同一訪問區才延續回踩及拒絕計數。
        intersects = current.low.rounded <= box.upper.rounded and current.high.rounded >= box.lower.rounded
        distance = direction * (quote_units(nearest.rounded) - quote_units(front.rounded))
        if not (intersects or 0 < distance <= self.doji_units):
            self.retesting = False
            self.wick_count = 0
            return None
        if not self.retesting:
            if (direction * current.open_px.rounded < direction * front.rounded
                    and direction * previous.close.rounded < direction * front.rounded):
                return None
            self.retesting = True

        # [E5] [E6] 以取整後的報價間隔計算全幅、實體及影線。
        width = quote_units(current.high.rounded) - quote_units(current.low.rounded)
        if width <= 0:
            return None
        edge = min if long else max
        body_edge = edge(current.open_px.rounded, current.close.rounded)
        wick = direction * (quote_units(body_edge) - quote_units(nearest.rounded))
        wick_ratio = self.params["wick_ratio"]
        doji_ratio = self.params["doji_ratio"]
        wick_ok = (direction * current.close.rounded >= direction * front.rounded
                   and direction * nearest.rounded <= direction * front.rounded
                   and direction * body_edge >= direction * back.rounded
                   and wick >= width * wick_ratio)
        if wick_ok:
            self.wick_count += 1
        wick_confirmed = wick_ok and self.wick_count >= self.params["wick_count"]
        body = abs(quote_units(current.open_px.rounded) - quote_units(current.close.rounded))
        doji = body <= width * doji_ratio
        if not (wick_confirmed or doji):
            return None

        # [S1] [S2] [F3] 比較以取整值，交給引擎的初始止損使用框沿原價。
        stop = price(round_price, back.raw - direction * self.stop_distance)
        entry_quote = price(round_price, entry_side[-1])
        if not direction * stop.rounded < direction * entry_quote.rounded < direction * box.c.rounded:
            return None
        snapshot = dict(box.breakout_snapshot, wick_count=self.wick_count, wick_confirmed=wick_confirmed,
                        doji=doji, wick_count_min=self.params["wick_count"],
                        doji_distance_limit=self.params["doji_distance"] * POINT_VALUE)
        record_hour(snapshot, current)
        record_hour(snapshot, previous, "_prev")
        raw_width = current.high.raw - current.low.raw
        rounded_width = width * QUOTE_INCREMENT
        raw_wick = direction * (edge(current.open_px.raw, current.close.raw) - nearest.raw)
        record_prices(snapshot, box_upper=box.upper, box_lower=box.lower, c=box.c, b=box.b,
                      entry_quote=entry_quote, entry_quote_prev=price(round_price, entry_side[-2]), stop=stop,
                      box_distance=Price(direction * (nearest.raw - front.raw), distance * QUOTE_INCREMENT),
                      bar_range=Price(raw_width, rounded_width),
                      wick_length=Price(raw_wick, wick * QUOTE_INCREMENT),
                      wick_min=Price(raw_width * wick_ratio, rounded_width * wick_ratio),
                      body_length=Price(abs(current.open_px.raw - current.close.raw), body * QUOTE_INCREMENT),
                      doji_body_max=Price(raw_width * doji_ratio, rounded_width * doji_ratio))
        # [E7] [X1] [P1] 保存 C、B 並消耗框。以完整基礎倉位開倉，C 由市價分批處理。
        self.trade_box = box
        self.box = None
        self.retesting = False
        self.wick_count = 0
        return Open(box.direction, stop=stop.raw, size_factor=1, indicators=snapshot)

    def scan_targets(self, ctx, current, position):
        # [X2] 只看本 H1 且開倉後的已收盤 M1，取平倉側的高點或低點。
        bars = ctx.bars("M1", M1_LOOKBACK)
        if bars.empty:
            return None
        opens_at = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        closes_at = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = max(current.open_time, position.entry_time.to_datetime64())
        eligible = (opens_at >= start) & (closes_at <= current.close_time)
        long = position.direction == "long"
        column = "bid_high" if long else "ask_low"
        quotes = bars[column].to_numpy()[eligible]
        rounded = np.array([ctx.round_price(quote) for quote in quotes])
        starts, ends = opens_at[eligible], closes_at[eligible]
        direction = 1 if long else -1

        def first_touch(target):
            hits = np.flatnonzero(direction * rounded >= direction * target.rounded)
            if not len(hits):
                return None
            index = hits[0]
            prev = Price(float(quotes[index - 1]), float(rounded[index - 1])) if index > 0 else None
            return Touch(starts[index], ends[index], Price(float(quotes[index]), float(rounded[index])), prev)

        if self.c_touch is None:
            self.c_touch = first_touch(self.trade_box.c)
        if self.b_touch is None:
            self.b_touch = first_touch(self.trade_box.b)
        return starts, ends, quotes, rounded

    def manage_position(self, ctx, current, previous, position, quote, pivot_changes):
        box = self.trade_box
        direction = 1 if position.direction == "long" else -1
        native_target = position.target is not None
        minutes = None
        if not native_target:
            minutes = self.scan_targets(ctx, current, position)  # [X2]
        lots_before = self.lots_before_split
        split_filled = lots_before is not None and position.lots < lots_before  # [X2]

        progress = None
        reversal = False
        if split_filled and previous is not None:
            # [X4] 上一根先進入 C 到 B 的指定進度區，當前收盤再穿過反向極值。
            progress = price(ctx.round_price, box.c.raw + self.params["reversal_progress"] * (box.b.raw - box.c.raw))
            extreme = previous.low if direction == 1 else previous.high
            reversal = (direction * progress.rounded <= direction * previous.close.rounded < direction * box.b.rounded
                        and direction * current.close.rounded < direction * extreme.rounded)

        # [X3] 全平優先於分批，其次才修改。B 未安裝前一旦觸及即全平。
        reason = None
        fraction = 1
        if not native_target and self.b_touch is not None:
            reason = "B 觸價"
        elif lots_before is not None and not split_filled:
            reason = "C 分批未成交"
        elif reversal:
            reason = "B 前回轉"
        elif not split_filled and self.c_touch is not None:
            if position.lots < self.params["min_split_lots"]:
                reason = "C 觸價且手數不足以分批"
            else:
                reason = "C 觸價分批"
                fraction = self.params["first_exit_fraction"]
                self.lots_before_split = position.lots

        if reason is not None:
            snapshot = {"lots": position.lots, "lots_before_split": lots_before,
                        "min_split_lots": self.params["min_split_lots"], "native_b_target": native_target,
                        "entry_time": str(position.entry_time), "split_filled": split_filled}
            record_hour(snapshot, current)
            if previous is not None:
                record_hour(snapshot, previous, "_prev")
            record_prices(snapshot, c=box.c, b=box.b)
            if progress is not None:
                record_prices(snapshot, reversal_progress_price=progress)
            record_touch(snapshot, "c", self.c_touch)
            record_touch(snapshot, "b", self.b_touch)
            if minutes is not None:
                snapshot["m1_compared"] = [
                    {"open_time": str(start), "close_time": str(end), "price": float(raw), "price_r": float(rounded)}
                    for start, end, raw, rounded in zip(*minutes)
                ]
            return Close(reason, indicators=snapshot, fraction=fraction)

        if not split_filled:
            return None
        target = None if native_target else box.b.raw  # [X3] 可在引擎尚未接受時重試。
        stop = self.trailing_stop(ctx.round_price, position, quote, direction, pivot_changes)
        if stop is not None or target is not None:
            return Modify(stop=stop, target=target)  # [X3] 同根只送一條修改指令。
        return None

    def trailing_stop(self, round_price, position, quote, direction, pivot_changes):
        # [S3] [S4] 只用這根新確認且在 C 觸價後形成的順向分型。
        if direction not in pivot_changes:
            return None
        pivot, prior = pivot_changes[direction]
        if (prior is None or pivot.open_time < self.c_touch.close_time
                or direction * pivot.price.rounded <= direction * prior.price.rounded):
            return None
        stop = pivot.price.raw - direction * self.stop_distance
        if direction * round_price(position.stop) < direction * round_price(stop) < direction * round_price(quote):
            return stop
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
