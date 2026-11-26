"""指標：只在閘口交出的切片上現算，輸入是 numpy 數組。"""
from __future__ import annotations

import numpy as np


def sma(x: np.ndarray, n: int) -> np.ndarray:
    """簡單均線；前 n-1 個為 nan。"""
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int) -> float:
    """最後 n 根真實波幅的簡單平均；不足 n+1 根返回 nan。"""
    high, low, close = (np.asarray(a, float) for a in (high, low, close))
    if len(close) < n + 1:
        return float("nan")
    prev = close[-n - 1:-1]
    h, l = high[-n:], low[-n:]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return float(tr.mean())


def _period(n: int, name: str = "n") -> int:
    """Validate a positive integral period (excluding booleans)."""
    if (isinstance(n, (bool, np.bool_, np.timedelta64, np.datetime64))
            or not isinstance(n, (int, np.integer)) or n <= 0):
        raise ValueError(f"{name} 必須是正整數")
    return int(n)


def _vector(x: np.ndarray, name: str = "x") -> np.ndarray:
    a = np.asarray(x, dtype=float)
    if a.ndim != 1:
        raise ValueError(f"{name} 必須是一維數組")
    return a


def _same_length(*arrays: np.ndarray) -> None:
    if any(len(a) != len(arrays[0]) for a in arrays[1:]):
        raise ValueError("輸入數組長度必須相同")


def _smooth(x: np.ndarray, n: int, alpha: float) -> np.ndarray:
    """SMA-seeded recursive smoother; any NaN breaks the run and reseeds."""
    if n == 1:
        return x.copy()
    out = np.full(len(x), np.nan)
    valid = ~np.isnan(x)
    starts = np.flatnonzero(valid & np.r_[True, ~valid[:-1]])
    ends = np.flatnonzero(valid & np.r_[~valid[1:], True]) + 1
    for start, end in zip(starts, ends):
        if end - start >= n:
            seed_end = start + n - 1
            out[seed_end] = np.mean(x[start:seed_end + 1])
            for i in range(seed_end + 1, end):
                out[i] = alpha * x[i] + (1.0 - alpha) * out[i - 1]
    return out


def ema(x: np.ndarray, n: int) -> np.ndarray:
    """指數均線，alpha=2/(n+1)。連續 n 個非 NaN 值的 SMA 作為初始值，首個有效值在零起算索引 n-1。

    NaN 位置輸出 NaN，並中斷遞迴。之後重新收集 n 個連續非 NaN 值，再以其 SMA 作初始值。
    n=1 時結果等於輸入。
    """
    n = _period(n)
    x = _vector(x)
    return _smooth(x, n, 2.0 / (n + 1.0)) if n <= len(x) else np.full(len(x), np.nan)


def rma(x: np.ndarray, n: int) -> np.ndarray:
    """Wilder 平滑，alpha=1/n。連續 n 個非 NaN 值的 SMA 作為初始值，首個有效值在零起算索引 n-1。

    NaN 位置輸出 NaN，並中斷遞迴。之後重新收集 n 個連續非 NaN 值，再以其 SMA 作初始值。
    n=1 時結果等於輸入。
    """
    n = _period(n)
    x = _vector(x)
    return _smooth(x, n, 1.0 / n) if n <= len(x) else np.full(len(x), np.nan)


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """真實波幅。首項為 high-low，其後各項取 high-low、|high-prev_close|、|low-prev_close| 的最大值。

    前收盤為 NaN 時，下一項 TR 為 NaN。high 或 low 為 NaN 時，對應的 TR 亦為 NaN。
    """
    high, low, close = (_vector(a, name) for a, name in ((high, "high"), (low, "low"), (close, "close")))
    _same_length(high, low, close)
    out = np.full(len(high), np.nan)
    if len(high):
        out[0] = high[0] - low[0]
    if len(high) > 1:
        out[1:] = np.maximum(high[1:] - low[1:], np.maximum(np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1])))
    return out


