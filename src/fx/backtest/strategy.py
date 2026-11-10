"""最小策略協議：on_bar(ctx) → None 或一條指令。

策略只經 ctx 取數據：ctx.bars(tf, n) 走時鐘閘口；ctx.position 是只讀持倉視圖；ctx.equity 是帳戶權益。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

import pandas as pd


@dataclass(frozen=True)
class Open:
    """開倉。direction 為 'long' 或 'short'；必須有止損。"""
    direction: str
    stop: float
    target: float | None = None
    indicators: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.direction not in ("long", "short"):
            raise ValueError(f"方向只能是 long/short，收到 {self.direction!r}")
        if self.stop is None or not math.isfinite(float(self.stop)):
            raise ValueError("開倉必須有有限的止損價")
        if self.target is not None and not math.isfinite(float(self.target)):
            raise ValueError("止盈價必須有限")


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


class Context:
    """一次 on_bar 調用的上下文；不暴露原始數據。"""
    __slots__ = ("_gate", "symbol", "timeframe", "position", "equity")

    def __init__(self, gate, symbol: str, timeframe: str, position: PositionView | None, equity: float):
        self._gate = gate
        self.symbol = symbol
        self.timeframe = timeframe
        self.position = position
        self.equity = equity

    @property
    def now(self) -> pd.Timestamp:
        return self._gate.now

    def bars(self, tf: str, n: int) -> pd.DataFrame:
        return self._gate.bars(tf, n)


@runtime_checkable
class Strategy(Protocol):
    def on_bar(self, ctx: Context) -> Instruction | None: ...
