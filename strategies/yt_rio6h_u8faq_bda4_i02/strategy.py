"""XAUUSD 回調入場與均值回歸分批退出。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr, rsi, sma


DEFAULTS = {
    "mode": 1,
    "signal_frame": 1,
    "trend_period": 200,
    "rsi_period": 2,
    "rsi_entry": 10,
    "rsi_exit": 70,
    "delay_bars": 12,
    "first_share": 0.50,
    "use_profit": False,
    "profit_atr": 0.5,
    "atr_period": 14,
    "stop_atr": 3.0,
    "guard_atr": 10.0,
    "ibs_entry": 0.25,
    "vol_period": 5,
    "vol_ratio": 1.0,
    "long_window": 2,
    "long_count": 1,
    "short_window": 5,
    "short_count": 2,
    "streak": 3,
}
RANGES = {
    "mode": (1, 4),
    "signal_frame": (1, 3),
    "trend_period": (150, 250),
    "rsi_period": (2, 4),
    "rsi_entry": (5, 20),
    "rsi_exit": (60, 80),
    "delay_bars": (6, 20),
    "first_share": (0.30, 0.70),
    "use_profit": (False, True),
    "profit_atr": (0.25, 1.0),
    "atr_period": (10, 20),
    "stop_atr": (2.5, 3.0),
    "guard_atr": (8.0, 12.0),
    "ibs_entry": (0.15, 0.35),
    "vol_period": (3, 8),
    "vol_ratio": (1.0, 1.3),
    "long_window": (2, 5),
    "long_count": (1, 2),
    "short_window": (3, 5),
    "short_count": (1, 3),
    "streak": (2, 5),
}

# [D1] 模式與交易週期的固定編碼。判定週期始終是 M1。
MODE_A, MODE_B, FILTERED, ORIGINAL = 1, 2, 3, 4
FRAMES = ("D1", "H4", "H1")
NY_CLOSE_HOUR = 17  # [D2]
RSI_SCALE = 100  # [D4]
MIN_LOTS = 0.01  # [P3] XAUUSD 的最小手數與手數步長相同，單位為手。


def midpoint(bars, field):
    # [D3] 各欄分別取中間價，保留原值。
    bid = bars["bid_" + field].to_numpy()
    ask = bars["ask_" + field].to_numpy()
    return (bid + ask) / 2


def rounded(ctx, value):
    # [D3] [D4] 缺值不通過大小比較。
    return ctx.round_price(float(value)) if math.isfinite(value) else math.nan


def snapshot(ctx, values):
    # [D3] 只在發出指令時生成核對用的副本。
    result = {}
    for name, value in values.items():
        valid = math.isfinite(value)
        result[name] = float(value) if valid else None
        result[name + "_r"] = ctx.round_price(float(value)) if valid else None
    return result


class Strategy:
    title = "XAUUSD 回調入場與均值回歸分批退出"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            value = p[name]
            if name == "use_profit":
                if not isinstance(value, bool):
                    raise ValueError("use_profit 必須是布林值")
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")
            if not lo <= value <= hi:
                raise ValueError(f"{name} 超出範圍 {lo}–{hi}")
            if isinstance(lo, int):
                if int(value) != value:
                    raise ValueError(f"{name} 必須是整數")
                p[name] = int(value)
            else:
                p[name] = float(value)

        self.params = p
        self.mode = p["mode"]  # [D1]
        self.frame = FRAMES[p["signal_frame"] - 1]
        self.last_check = None  # [D2]
        self.entry_time = None  # [D8]
        self.held = 0
        self.open_check_after = None  # [X7]
        self.signal_atr = None  # [X5]
        self.first_live = False  # [P2]
        self.delayed_live = False
        self.pending_part = None  # [P3]
        self.request_lots = 0

    def sync_position(self, pos):
        # [D8] [P3] 依實際成交更新。未成交的開倉也不保留訊號 ATR。
        if pos is None:
            if self.entry_time is not None or self.signal_atr is not None:
                self.entry_time = None
                self.held = 0
                self.open_check_after = None
                self.signal_atr = None
                self.first_live = False
                self.delayed_live = False
                self.pending_part = None
                self.request_lots = 0
            return
        if self.entry_time is None:
            self.entry_time = pos.entry_time
            self.first_live = self.mode == MODE_A  # [P2]
            self.delayed_live = self.mode == MODE_A
        if self.pending_part is not None:
            if pos.lots < self.request_lots:  # [P3] 未減倉則兩份狀態不變。
                if self.pending_part == "first":
                    self.first_live = False
                else:
                    self.delayed_live = False
            self.pending_part = None
            self.request_lots = 0

    def new_close(self, ctx):
        # [D2] 使用平台按交易時段形成的實際 K 線，休市期間不補根。
        now = ctx.now
        previous = self.last_check
        if self.frame == "D1":
            now = now.tz_convert("America/New_York")
            self.last_check = now
            # 同一天未跨越紐約日界，無需向平台重取日線。
            if previous is not None and previous.date() == now.date():
                if not previous.hour < NY_CLOSE_HOUR <= now.hour:
                    return None
        else:
            self.last_check = now
        latest = ctx.bars(self.frame, 1)
        if len(latest) == 0:
            return None
        stamp = latest["close_time"].array[-1]
        if previous is None:
            return stamp if stamp == now else None
        return stamp if previous < stamp <= now else None

    def on_bar(self, ctx):
        pos = ctx.position
        self.sync_position(pos)
        previous = self.last_check
        stamp = self.new_close(ctx)  # [D2]
        if pos is None:
            if stamp is None or ctx.order is not None:  # [F8]
                return None
            return self.entry(ctx)  # [E7] 不追補已被新根取代的訊號。

        # [F7] [F8] [X9] 持倉時只處理出場，不同時反手。
        if stamp is not None and stamp > self.entry_time:
            # [D2] 相鄰兩次 M1 判定間沒有其他 M1。若本分鐘恰好收完
            # 一根，缺口內還可能收完上一分鐘所屬的一根，不計空時段。
            count = 1
            if (previous is not None and stamp == ctx.now
                    and stamp - previous > np.timedelta64(1, "m")):
                times = ctx.bars(self.frame, 2)["close_time"].array
                if len(times) == 2 and times[-2] > max(previous, self.entry_time):
                    count = 2
            if self.mode == MODE_B:
                self.held += count  # [D8]
                self.open_check_after = stamp  # [X7] 先計滿所有已收盤根，再判斷期限。
            else:
                action = None
                for offset in reversed(range(count)):
                    self.held += 1  # [D8] 入場所在根收盤才計滿第一根。
                    if action is None:  # [X9] 每次判定最多發出一條平倉指令。
                        if self.mode == MODE_A:
                            action = self.close_a(ctx, pos, offset)
                        else:
                            action = self.close_v(ctx, pos, offset)
                return action
        if self.mode == MODE_B and self.open_check_after is not None:
            return self.close_b(ctx, pos)
        return None

    def rsi_pair(self, close):
        # [D4] 兩值共用同一固定窗口及最初一段變化的算術平均種子。
        count = self.params["trend_period"]
        if len(close) < count or not np.isfinite(close[-count:]).all():
            return math.nan, math.nan
        series = rsi(close[-count:], self.params["rsi_period"])
        return series[-1], series[-2]

    def entry_a(self, ctx, close, values):
        p = self.params
        current, previous = self.rsi_pair(close)
        average = sma(close, p["trend_period"])[-1]  # [D4]
        lower, upper = p["rsi_entry"], RSI_SCALE - p["rsi_entry"]
        values.update(rsi=current, rsi_prev=previous, sma=average,
                      rsi_entry=lower, rsi_short_entry=upper)
        c, trend = rounded(ctx, close[-1]), rounded(ctx, average)
        curr, prev = rounded(ctx, current), rounded(ctx, previous)
        down = prev >= ctx.round_price(lower) > curr  # [E1]
        up = prev <= ctx.round_price(upper) < curr  # [E2]
        allow_long = c > trend  # [F1]
        allow_short = c < trend  # [F2]
        return down and allow_long, up and allow_short

    def entry_b(self, ctx, high, low, close, expanding, values):
        if high == low:  # [D6] 僅分母判零使用原值。
            return False, False
        ibs = (close - low) / (high - low)  # [D5]
        lower = self.params["ibs_entry"]
        upper = 1 - lower
        values.update(ibs=ibs, ibs_entry=lower, ibs_short_entry=upper)
        value = rounded(ctx, ibs)
        buy = value < ctx.round_price(lower)  # [E3]
        sell = value > ctx.round_price(upper)  # [E4]
        return buy and expanding, sell and expanding  # [F3]

    def entry_v(self, ctx, high, low, close, expanding, values):
        p = self.params
        if self.mode == ORIGINAL:
            down_n = up_n = down_min = up_min = p["streak"]  # [E5] [E6]
        else:
            down_n, up_n = p["long_window"], p["short_window"]
            down_min, up_min = p["long_count"], p["short_count"]

        # [D7] 陣列從舊到新。各方向只檢查自己需要的高低價窗口。
        length = max(down_n, up_n) + 1
        highs = high[-length:]
        lows = low[-length:]
        h = np.array([rounded(ctx, x) for x in highs])
        l = np.array([rounded(ctx, x) for x in lows])
        for i in range(len(h)):
            suffix = "" if i == 0 else "_prev" if i == 1 else f"_prev{i}"
            values["high" + suffix] = highs[-1 - i]
            values["low" + suffix] = lows[-1 - i]
        valid = np.isfinite(h) & np.isfinite(l)
        down = (h[1:] < h[:-1]) & (l[1:] < l[:-1])
        up = (h[1:] > h[:-1]) & (l[1:] > l[:-1])
        falls = int(down[-down_n:].sum())
        rises = int(up[-up_n:].sum())
        values.update(down_count=falls, up_count=rises, down_min=down_min, up_min=up_min)
        buy = valid[-down_n - 1:].all() and falls >= down_min  # [E5]
        sell = valid[-up_n - 1:].all() and rises >= up_min  # [E6]
        if self.mode == FILTERED:  # [F4]
            average = sma(close, p["trend_period"])[-1]  # [D4]
            values["sma"] = average
            buy = buy and expanding  # [F5]
            sell = sell and rounded(ctx, close[-1]) < rounded(ctx, average)  # [F6]
        return buy, sell

    def entry(self, ctx):
        # [D1] [D4] 各模式只取適用窗口。短窗條件不受長窗預熱影響。
        p = self.params
        need = p["atr_period"] + 1
        if self.mode in (MODE_A, FILTERED):
            need = max(need, p["trend_period"])
        if self.mode in (MODE_B, FILTERED):
            need = max(need, p["vol_period"] + 1)
        if self.mode == FILTERED:
            need = max(need, p["long_window"] + 1, p["short_window"] + 1)
        if self.mode == ORIGINAL:
            need = max(need, p["streak"] + 1)
        bars = ctx.bars(self.frame, need)
        if len(bars) < p["atr_period"] + 1:  # [S2] [S3]
            return None
        high, low, close = (midpoint(bars, key) for key in ("high", "low", "close"))
        base = atr(high, low, close, p["atr_period"])  # [D4]
        if not math.isfinite(base):
            return None
        values = dict(atr=base, close=close[-1], close_prev=close[-2],
                      high=high[-1], low=low[-1], high_prev=high[-2], low_prev=low[-2])
        expanding = False
        if self.mode in (MODE_B, FILTERED):
            short_atr = atr(high, low, close, p["vol_period"])
            threshold = p["vol_ratio"] * base
            expanding = rounded(ctx, short_atr) > rounded(ctx, threshold)  # [F5]
            values.update(short_atr=short_atr, vol_threshold=threshold)

        if self.mode == MODE_A:
            buy, sell = self.entry_a(ctx, close, values)
        elif self.mode == MODE_B:
            buy, sell = self.entry_b(ctx, high[-1], low[-1], close[-1], expanding, values)
        else:
            buy, sell = self.entry_v(ctx, high, low, close, expanding, values)
        if buy == sell:  # [E7] [F8] 兩向皆通過或皆未通過。
            return None

        # [S1] 僅在開倉時設定一個涵蓋整筆持倉的原值止損。
        # [S3] B 和 V01 使用保護倍數，其餘算法相同。
        multiple = p["stop_atr"] if self.mode == MODE_A else p["guard_atr"]
        distance = base * multiple  # [S2]
        side = "ask_close" if buy else "bid_close"
        reference = float(bars[side].to_numpy()[-1])
        stop = reference - distance if buy else reference + distance
        if not (rounded(ctx, distance) > 0 and rounded(ctx, stop) > 0):
            return None
        values[side] = reference
        values.update(stop_distance=distance, stop=stop, zero=0)
        snap = snapshot(ctx, values)
        snap.update(mode=self.mode, signal_frame=self.frame, atr_method="sma")
        if self.mode == MODE_A:
            snap.update(rsi_seed="sma_wilder", rsi_window=p["trend_period"])
            if p["use_profit"]:
                self.signal_atr = base  # [X5]
        # [P1] [E7] [X9] 平台基礎倉位，不指定止盈。
        return Open("long" if buy else "short", stop=stop, indicators=snap)

    def exit_window(self, ctx, width, offset):
        # [D2] [D4] 缺口中較早收盤的根須排除其後的資料，窗口本身不變。
        bars = ctx.bars(self.frame, width + offset)
        return bars.head(-offset) if offset else bars

    def close_a(self, ctx, pos, offset):
        p = self.params
        check_rsi = self.first_live and not p["use_profit"]  # [X5]
        check_delay = self.delayed_live and self.held >= p["delay_bars"]  # [X4]
        if not self.first_live and not check_delay:
            return None
        bars = self.exit_window(ctx, p["trend_period"] if check_rsi else 1, offset)
        is_long = pos.direction == "long"
        values = dict(held=self.held, delay_bars=p["delay_bars"], lots=pos.lots)
        first = delayed = False
        if check_rsi:
            close = midpoint(bars, "close")
            current, previous = self.rsi_pair(close)
            threshold = p["rsi_exit"] if is_long else RSI_SCALE - p["rsi_exit"]
            values.update(rsi=current, rsi_prev=previous, rsi_exit=threshold)
            if is_long:
                first = rounded(ctx, current) > ctx.round_price(threshold)  # [X1]
            else:
                first = rounded(ctx, current) < ctx.round_price(threshold)  # [X2]

        if check_delay or (self.first_live and p["use_profit"]):
            # [D8] 僅使用剩餘持倉的實際成本與可平倉側收盤價。
            side = "bid_close" if is_long else "ask_close"
            price = float(bars[side].to_numpy()[-1])
            cost = pos.entry_price
            values[side] = price
            values["entry_price"] = cost
            if self.first_live and p["use_profit"] and self.signal_atr is not None:
                # [X3] [X5] 門檻使用入場訊號根的原始 ATR。
                profit = price - cost if is_long else cost - price
                minimum = self.signal_atr * p["profit_atr"]
                first = rounded(ctx, profit) >= rounded(ctx, minimum)
                values.update(profit=profit, profit_threshold=minimum, signal_atr=self.signal_atr)
            if check_delay:  # [X4] 直接比較兩個取整價，與首份獨立。
                quote, entry = rounded(ctx, price), rounded(ctx, cost)
                delayed = quote > entry if is_long else quote < entry
        if not (first or delayed):
            return None

        # [P2] [P3] 同時觸發、只剩一份或無法拆分時全平。
        fraction = 1.0
        if self.first_live and self.delayed_live and first != delayed:
            share = p["first_share"] if first else 1 - p["first_share"]
            values.update(share=share, min_lots=MIN_LOTS, split_min=2 * MIN_LOTS,
                          requested_lots=share * pos.lots)
            if pos.lots >= 2 * MIN_LOTS:
                # 引擎按步長向下取整，申請不足最小手時提高至一手數步長。
                fraction = max(share, MIN_LOTS / pos.lots)
                self.pending_part = "first" if first else "delayed"
                self.request_lots = pos.lots
        values["fraction"] = fraction
        snap = snapshot(ctx, values)
        snap.update(first_triggered=first, delayed_triggered=delayed,
                    first_live=self.first_live, delayed_live=self.delayed_live)
        if check_rsi:
            snap.update(rsi_seed="sma_wilder", rsi_window=p["trend_period"])
        if "signal_atr" in values:
            snap["atr_method"] = "sma"
        reason = "兩份同時退出" if first and delayed else "首份退出" if first else "延遲份額退出"
        return Close(reason, fraction=fraction, indicators=snap)  # [X5] [X9]

    def close_b(self, ctx, pos):
        # [X6] [X7] 第二根收盤強制退出優先，無需價格或指標。
        values = dict(held=self.held, time_limit=2)
        if self.held >= 2:
            return Close("第二根收盤限時退出", indicators=snapshot(ctx, values))
        if ctx.now <= self.open_check_after:
            return None
        minute = ctx.bars("M1", 1)
        if len(minute) == 0:
            return None
        opened = minute["open_time"].array[-1]
        if opened < self.open_check_after:
            return None
        first_end = self.open_check_after
        self.open_check_after = None  # [X7] 首次符合時間條件即用掉本次檢查。
        is_long = pos.direction == "long"
        side = "bid_open" if is_long else "ask_open"  # [D8]
        price = float(minute[side].to_numpy()[-1])
        quote, entry = rounded(ctx, price), rounded(ctx, pos.entry_price)
        profitable = quote > entry if is_long else quote < entry
        if not profitable:
            return None
        values[side] = price
        values["entry_price"] = pos.entry_price
        snap = snapshot(ctx, values)
        snap.update(first_close_time=str(first_end), m1_open_time=str(opened))
        return Close("第二根開盤嚴格浮盈", indicators=snap)  # [X9]

    def close_v(self, ctx, pos, offset):
        # [X8] 從入場根收盤起，僅比較當根收盤與前根相應極值。
        bars = self.exit_window(ctx, 2, offset)
        if len(bars) < 2:
            return None
        is_long = pos.direction == "long"
        field = "high" if is_long else "low"
        close = midpoint(bars, "close")
        extreme = midpoint(bars, field)
        price, boundary = rounded(ctx, close[-1]), rounded(ctx, extreme[-2])
        crossed = price > boundary if is_long else price < boundary
        if not crossed:
            return None
        values = dict(close=close[-1], close_prev=close[-2], held=self.held)
        values[field] = extreme[-1]
        values[field + "_prev"] = extreme[-2]
        return Close("收盤越過前根極值", indicators=snapshot(ctx, values))  # [X9]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
