"""XAUUSD 亞洲盤 FVG 順勢／反轉結構入場策略：按 strategies/yt_nc8_iqmsiyw_3c17_i01/規則單.md 實現，規則編號見註釋。

說明：
- 判定週期 M5；M15 只用來找紐約盤區間、參考價 R 與 M15 缺口。
- 這一晚的固定數據（紐約高低、中點、參考價 R、方向）在這一晚第一次判定時由當時的 M15 已收盤 K 線算出，之後整晚沿用。
- 取整後的價格只用於比較；止損價與止盈價用中間價原值，不取整。
"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {
    "asia_open_hour": 20,
    "asia_end_hour": 3,
    "ny_start_hour": 8,
    "ny_end_hour": 17,
    "m15_lookback": 96,
    "m15_fvg_age": 32,
    "m5_fvg_age": 12,
    "zone_touch_bars": 12,
    "stop_buffer": 50,
    "min_rr": 1.0,
}
FIXED = ("asia_open_hour", "ny_start_hour", "ny_end_hour", "m15_lookback", "min_rr")
RANGES = {"asia_end_hour": (1, 5), "m15_fvg_age": (16, 96), "m5_fvg_age": (6, 36),
          "zone_touch_bars": (6, 36), "stop_buffer": (0, 200)}

TZ_NAME = "America/New_York"          # [D1] 所有鐘點用紐約時間
POINT = 0.01                          # 基本信息：1 點 = 0.01 價格（config/symbols.yaml 的 pip_size）
FIELDS = ("open", "high", "low", "close")
IO, IH, IL, IC = range(len(FIELDS))
NS_DTYPE = "datetime64[ns]"
GAP_BARS = len(("b1", "b2", "b3"))    # [D5] 一個缺口由連續三根 K 線構成（所需數據表的「+ 3」）


def local_fields(ts):
    """時間戳換成紐約本地的（日序號, 時, 分）。"""
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    t = ts.tz_convert(TZ_NAME)
    return t.toordinal(), t.hour, t.minute


class Strategy:
    title = "XAUUSD 亞洲盤 FVG 順勢／反轉結構入場策略"
    param_labels = {
        "asia_open_hour": "亞洲盤開盤鐘點（紐約時間）", "asia_end_hour": "亞洲時段結束鐘點（紐約時間，次日，含）",
        "ny_start_hour": "紐約盤起始鐘點（含）", "ny_end_hour": "紐約盤結束鐘點（不含）",
        "m15_lookback": "M15 回看根數", "m15_fvg_age": "M15 缺口有效根數", "m5_fvg_age": "M5 缺口 b3 到 C 最多間隔根數",
        "zone_touch_bars": "區域觸及窗口（M5 根數）", "stop_buffer": "止損緩衝（點）", "min_rr": "最低盈虧比",
    }
    indicator_labels = {
        "close": "C 收盤（原值）", "close_r": "C 收盤（取整）", "close_prev": "W 收盤（原值）",
        "close_prev_r": "W 收盤（取整）", "open": "C 開盤（原值）", "open_r": "C 開盤（取整）",
        "open_prev": "W 開盤（原值）", "open_prev_r": "W 開盤（取整）", "high": "C 最高（原值）",
        "high_r": "C 最高（取整）", "high_prev": "W 最高（原值）", "high_prev_r": "W 最高（取整）",
        "low": "C 最低（原值）", "low_r": "C 最低（取整）", "low_prev": "W 最低（原值）",
        "low_prev_r": "W 最低（取整）", "gap_lower": "缺口下沿（原值）", "gap_lower_r": "缺口下沿（取整）",
        "gap_upper": "缺口上沿（原值）", "gap_upper_r": "缺口上沿（取整）", "ny_high": "紐約高（原值）",
        "ny_high_r": "紐約高（取整）", "ny_low": "紐約低（原值）", "ny_low_r": "紐約低（取整）",
        "ny_mid": "紐約中點（原值）", "ny_mid_r": "紐約中點（取整）", "asia_ref": "參考價 R（原值）",
        "asia_ref_r": "參考價 R（取整）", "stop": "止損價", "target": "止盈價", "stop_r": "止損價（取整）",
        "target_r": "止盈價（取整）", "reward_r": "止盈距離（取整）", "risk_r": "止損距離（取整）",
        "zone_a": "區域 A 被觸及（1/0）", "zone_b": "區域 B 被觸及（1/0）", "zone_b_lower_r": "命中的 M15 缺口下沿（取整）",
        "zone_b_upper_r": "命中的 M15 缺口上沿（取整）", "pattern_a": "形態 A（1）或形態 B（0）",
        "gap_age": "b3 到 C 的間隔根數",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_nc8_iqmsiyw_3c17_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if isinstance(default, int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if name in FIXED:
                if v != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {v}")
            else:
                lo, hi = RANGES[name]
                if not lo <= v <= hi:
                    raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 這一晚的固定數據（只由已看到的 M15 數據算出）
        self.night_key = None          # 這一晚開始日的日序號
        self.night_dir = None          # "long" / "short" / None
        self.night_open_ns = None      # 這一晚開盤時刻（UTC 納秒）
        self.ny_high_raw = 0.0
        self.ny_low_raw = 0.0
        self.ny_high_r = 0.0
        self.ny_low_r = 0.0
        self.ny_mid_r = 0.0
        self.ref_raw = 0.0
        self.ref_r = 0.0
        # M15 缺口（區域 B）：隨最新一根已收盤 M15 更新
        self.m15_key = None
        self.m15_bull = []
        self.m15_bear = []
        # 取整緩存：已收盤 K 線的值不會變，按收盤時刻記住取整結果
        self.rc5 = {}
        self.rc15 = {}

    # ---------- 輔助 ----------
    def mid_rows(self, b):
        """中間價 OHLC 原值，列順序同 FIELDS。"""
        return np.column_stack([(b["bid_" + f].to_numpy() + b["ask_" + f].to_numpy()) / 2 for f in FIELDS])

    def round_rows(self, ctx, raw, close_ns, cache):
        """逐值取整（[D1]），結果按收盤時刻緩存。"""
        out = np.empty(raw.shape)
        for i in range(len(raw)):
            key = int(close_ns[i])
            v = cache.get(key)
            if v is None:
                v = tuple(ctx.round_price(float(x)) for x in raw[i])
                cache[key] = v
            out[i] = v
        return out

    def night_of(self, open_t, close_t):
        """C 所在的這一晚開始日序號；不在任何一晚的交易時段內返回 None。"""
        p = self.params
        od, oh, om = local_fields(open_t)
        cd, ch, cm = local_fields(close_t)
        for sd in (od, od - 1):                                                    # [D3]
            starts_ok = (od - sd, oh, om) >= (0, p["asia_open_hour"], 0)           # [D2] [D3] C 開盤不早於開盤時刻
            ends_ok = (cd - sd, ch, cm) <= (1, p["asia_end_hour"], 0)              # [D3] C 收盤不晚於結束時刻
            if starts_ok and ends_ok:
                return sd
        return None

    def init_night(self, ctx, b15, sd):
        """這一晚的紐約盤區間與方向研判（[D3] [D4] [D6]）。"""
        p = self.params
        self.night_key = sd
        self.night_dir = None
        n = len(b15)
        opens = b15["open_time"].tolist()
        closes = b15["close_time"].tolist()
        close_ns = b15["close_time"].to_numpy(dtype=NS_DTYPE).astype("int64")
        raw = self.mid_rows(b15)
        rnd = self.round_rows(ctx, raw, close_ns, self.rc15)
        ref_i = None
        sess = []
        for i in range(n):
            od, oh, om = local_fields(opens[i])
            cd, ch, cm = local_fields(closes[i])
            end_rel = (cd - sd, ch, cm)
            if end_rel == (0, p["asia_open_hour"], 0):                             # [D6] R：收盤時刻等於這一晚開盤時刻
                ref_i = i
            in_ny = p["ny_start_hour"] <= oh < p["ny_end_hour"]                    # [D3] 紐約盤：開盤鐘點在 [8, 17)
            if in_ny and od <= sd and end_rel <= (0, p["asia_open_hour"], 0):      # [D3] 日期與收盤時刻條件
                sess.append((od, i))
        if ref_i is None or not sess:                                              # [D3] [D6] 找不到則這一晚不交易
            return
        day = max(od for od, _ in sess)                                            # [D3] 最近一個有 K 線的紐約盤
        idxs = [i for od, i in sess if od == day]
        hi_r = rnd[idxs, IH]
        lo_r = rnd[idxs, IL]
        hi_pos = int(np.argmax(hi_r))                                              # [D4] 並列取最早
        lo_pos = int(np.argmin(lo_r))                                              # [D4] 並列取最早
        self.ny_high_r = float(hi_r[hi_pos])
        self.ny_low_r = float(lo_r[lo_pos])
        self.ny_high_raw = float(raw[idxs[hi_pos], IH])
        self.ny_low_raw = float(raw[idxs[lo_pos], IL])
        self.ny_mid_r = ctx.round_price((self.ny_high_r + self.ny_low_r) / 2)      # [D4] 紐約中點
        self.ref_raw = float(raw[ref_i, IC])
        self.ref_r = float(rnd[ref_i, IC])
        self.night_open_ns = int(close_ns[ref_i])
        if lo_pos > hi_pos and self.ref_r > self.ny_mid_r:                         # [D6] 多頭研判
            self.night_dir = "long"
        elif hi_pos > lo_pos and self.ref_r < self.ny_mid_r:                       # [D6] 空頭研判
            self.night_dir = "short"

    def refresh_m15(self, ctx, b15):
        """登記有效的 M15 缺口（[D5] [D8]）；只在出現新的已收盤 M15 時重算。"""
        p = self.params
        close_ns = b15["close_time"].to_numpy(dtype=NS_DTYPE).astype("int64")
        key = int(close_ns[-1])
        if key == self.m15_key:
            return
        self.m15_key = key
        age = p["m15_fvg_age"]
        m = min(len(b15), age + 2)
        raw = self.mid_rows(b15)[-m:]
        rnd = self.round_rows(ctx, raw, close_ns[-m:], self.rc15)
        hi, lo, cl = rnd[:, IH], rnd[:, IL], rnd[:, IC]
        bull = []
        bear = []
        for k in range(max(2, m - age), m):                                        # [D8] b3 是最近 m15_fvg_age 根之一
            after = cl[k + 1:]
            if hi[k - 2] < lo[k]:                                                  # [D5] 看漲缺口
                if not (after < hi[k - 2]).any():                                  # [D8] b3 之後沒有收盤低於下沿
                    bull.append((float(hi[k - 2]), float(lo[k])))
            elif lo[k - 2] > hi[k]:                                                # [D5] 看跌缺口
                if not (after > lo[k - 2]).any():                                  # [D8] b3 之後沒有收盤高於上沿
                    bear.append((float(hi[k]), float(lo[k - 2])))
        self.m15_bull = bull
        self.m15_bear = bear

    def find_pattern(self, direction, raw, rnd, open_ns):
        """E6：返回 b3 最晚的符合缺口，(j, 是否形態 A, 下沿取整, 上沿取整, 下沿原值, 上沿原值) 或 None。"""
        p = self.params
        n = len(rnd)
        o_r, h_r, l_r, c_r = rnd[:, IO], rnd[:, IH], rnd[:, IL], rnd[:, IC]
        w = n - 2                                                                  # W
        c = n - 1                                                                  # C
        short = direction == "short"
        first_j = max(2, c - p["m5_fvg_age"])                                      # [E4a] [E5a] b3 到 C 的間隔不超過 m5_fvg_age
        for j in range(w, first_j - 1, -1):                                        # [E6] 從 b3 最晚的開始找
            b1 = j - 2
            if open_ns[b1] < self.night_open_ns:                                   # [E4a] [E5a] b1 開盤不早於這一晚開盤
                continue
            bull = h_r[b1] < l_r[j]                                                # [D5] 看漲缺口
            bear = l_r[b1] > h_r[j]                                                # [D5] 看跌缺口
            tail = c_r[j + 1:w + 1]                                                # b3 之後到 W（含 W）的收盤
            if short and bear and j < w:                                           # [E4] [E4a] 形態 A，做空用看跌缺口
                lower, upper = h_r[j], l_r[b1]
                if (h_r[w] >= lower and c_r[w] < lower
                        and not (tail > upper).any()                               # [F3] [F2] 缺口未被反向收盤穿透
                        and c_r[c] < l_r[w] and c_r[c] < o_r[c]):
                    return j, True, lower, upper, raw[j, IH], raw[b1, IL]
            elif short and bull:                                                   # [E5] [E5a] 形態 B，做空用看漲缺口
                lower, upper = h_r[b1], l_r[j]
                if (not (tail < lower).any()
                        and c_r[c] < lower and c_r[c] < o_r[c]):
                    return j, False, lower, upper, raw[b1, IH], raw[j, IL]
            elif (not short) and bull and j < w:                                   # [E4] [E4b] 形態 A，做多用看漲缺口
                lower, upper = h_r[b1], l_r[j]
                if (l_r[w] <= upper and c_r[w] > upper
                        and not (tail < lower).any()                               # [F3] [F2] 缺口未被反向收盤穿透
                        and c_r[c] > h_r[w] and c_r[c] > o_r[c]):
                    return j, True, lower, upper, raw[b1, IH], raw[j, IL]
            elif (not short) and bear:                                             # [E5] [E5b] 形態 B，做多用看跌缺口
                lower, upper = h_r[j], l_r[b1]
                if (not (tail > upper).any()
                        and c_r[c] > upper and c_r[c] > o_r[c]):
                    return j, False, lower, upper, raw[j, IH], raw[b1, IL]
        return None

    # ---------- 主流程 ----------
    def on_bar(self, ctx):
        p = self.params
        if ctx.position is not None:                                               # [X3] 持倉中只等止損或止盈 [S3] 止損不移動
            return None
        need5 = max(p["m5_fvg_age"] + GAP_BARS, p["zone_touch_bars"])
        need15 = max(p["m15_lookback"], p["m15_fvg_age"] + GAP_BARS)
        b5 = ctx.bars(ctx.timeframe, need5)
        if len(b5) < need5:
            return None
        n = len(b5)
        sd = self.night_of(b5["open_time"].iloc[-1], b5["close_time"].iloc[-1])    # [F1] C 必須落在這一晚的交易時段內
        if sd is None:
            return None
        b15 = None
        if self.night_key != sd:
            b15 = ctx.bars("M15", need15)
            self.init_night(ctx, b15, sd)
        direction = self.night_dir
        if direction is None:                                                      # [E1] [E2] 沒有方向（多空研判都不成立）不交易
            return None

        raw = self.mid_rows(b5)
        open_ns = b5["open_time"].to_numpy(dtype=NS_DTYPE).astype("int64")
        close_ns = b5["close_time"].to_numpy(dtype=NS_DTYPE).astype("int64")
        rnd = self.round_rows(ctx, raw, close_ns, self.rc5)

        zb = p["zone_touch_bars"]
        win_lo = rnd[-zb:, IL]
        win_hi = rnd[-zb:, IH]
        fresh = open_ns[-zb:] >= self.night_open_ns                                # [D7] 只算開盤不早於這一晚開盤的 K 線
        zone_a = bool((fresh & (win_lo <= self.ny_mid_r) & (win_hi >= self.ny_mid_r)).any())   # [D7] 區域 A
        zone_b = False
        zone_gap = (0.0, 0.0)
        if not zone_a:                                                             # [E3] 兩類區域任一被觸及即可
            if b15 is None:
                b15 = ctx.bars("M15", need15)
            self.refresh_m15(ctx, b15)
            gaps = self.m15_bull if direction == "long" else self.m15_bear         # [D8] 做多看看漲、做空看看跌
            for g_lo, g_hi in gaps:
                if (fresh & (win_lo <= g_hi) & (win_hi >= g_lo)).any():            # [D8] 區域 B 被觸及
                    zone_b = True
                    zone_gap = (g_lo, g_hi)
                    break
        if not (zone_a or zone_b):                                                 # [E3]
            return None

        found = self.find_pattern(direction, raw, rnd, open_ns)            # [E6] E4 與 E5 任一成立
        if found is None:
            return None
        j, is_a, lower_r, upper_r, lower_raw, upper_raw = found

        r = ctx.round_price
        c = n - 1
        w = n - 2
        buf = p["stop_buffer"] * POINT                                             # [S2] 緩衝：點數換成價格
        if direction == "short":
            stop = max(float(upper_raw), float(raw[j:, IH].max())) + buf           # [S1] [S2] 外側止損（做空）
            target = self.ny_low_raw                                               # [X1] [X2] 止盈：紐約低
        else:
            stop = min(float(lower_raw), float(raw[j:, IL].min())) - buf           # [S1] [S2] 外側止損（做多）
            target = self.ny_high_raw                                              # [X1] [X2] 止盈：紐約高
        ref_r = float(rnd[c, IC])                                                  # [F4] 入場參考價：C 的收盤價
        stop_r = r(stop)
        target_r = r(target)
        if direction == "long":
            reward = r(target_r - ref_r)
            risk = r(ref_r - stop_r)
        else:
            reward = r(ref_r - target_r)
            risk = r(stop_r - ref_r)
        if reward < r(p["min_rr"] * risk):                                         # [F4] 盈虧比不足不開倉
            return None

        snap = {"gap_lower": float(lower_raw), "gap_lower_r": float(lower_r),
                "gap_upper": float(upper_raw), "gap_upper_r": float(upper_r),
                "ny_high": self.ny_high_raw, "ny_high_r": self.ny_high_r,
                "ny_low": self.ny_low_raw, "ny_low_r": self.ny_low_r,
                "ny_mid": (self.ny_high_r + self.ny_low_r) / 2, "ny_mid_r": self.ny_mid_r,
                "asia_ref": self.ref_raw, "asia_ref_r": self.ref_r,
                "stop": float(stop), "stop_r": stop_r, "target": float(target), "target_r": target_r,
                "reward_r": reward, "risk_r": risk,
                "zone_a": int(zone_a), "zone_b": int(zone_b),
                "zone_b_lower_r": zone_gap[0], "zone_b_upper_r": zone_gap[1],
                "pattern_a": int(is_a), "gap_age": c - j}
        for k, f in enumerate(FIELDS):
            snap[f] = float(raw[c, k])
            snap[f + "_r"] = float(rnd[c, k])
            snap[f + "_prev"] = float(raw[w, k])
            snap[f + "_prev_r"] = float(rnd[w, k])
        # [P1] 開倉指令不帶倉位比例：倉位由回測設定計算
        return Open(direction, stop=float(stop), target=float(target), indicators=snap)
