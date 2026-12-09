"""EMA、RSI 與吞沒形態順勢交易；唯一依據為同目錄規則單。"""
from __future__ import annotations

from fx.backtest.strategy import Open


DEFAULTS = {
    "ema_period": 200,
    "rsi_period": 14,
    "rsi_mid": 50,
    "warmup_multiple": 5,
    "stop_multiple": 2.0,
    "reward_multiple": 2.0,
    "base_lots": 0.01,
}
RANGES = {'ema_period': (160, 240), 'rsi_period': (10, 20), 'warmup_multiple': (4, 6), 'stop_multiple': (1.5, 2.5), 'reward_multiple': (1.5, 2.5), 'base_lots': (0.01, 0.03)}


class Strategy:
    title = "EMA、RSI 與吞沒形態順勢交易"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        # [D1] [D2] [D3] [F2] [S1] [X1] [P1] 依參數表檢查固定值和允許範圍。
        for name, default in DEFAULTS.items():
            value = p[name]
            if name not in RANGES:
                if isinstance(default, bool):
                    valid_type = isinstance(value, bool)
                else:
                    valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                p[name] = type(default)(value)
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            allowed_type = int if integer_range else (int, float)
            if isinstance(value, bool) or not isinstance(value, allowed_type):
                expected = "整數" if integer_range else "整數或小數"
                raise ValueError(f"{name} 只接受{expected}，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 至 {upper}，收到 {value!r}")
            p[name] = int(value) if integer_range else float(value)
        self.params = p

    def on_bar(self, ctx):
        p = self.params
        # [E3] [S2] [X2] 持倉不加倉、不反手、不改止損止盈或主動平倉；有掛單不入場。
        if ctx.position is not None or ctx.order is not None:
            return None

        # [D1] [E2] [E3] 引擎在 M5 收盤調用；只取已收盤的固定窗口。
        need = p["ema_period"] * p["warmup_multiple"]
        bars = ctx.bars("M5", need)
        if len(bars) < need:
            return None
        # [D1] OHLC 全部使用同一窗口的中間價，按時間由舊至新。
        mid = {
            field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
            for field in ("open", "high", "low", "close")
        }
        closes = mid["close"]

        # [D2] 每次用本窗口的最早 ema_period 根作 SMA 種子，再以原值遞推。
        period = p["ema_period"]
        ema = float(closes[:period].mean())
        alpha = 2 / (period + 1)
        ema_prev = ema
        for close in closes[period:]:
            ema_prev = ema
            ema = alpha * float(close) + (1 - alpha) * ema

        # [D3] 只使用窗口內價差；Wilder 平滑的種子為最早 rsi_period 個價差。
        period = p["rsi_period"]
        changes = closes[1:] - closes[:-1]
        avg_gain = sum(max(float(change), 0) for change in changes[:period]) / period
        avg_loss = sum(max(-float(change), 0) for change in changes[:period]) / period
        # [D3] RSI 百分比全幅為固定中線的兩倍，非額外可調參數。
        scale = 2 * p["rsi_mid"]

        def rsi_value(gain, loss):
            # [D3] 零跌幅、零漲幅及全平三種邊界均按規則單處理。
            if loss == 0:
                return scale if gain > 0 else p["rsi_mid"]
            if gain == 0:
                return 0
            return scale - scale / (1 + gain / loss)

        rsi = rsi_value(avg_gain, avg_loss)
        rsi_prev = rsi
        for change in changes[period:]:
            rsi_prev = rsi
            avg_gain = (avg_gain * (period - 1) + max(float(change), 0)) / period
            avg_loss = (avg_loss * (period - 1) + max(-float(change), 0)) / period
            rsi = rsi_value(avg_gain, avg_loss)

        # [D1] 所有價格比較先經 ctx.round_price，距離及指標遞推保留原值。
        raw = {field: float(values[-1]) for field, values in mid.items()}
        prev = {field: float(values[-2]) for field, values in mid.items()}
        rounded = {field: ctx.round_price(value) for field, value in raw.items()}
        prev_rounded = {field: ctx.round_price(value) for field, value in prev.items()}
        ema_r = ctx.round_price(ema)

        # [D4] [E1] 反色實體吞沒；當前開盤邊界含等號，收盤越界嚴格。
        bullish = (
            prev_rounded["close"] < prev_rounded["open"]
            and rounded["close"] > rounded["open"]
            and rounded["open"] <= prev_rounded["close"]
            and rounded["close"] > prev_rounded["open"]
        )
        # [D4] [F4] 做空為看跌吞沒鏡像，十字線不構成實體方向。
        bearish = (
            prev_rounded["close"] > prev_rounded["open"]
            and rounded["close"] < rounded["open"]
            and rounded["open"] >= prev_rounded["close"]
            and rounded["close"] < prev_rounded["open"]
        )
        # [E3] 信號最高價須在取整後嚴格高於最低價。
        if not rounded["high"] > rounded["low"]:
            return None
        # [F1] [F2] 多單價格及 RSI 均嚴格高於門檻，RSI 不按價格位數取整。
        long_signal = bullish and rounded["close"] > ema_r and rsi > p["rsi_mid"]
        # [F4] 做空門檻嚴格低於；不添加鐘點、交易日或持倉時長限制。
        short_signal = bearish and rounded["close"] < ema_r and rsi < p["rsi_mid"]
        # [E3] [F3] 信號只看當前形態；背離不參與入場或倉位判斷。
        if not (long_signal or short_signal):
            return None

        # [D1] [D2] [D3] [D4] 快照只記錄，不參與判斷；prev 為同窗口倒數第二根。
        snap = {}
        for field in mid:
            snap[field] = raw[field]
            snap[f"{field}_r"] = rounded[field]
            snap[f"{field}_prev"] = prev[field]
            snap[f"{field}_prev_r"] = prev_rounded[field]
        snap.update({
            "ema": ema, "ema_r": ema_r,
            "ema_prev": ema_prev, "ema_prev_r": ctx.round_price(ema_prev),
            "rsi": rsi, "rsi_prev": rsi_prev, "rsi_mid": p["rsi_mid"],
        })

        # [S1] [S2] 信號未取整全長乘止損倍數，錨定未取整信號收盤。
        length = raw["high"] - raw["low"]
        risk = p["stop_multiple"] * length
        direction = 1 if long_signal else -1
        stop = raw["close"] - direction * risk
        # [X1] [X2] 固定目標隨開倉提交原值，後續只由引擎觸發固定止損止盈。
        target = raw["close"] + direction * p["reward_multiple"] * risk
        snap.update({"length": length, "risk": risk, "stop": stop, "target": target})
        # [P1] [F3] base_lots 是回測固定手數設定；所有信號使用全額基礎倉位。
        # [E2] [E3] 收盤發市價指令，成交及跳空拒單交給引擎，不補發過期信號。
        return Open(
            "long" if long_signal else "short",
            stop=stop, target=target, indicators=snap, size_factor=1,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