def atr_series(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int, method: str = "wilder") -> np.ndarray:
    """ATR 序列，與輸入等長。Wilder 方法從零起算索引 0 的 high-low 開始，SMA 方法忽略該項且首值在索引 n。

    Wilder 方法以 n 個連續非 NaN TR 的 SMA 作為初始值。NaN 會中斷平滑，之後須重新累積 n 個連續有效 TR，再以其 SMA 起算。SMA 方法對後續 n 個 TR 計算滑動平均，含 NaN 的窗口輸出 NaN。close 為 NaN 時，下一項 TR 為 NaN。SMA 方法與舊純量 atr 使用相同的 np.mean 窗口歸約。
    """
    n = _period(n)
    if not isinstance(method, str) or method not in ("wilder", "sma"):
        raise ValueError("method 必須是 'wilder' 或 'sma'")
    tr = true_range(high, low, close)
    if method == "wilder":
        return rma(tr, n)
    # Match legacy atr's contiguous np.mean reduction exactly; index zero is excluded.
    out = np.full(len(tr), np.nan)
    if n <= len(tr) - 1:
        out[n:] = np.lib.stride_tricks.sliding_window_view(tr[1:], n).mean(axis=-1)
    return out


def rsi(close: np.ndarray, n: int) -> np.ndarray:
    """Wilder RSI。首個有效值在 close 的零起算索引 n，以首 n 個相鄰變化的平均漲幅和跌幅作為初始值。

    NaN 會令其前後相鄰差值無效，並中斷漲跌平滑。之後重新累積 n 個連續有效相鄰變化，再以其平均漲幅和跌幅起算。平均跌幅為零且漲幅非零時回傳 100。平均漲幅為零且跌幅非零時回傳 0。兩者皆為零時回傳 50。
    """
    n = _period(n)
    close = _vector(close, "close")
    out = np.full(len(close), np.nan)
    if len(close) < 2:
        return out
    delta = np.diff(close)
    gains = np.maximum(delta, 0.0)
    losses = np.maximum(-delta, 0.0)
    ag, al = rma(gains, n), rma(losses, n)
    den = ag + al
    values = out[1:]
    values[den == 0.0] = 0.5
    np.divide(ag, den, out=values, where=(den != 0.0) & ~np.isnan(den))
    values *= 100.0
    return out


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """依序回傳 ADX、+DI、-DI。轉折資料從零起算索引 1 開始，+DI 與 -DI 首值在索引 n，ADX 首值在索引 2*n-1。

    TR、+DM、-DM 共用有效轉折區段，均以 n 項 SMA 作為 Wilder 平滑的初始值。NaN 轉折會中斷所有平滑，之後各序列分別重新累積足夠的有效值，再以其 SMA 起算。方向變化相等時，+DM 與 -DM 都為零。平滑 TR 為零時，+DI 與 -DI 都為零。+DI 與 -DI 之和為零時，DX 為零。ADX 以 n 個連續有效 DX 的 SMA 作為 Wilder 平滑初始值。
    """
    n = _period(n)
    high, low, close = (_vector(a, name) for a, name in ((high, "high"), (low, "low"), (close, "close")))
    _same_length(high, low, close)
    size = len(high)
    plus_di, minus_di, dx = (np.full(size, np.nan) for _ in range(3))
    tr = true_range(high, low, close)
    pdm, mdm = np.full(size, np.nan), np.full(size, np.nan)
    if size > 1:
        up, down = high[1:] - high[:-1], low[:-1] - low[1:]
        transition_valid = ~np.isnan(tr[1:]) & ~np.isnan(up) & ~np.isnan(down)
        pdm[1:] = np.where((up > down) & (up > 0), up, 0.0)
        mdm[1:] = np.where((down > up) & (down > 0), down, 0.0)
        tr[1:] = np.where(transition_valid, tr[1:], np.nan)
        pdm[1:] = np.where(transition_valid, pdm[1:], np.nan)
        mdm[1:] = np.where(transition_valid, mdm[1:], np.nan)
    # ADX directional calculations are based on transitions, so index zero is not a sample.
    if size:
        tr[0] = np.nan
    atr_sm, psm, msm = rma(tr, n), rma(pdm, n), rma(mdm, n)
    valid_di = ~np.isnan(atr_sm) & ~np.isnan(psm) & ~np.isnan(msm)
    nonzero_tr = valid_di & (atr_sm != 0)
    plus_di[valid_di] = 0.0
    minus_di[valid_di] = 0.0
    np.divide(100.0 * psm, atr_sm, out=plus_di, where=nonzero_tr)
    np.divide(100.0 * msm, atr_sm, out=minus_di, where=nonzero_tr)
    den = plus_di + minus_di
    valid_dx = valid_di & ~np.isnan(den)
    dx[valid_dx] = 0.0
    np.divide(100.0 * np.abs(plus_di - minus_di), den, out=dx, where=valid_dx & (den != 0))
    adx_values = rma(dx, n)
    return adx_values, plus_di, minus_di


