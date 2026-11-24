"""高質量供需區流動性清掃反轉策略：按 strategies/yt_rnp08k2sazs_db9e_i01/規則單.md 實現，規則編號見註釋。

實現方式：每次判定只把上次判定之後新收盤的 M15 K線逐根納入定長緩衝（中間價、取整後的值、
ATR(X)、動能標記），區間與清掃在緩衝上向量化判定。緩衝只含已看到過的數據。
"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma

DEFAULTS = {
    "trend_period": 50,
    "atr_period": 14,
    "body_atr_mult": 1.0,
    "impulse_n": 2,
    "bos_lookback": 20,
    "zone_lookback": 300,
    "sweep_window": 3,
    "sl_buffer": 2,
    "min_rr": 3,
}
RANGES = {
    "trend_period": (20, 200),
    "atr_period": (10, 20),
    "body_atr_mult": (0.5, 2.0),
    "impulse_n": (2, 4),
    "bos_lookback": (10, 50),
    "zone_lookback": (100, 1000),
    "sweep_window": (1, 5),
    "sl_buffer": (1, 5),
}
FIXED = ("min_rr",)                 # 固定開關：只接受預設值

POINT = 0.0001                      # 基本信息「點」
WINDOW_MARGIN = 1 + 2               # 所需數據表中 M15 回看根數公式末尾的常數項
TREND_TF = "H1"                     # D1 大週期


class Strategy:
    title = "高質量供需區流動性清掃反轉策略"
    param_labels = {
        "trend_period": "H1 方向均線根數", "atr_period": "ATR 根數", "body_atr_mult": "動能K線實體下限（ATR 倍數）",
        "impulse_n": "推動段最少根數", "bos_lookback": "破結構回看根數", "zone_lookback": "基礎K線最大回看根數",
        "sweep_window": "清掃收回窗口根數", "sl_buffer": "止損外移點數", "min_rr": "最低風險回報比（固定）",
    }
    indicator_labels = {
        "close": "信號K線收盤（中間價，原值）", "close_r": "信號K線收盤（取整後）",
        "close_prev": "前一根收盤（中間價，原值）", "close_prev_r": "前一根收盤（取整後）",
        "zl": "區間下沿（原值）", "zl_r": "區間下沿（取整後）", "zh": "區間上沿（原值）", "zh_r": "區間上沿（取整後）",
        "t_low": "首次觸及K線最低價（原值）", "t_low_r": "首次觸及K線最低價（取整後）",
        "t_high": "首次觸及K線最高價（原值）", "t_high_r": "首次觸及K線最高價（取整後）",
        "bos_ref_r": "破結構參考前高/前低（取整後）", "bos_close_r": "推動段中最突破的收盤（取整後）",
        "h1_close": "H1 收盤（中間價，原值）", "h1_close_r": "H1 收盤（取整後）",
        "h1_ma": "H1 均線（原值）", "h1_ma_r": "H1 均線（取整後）",
        "ref": "入場參考價（原值）", "ref_r": "入場參考價（取整後）",
        "stop": "止損價", "stop_r": "止損價（取整後）", "tp": "止盈價（原值）", "tp_r": "止盈價（取整後）",
        "risk_r": "風險（取整後）", "reward_r": "回報（取整後）", "need_reward_r": "所需回報 = min_rr × 風險（取整後）",
        "rr": "風險回報比",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_rnp08k2sazs_db9e_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是有限數值，收到 {v!r}")
            if name in FIXED:
                if v != default:
                    raise ValueError(f"{name} 是固定參數，只接受 {default}，收到 {v}")
                p[name] = default
                continue
            lo, hi = RANGES[name]
            if isinstance(default, int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 所需數據：M15 回看根數
        self.need = (p["zone_lookback"] + max(p["atr_period"], p["bos_lookback"]) + p["impulse_n"]
                     + p["sweep_window"] + WINDOW_MARGIN)
        # 增量狀態：定長緩衝（最新一根在最後），只由已看到的 M15 K線算出
        n = self.need
        self.last_close = None
        self.n_buf = 0
        self.ro = np.full(n, np.nan)        # 中間價開盤，取整後
        self.rh = np.full(n, np.nan)        # 中間價最高，取整後
        self.rl = np.full(n, np.nan)        # 中間價最低，取整後
        self.rc = np.full(n, np.nan)        # 中間價收盤，取整後
        self.mh = np.full(n, np.nan)        # 中間價最高，原值
        self.ml = np.full(n, np.nan)        # 中間價最低，原值
        self.mc = np.full(n, np.nan)        # 中間價收盤，原值
        self.tr = np.full(n, np.nan)        # 真實波幅（中間價）
        self.qu = np.zeros(n, dtype=bool)   # 上行動能K線
        self.qd = np.zeros(n, dtype=bool)   # 下行動能K線
        self.bid_low = np.full(n, np.nan)
        self.ask_high = np.full(n, np.nan)
        self.bid_close = np.full(n, np.nan)
        self.ask_close = np.full(n, np.nan)

    # ---------- 增量納入新收盤的 K線 ----------
    @staticmethod
    def push(arr, v):
        arr[:-1] = arr[1:]
        arr[-1] = v

    def ingest(self, ctx, b, k):
        p = self.params
        r = ctx.round_price
        col = {c: b[c].to_numpy(dtype=float)[-k:]
               for c in ("bid_open", "ask_open", "bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close")}
        for i in range(k):
            o = (col["bid_open"][i] + col["ask_open"][i]) / 2
            h = (col["bid_high"][i] + col["ask_high"][i]) / 2
            lo = (col["bid_low"][i] + col["ask_low"][i]) / 2
            c = (col["bid_close"][i] + col["ask_close"][i]) / 2
            prev_c = self.mc[-1]
            # [D2] 真實波幅 TR；ATR(X) = X 之前緊鄰 atr_period 根 TR 的簡單平均（不含 X）
            if self.n_buf > 0:
                tr = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
            else:
                tr = float("nan")
            atr_x = float(np.mean(self.tr[-p["atr_period"]:]))
            ro, rc = r(o), r(c)
            up = False
            down = False
            if math.isfinite(atr_x):
                # [D3] 動能：大且連續的K線；[D4] 動能K線：實體不小於 body_atr_mult × ATR(X)，方向由取整後收開盤決定
                # [D14] 比較前一律用 ctx.round_price 取整
                big = r(abs(c - o)) >= r(p["body_atr_mult"] * atr_x)
                up = big and rc > ro
                down = big and rc < ro
            self.push(self.ro, ro)
            self.push(self.rh, r(h))
            self.push(self.rl, r(lo))
            self.push(self.rc, rc)
            self.push(self.mh, h)
            self.push(self.ml, lo)
            self.push(self.mc, c)
            self.push(self.tr, tr)
            self.push(self.qu, up)
            self.push(self.qd, down)
            self.push(self.bid_low, col["bid_low"][i])
            self.push(self.ask_high, col["ask_high"][i])
            self.push(self.bid_close, col["bid_close"][i])
            self.push(self.ask_close, col["ask_close"][i])
            self.n_buf = min(self.n_buf + 1, self.need)

    # ---------- 區間掃描 ----------
    def scan_zones(self):
        """返回 (signals, fresh)。
        signals：當前這根恰好是 C 的高質量區（D10、D12）；fresh：到當前這根為止仍新鮮的高質量區（X2 候選）。
        direction：1 = 需求區（上行推動段），-1 = 供給區（下行推動段）。"""
        p = self.params
        cur = self.need - 1
        low_bound = max(0, cur - p["zone_lookback"])         # [D13] 基礎K線位置下限（含）
        signals = []
        fresh = []
        for direction in (1, -1):
            flag = (self.qu if direction == 1 else self.qd).astype(np.int8)
            edge = np.diff(np.concatenate(([0], flag, [0])))
            starts = np.flatnonzero(edge == 1)
            ends = np.flatnonzero(edge == -1) - 1
            for s, e in zip(starts.tolist(), ends.tolist()):
                # [D4] 推動段：最大連續序列；最後一根須在當前這根之前（其後一根已知不延長）
                if e >= cur or e - s + 1 < p["impulse_n"]:
                    continue
                base = s - 1
                if base < low_bound:                          # [D13]
                    continue
                # [D5] 基礎K線方向須與推動方向相反
                if direction == 1 and not self.rc[base] < self.ro[base]:
                    continue
                if direction == -1 and not self.rc[base] > self.ro[base]:
                    continue
                # [D6][D7] 破結構
                w0 = base - p["bos_lookback"] + 1
                if w0 < 0:
                    continue
                if direction == 1:
                    bos_ref = float(self.rh[w0:base + 1].max())
                    bos_close = float(self.rc[s:e + 1].max())
                    if not bos_close > bos_ref:
                        continue
                else:
                    bos_ref = float(self.rl[w0:base + 1].min())
                    bos_close = float(self.rc[s:e + 1].min())
                    if not bos_close < bos_ref:
                        continue
                zl_r, zh_r = float(self.rl[base]), float(self.rh[base])      # [D5] 區間邊界
                # [D10] 高質量供需區 = D4 動能 + D7 破結構 + D5 區間，新鮮與否見 D9
                zone = {"direction": direction, "base": base, "zl_r": zl_r, "zh_r": zh_r,
                        "zl": float(self.ml[base]), "zh": float(self.mh[base]),
                        "bos_ref_r": bos_ref, "bos_close_r": bos_close}
                # [D9] 觸及：從推動段最後一根之後第一根起
                if direction == 1:
                    touched = self.rl[e + 1:] <= zh_r
                else:
                    touched = self.rh[e + 1:] >= zl_r
                if not touched.any():
                    fresh.append(zone)                        # [D8][D9] 新鮮
                    continue
                t = e + 1 + int(touched.argmax())
                # [D11] 流動性清掃：刺穿區間後收盤回到區間內部；[F4] 已被測試、無刺穿反轉、
                # 穿透後收盤停在區間外的情形一律不產生信號（以下任一條件不滿足即 continue）
                # [D12] 清掃：C 必須是當前這根，且 T 距當前不超過 sweep_window 根
                if t < cur - p["sweep_window"] + 1:
                    continue
                if direction == 1:
                    if not self.rl[t] < zl_r:                 # [D12] 刺穿下沿
                        continue
                    recovered = self.rc[t:] >= zl_r           # [D12] 收回條件
                else:
                    if not self.rh[t] > zh_r:                 # [D12] 刺穿上沿
                        continue
                    recovered = self.rc[t:] <= zh_r
                if not recovered.any():
                    continue
                c_idx = t + int(recovered.argmax())
                if c_idx != cur or c_idx - t > p["sweep_window"] - 1:
                    continue
                if direction == 1 and not self.rc[cur] <= zh_r:      # [D12] 收盤在區間內部
                    continue
                if direction == -1 and not self.rc[cur] >= zl_r:
                    continue
                zone["t"] = t
                signals.append(zone)
        return signals, fresh

    def on_bar(self, ctx):
        p = self.params
        b = ctx.bars(ctx.timeframe, self.need)
        if len(b) == 0:
            return None
        ct = b["close_time"]
        k = len(b) if self.last_close is None else int((ct > self.last_close).sum())
        if k > 0:
            self.ingest(ctx, b, k)
            self.last_close = ct.iloc[-1]
        if self.n_buf < self.need:
            return None
        if ctx.position is not None:                          # [X3] 持倉期間新信號忽略
            return None
        # [F5] 不加時段、點差、波動率限制：任何已收盤的 M15 K線都判定

        signals, fresh = self.scan_zones()
        if not signals:
            return None
        # [D13] 同時有多個區間滿足 D12 時取基礎K線最晚的一個
        sig = max(signals, key=lambda z: z["base"])
        long_side = sig["direction"] == 1                     # [E1] 做多 / [E2] 做空
        r = ctx.round_price
        cur = self.need - 1

        # [F1] [D1] H1 方向
        h1 = ctx.bars(TREND_TF, p["trend_period"])
        if len(h1) < p["trend_period"]:
            return None
        h1c = ((h1["bid_close"] + h1["ask_close"]) / 2).to_numpy(dtype=float)
        h1_ma = float(sma(h1c, p["trend_period"])[-1])
        h1_close = float(h1c[-1])
        h1_close_r, h1_ma_r = r(h1_close), r(h1_ma)
        if long_side and not h1_close_r > h1_ma_r:
            return None
        if not long_side and not h1_close_r < h1_ma_r:
            return None

        # [F3] 入場參考價：做多取賣價、做空取買價（信號K線收盤）
        ref = float(self.ask_close[cur] if long_side else self.bid_close[cur])
        ref_r = r(ref)

        # [S1][S2] 止損：T 到 S 各根的買價最低（多）/賣價最高（空）之外 sl_buffer 點
        t = sig["t"]
        if long_side:
            stop = float(self.bid_low[t:cur + 1].min()) - p["sl_buffer"] * POINT
        else:
            stop = float(self.ask_high[t:cur + 1].max()) + p["sl_buffer"] * POINT
        stop_r = r(stop)

        # [X1][X2] 止盈：相反方向、到當前這根仍新鮮的高質量區中最近的近端邊界
        if long_side:
            cands = [z for z in fresh if z["direction"] == -1 and z["zl_r"] > ref_r]
            if not cands:
                return None                                   # [F2] 沒有止盈目標
            tgt = min(cands, key=lambda z: (z["zl_r"], -z["base"]))
            tp = tgt["zl"]
        else:
            cands = [z for z in fresh if z["direction"] == 1 and z["zh_r"] < ref_r]
            if not cands:
                return None                                   # [F2] 沒有止盈目標
            tgt = max(cands, key=lambda z: (z["zh_r"], z["base"]))
            tp = tgt["zh"]
        tp_r = r(tp)

        # [F2][F3] 風險回報比
        if long_side:
            risk_r, reward_r = r(ref_r - stop_r), r(tp_r - ref_r)
        else:
            risk_r, reward_r = r(stop_r - ref_r), r(ref_r - tp_r)
        if risk_r <= 0:
            return None
        need_reward_r = r(p["min_rr"] * risk_r)
        if not reward_r >= need_reward_r:
            return None

        snap = {
            "close": float(self.mc[cur]), "close_r": float(self.rc[cur]),
            "close_prev": float(self.mc[cur - 1]), "close_prev_r": float(self.rc[cur - 1]),
            "zl": sig["zl"], "zl_r": sig["zl_r"], "zh": sig["zh"], "zh_r": sig["zh_r"],
            "bos_ref_r": sig["bos_ref_r"], "bos_close_r": sig["bos_close_r"],
            "h1_close": h1_close, "h1_close_r": h1_close_r, "h1_ma": h1_ma, "h1_ma_r": h1_ma_r,
            "ref": ref, "ref_r": ref_r, "stop": stop, "stop_r": stop_r, "tp": tp, "tp_r": tp_r,
            "risk_r": risk_r, "reward_r": reward_r, "need_reward_r": need_reward_r,
            "rr": reward_r / risk_r,
            "base_bars_ago": cur - sig["base"], "t_bars_ago": cur - t,
        }
        if long_side:
            snap["t_low"], snap["t_low_r"] = float(self.ml[t]), float(self.rl[t])
        else:
            snap["t_high"], snap["t_high_r"] = float(self.mh[t]), float(self.rh[t])

        # [E3][E4] 收盤後市價開倉，帶止損與止盈；[P1] 不帶手數、不縮小倉位；[S3] 之後不改單
        return Open("long" if long_side else "short", stop=stop, target=tp, indicators=snap)
