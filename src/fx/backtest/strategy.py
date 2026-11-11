"""最小策略協議：on_bar(ctx) → None 或一條指令。

策略只經 ctx 取數據：ctx.bars(tf, n) 走時鐘閘口；ctx.position 是只讀持倉視圖；ctx.equity 是帳戶權益。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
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
    """市價平倉。indicators：可選的平倉時指標快照，記進成交的 exit_indicators（供抽查核對）。"""
    reason: str = ""
    indicators: dict = field(default_factory=dict)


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


ROUND_GUARD = 4        # 先規整到 digits + 4 位，吸收浮點累積誤差


def round_to_digits(x: float, digits: int) -> float:
    """按十進制四捨五入到 digits 位小數；恰好一半時進位，負數遠離零（-0.000005 → -0.00001）。

    浮點輸入的真值可能是 1.127905，存成浮點卻是 1.1279049999999984（均線由累加相減得到，誤差約 1e-15）。
    做法：先按 digits + 4 位（歐元 9 位）就近規整，抹掉浮點噪聲，再用 Decimal 的 ROUND_HALF_UP 取到 digits 位。
    - 能容忍：浮點誤差小於 0.5 × 10^-(digits+4)（歐元 5e-10）。實際的誤差在 1e-15 量級，差得遠。
    - 仍會錯的情況：真值本身離「一半」不到 0.5 × 10^-(digits+4) 卻不等於一半，
      例如 1.1279049999997 會被當成 1.127905 而進位。n 根 digits+1 位小數報價的平均，
      真值要嘛恰好是一半、要嘛離一半至少 1 ÷ (n × 10^(digits+1))；n < 2000 時這個距離大於容忍度，不會錯。
    """
    d = int(digits)
    v = Decimal(repr(float(x))).quantize(Decimal(1).scaleb(-(d + ROUND_GUARD)), rounding=ROUND_HALF_EVEN)
    return float(v.quantize(Decimal(1).scaleb(-d), rounding=ROUND_HALF_UP))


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