def bollinger(x: np.ndarray, n: int, k: float = 2.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """依序回傳布林通道中線、上軌、下軌。中線為 SMA，上下軌分別為中線加上、減去 k 倍標準差。

    首個有效值在零起算索引 n-1。標準差採母體定義 ddof=0。

    每個 n 項滑動窗口獨立計算。窗口含 NaN 時，中線、上軌、下軌皆輸出 NaN。
    """
    n = _period(n)
    x = _vector(x)
    mid, upper, lower = (np.full(len(x), np.nan) for _ in range(3))
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        if not np.isnan(w).any():
            mid[i] = np.mean(w)
            sd = np.std(w, ddof=0)
            upper[i], lower[i] = mid[i] + k * sd, mid[i] - k * sd
    return mid, upper, lower


def donchian(high: np.ndarray, low: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """依序回傳唐奇安通道上軌、下軌。上軌為包含當前根的 n 根 high 窗口最大值，下軌為同窗口範圍內 n 根 low 的最小值。

    首個有效值在零起算索引 n-1。上軌只要求 high 窗口無 NaN，下軌只要求 low 窗口無 NaN。
    """
    n = _period(n)
    high, low = _vector(high, "high"), _vector(low, "low")
    _same_length(high, low)
    upper, lower = np.full(len(high), np.nan), np.full(len(high), np.nan)
    for i in range(n - 1, len(high)):
        h, l = high[i - n + 1:i + 1], low[i - n + 1:i + 1]
        if not np.isnan(h).any():
            upper[i] = np.max(h)
        if not np.isnan(l).any():
            lower[i] = np.min(l)
    return upper, lower


def macd(x: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """依序回傳 MACD 線、訊號線、柱狀圖。MACD 線為快 EMA 減慢 EMA，訊號線為 MACD 線的 signal 期 EMA，柱狀圖為 MACD 線減訊號線。快慢週期均以 SMA 作為 EMA 初始值，兩週期不限制大小順序。

    MACD 線首個有效值在零起算索引 max(fast, slow)-1。訊號線與柱狀圖首個有效值在索引 max(fast, slow)+signal-2。訊號線以 signal 個連續有效 MACD 線值的 SMA 作為初始值，之後依 EMA 遞迴。輸入 NaN 會中斷 EMA。MACD 線無效時，訊號線平滑亦中斷。之後重新累積 signal 個連續有效 MACD 線值，再以其 SMA 起算。
    """
    fast, slow, signal = _period(fast, "fast"), _period(slow, "slow"), _period(signal, "signal")
    x = _vector(x)
    fast_ema, slow_ema = ema(x, fast), ema(x, slow)
    line = fast_ema - slow_ema
    signal_line = ema(line, signal)
    return line, signal_line, line - signal_line
