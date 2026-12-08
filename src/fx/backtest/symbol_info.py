"""策略取得當前品種規格的正規途徑：點值與最小報價單位一律從這裡按 ctx.symbol 取，不許寫死。

    from fx.backtest.symbol_info import point_size, tick_size
    stop = entry - self.params["stop_points"] * point_size(ctx.symbol)

數值來自 config/symbols.yaml（pip_size、digits）。這個模塊刻意獨立於引擎與 Context，
新增它不改動引擎依賴，已凍結策略與影子不受影響。
"""
from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=None)
def _spec(symbol: str) -> tuple[float, int]:
    from ..data import config
    spec = config.symbols().get(symbol)
    if not isinstance(spec, dict) or spec.get("pip_size") is None or spec.get("digits") is None:
        raise ValueError(f"品種 {symbol!r} 沒有完整規格（config/symbols.yaml 需有 pip_size 與 digits）")
    return float(spec["pip_size"]), int(spec["digits"])


def point_size(symbol: str) -> float:
    """一「點」等於多少價格（EURUSD 0.0001、XAUUSD 0.01）。規則單裡的「點」都按它換算成價格。"""
    return _spec(symbol)[0]


def tick_size(symbol: str) -> float:
    """最小報價單位（10 的 -digits 次方；EURUSD 0.00001、XAUUSD 0.001）。取整用 ctx.round_price。"""
    return 10.0 ** -_spec(symbol)[1]
