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
