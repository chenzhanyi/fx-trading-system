"""最小策略協議：on_bar(ctx) → None 或一條指令。

策略只經 ctx 取數據：ctx.bars(tf, n) 走時鐘閘口；ctx.position 是只讀持倉視圖；ctx.equity 是帳戶權益。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol, runtime_checkable

import pandas as pd


@dataclass(frozen=True)
class Open:
    """開倉。direction 為 'long' 或 'short'；必須有止損。

    size_factor：倉位比例，取值 (0, 1]。引擎按回測的倉位設定算出手數後乘以它，再按手數步長向下取整。
    """
    direction: str
    stop: float
    target: float | None = None
    indicators: dict = field(default_factory=dict)
    size_factor: float = 1.0

    def __post_init__(self):
        if self.direction not in ("long", "short"):
            raise ValueError(f"方向只能是 long/short，收到 {self.direction!r}")
        if self.stop is None or not math.isfinite(float(self.stop)):
            raise ValueError("開倉必須有有限的止損價")
        if self.target is not None and not math.isfinite(float(self.target)):
            raise ValueError("止盈價必須有限")
        sf = self.size_factor
        if isinstance(sf, bool) or not isinstance(sf, (int, float)) or not math.isfinite(sf) or not 0 < sf <= 1:
            raise ValueError(f"倉位比例 size_factor 必須在 0（不含）到 1（含）之間，收到 {sf!r}")


@dataclass(frozen=True)
class Modify:
    """改止損/止盈；None 表示該項不改。"""
    stop: float | None = None
    target: float | None = None

    def __post_init__(self):
        if self.stop is None and self.target is None:
            raise ValueError("改單至少要給止損或止盈之一")
        for v in (self.stop, self.target):
            if v is not None and not math.isfinite(float(v)):
                raise ValueError("改單價格必須有限")


@dataclass(frozen=True)
class Close:
    """市價平倉。"""
    reason: str = ""


Instruction = Open | Modify | Close


@dataclass(frozen=True)
class PositionView:
    direction: str
    entry_time: pd.Timestamp
    entry_price: float
    lots: float
    stop: float
    target: float | None
    unrealized_pips: float


def round_to_digits(x: float, digits: int) -> float:
    """按十進制四捨五入到 digits 位小數（0.5 進位，不是銀行家捨入）；以 repr 的最短十進制表示為準。"""
    q = Decimal(1).scaleb(-int(digits))
    return float(Decimal(repr(float(x))).quantize(q, rounding=ROUND_HALF_UP))


class Context:
    """一次 on_bar 調用的上下文；不暴露原始數據。"""
    __slots__ = ("_gate", "symbol", "timeframe", "position", "equity", "_digits")

    def __init__(self, gate, symbol: str, timeframe: str, position: PositionView | None, equity: float,
                 digits: int | None = None):
        self._gate = gate
        self.symbol = symbol
        self.timeframe = timeframe
        self.position = position
        self.equity = equity
        self._digits = digits

    def round_price(self, x: float) -> float:
        """按品種的最小報價單位（config/symbols.yaml 的 digits）四捨五入。比較價格和指標之前先取整。"""
        if self._digits is None:
            raise ValueError(f"品種 {self.symbol} 的規格裡沒有 digits，無法按最小報價單位取整")
        return round_to_digits(x, self._digits)

    @property
    def now(self) -> pd.Timestamp:
        return self._gate.now

    def bars(self, tf: str, n: int) -> pd.DataFrame:
        return self._gate.bars(tf, n)


@runtime_checkable
class Strategy(Protocol):
    def on_bar(self, ctx: Context) -> Instruction | None: ...
