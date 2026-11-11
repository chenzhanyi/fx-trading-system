"""最小策略協議：on_bar(ctx) → None 或一條指令。

策略只經 ctx 取數據：ctx.bars(tf, n) 走時鐘閘口；ctx.position 是只讀持倉視圖；ctx.equity 是帳戶權益；
ctx.order 是只讀的掛單視圖；ctx.closed_trades 是本次運行內、判定時刻之前已平倉的成交（只讀）。

指令：Open（市價開倉）、Modify（改止損止盈，可取消止盈）、Close（市價平倉，可分批）、
PlaceOrder（掛單開倉：stop 突破單 / limit 回撤單）、CancelOrder（撤掛單）。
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
        _check_factor(self.size_factor)


def _check_factor(sf, name: str = "倉位比例 size_factor") -> None:
    if isinstance(sf, bool) or not isinstance(sf, (int, float)) or not math.isfinite(sf) or not 0 < sf <= 1:
        raise ValueError(f"{name} 必須在 0（不含）到 1（含）之間，收到 {sf!r}")


@dataclass(frozen=True)
class Modify:
    """改止損/止盈；None 表示該項不改。

    clear_target=True：取消止盈（之後只靠止損或策略平倉出場）。不能與新的 target 同時給。
    """
    stop: float | None = None
    target: float | None = None
    clear_target: bool = False

    def __post_init__(self):
        if not isinstance(self.clear_target, bool):
            raise ValueError(f"clear_target 只能是 True/False，收到 {self.clear_target!r}")
        if self.clear_target and self.target is not None:
            raise ValueError("取消止盈（clear_target=True）時不能同時給新的止盈價")
        if self.stop is None and self.target is None and not self.clear_target:
            raise ValueError("改單至少要給止損或止盈之一，或 clear_target=True 取消止盈")
        for v in (self.stop, self.target):
            if v is not None and not math.isfinite(float(v)):
                raise ValueError("改單價格必須有限")


@dataclass(frozen=True)
class Close:
    """市價平倉。indicators：可選的平倉時指標快照，記進成交的 exit_indicators（供抽查核對）。

    fraction：平掉當前手數的幾成，取值 (0, 1]，默認 1 = 全平。平掉的手數 = 當前手數 × fraction，
    按手數步長向下取整；不足最小手 ⟹ 指令被拒（持倉不變）；平完剩下的不足最小手 ⟹ 整筆全平。
    """
    reason: str = ""
    indicators: dict = field(default_factory=dict)
    fraction: float = 1.0

    def __post_init__(self):
        _check_factor(self.fraction, "平倉比例 fraction")


ORDER_KINDS = ("stop", "limit")


@dataclass(frozen=True)
class PlaceOrder:
    """掛單開倉。

    kind：'stop' 突破單（做多：賣價漲到 price 觸發；做空：買價跌到 price 觸發），
          'limit' 回撤單（做多：賣價跌到 price 觸發；做空：買價漲到 price 觸發）。
    stop 必填、target 可選，都必須在 price 的虧損／盈利一側。size_factor 同 Open。
    有效期（可都不給 = 一直有效到成交、撤單、被替換或數據結束）：
      expire_at：到這個時刻（UTC）自動撤銷；只檢查收盤不晚於它的 M1。
      expire_bars：掛單生效後再經過這麼多次判定（判定週期 K 線收盤）仍未成交 ⟹ 在那次判定之前撤銷。
    """
    kind: str
    direction: str
    price: float
    stop: float
    target: float | None = None
    size_factor: float = 1.0
    expire_at: pd.Timestamp | None = None
    expire_bars: int | None = None
    indicators: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in ORDER_KINDS:
            raise ValueError(f"掛單類型只能是 stop（突破）/limit（回撤），收到 {self.kind!r}")
        if self.direction not in ("long", "short"):
            raise ValueError(f"方向只能是 long/short，收到 {self.direction!r}")
        for name, v in (("掛單價", self.price), ("止損價", self.stop)):
            if v is None or isinstance(v, bool) or not math.isfinite(float(v)):
                raise ValueError(f"掛單必須有有限的{name}")
        if self.target is not None and not math.isfinite(float(self.target)):
            raise ValueError("止盈價必須有限")
        d = 1 if self.direction == "long" else -1
        if (float(self.stop) - float(self.price)) * d >= 0:
            raise ValueError(f"止損 {self.stop} 不在掛單價 {self.price} 的虧損一側")
        if self.target is not None and (float(self.target) - float(self.price)) * d <= 0:
            raise ValueError(f"止盈 {self.target} 不在掛單價 {self.price} 的盈利一側")
        _check_factor(self.size_factor)
        if self.expire_at is not None:
            t = pd.Timestamp(self.expire_at)
            object.__setattr__(self, "expire_at", t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC"))
        eb = self.expire_bars
        if eb is not None and (isinstance(eb, bool) or not isinstance(eb, int) or eb < 1):
            raise ValueError(f"expire_bars 必須是不小於 1 的整數，收到 {eb!r}")


@dataclass(frozen=True)
class CancelOrder:
    """撤銷當前掛單。"""
    reason: str = ""


Instruction = Open | Modify | Close | PlaceOrder | CancelOrder


@dataclass(frozen=True)
class PartialExitView:
    """一次部分平倉。pnl_pips 是這一部分的每手點數；pnl_usd 是這一部分的金額（已計入餘額）。"""
    time: pd.Timestamp
    price: float
    lots: float
    pnl_pips: float
    pnl_usd: float


@dataclass(frozen=True)
class PositionView:
    """lots 是當前（部分平倉後剩下的）手數；initial_lots 是開倉手數；partial_exits 是已做過的部分平倉。"""
    direction: str
    entry_time: pd.Timestamp
    entry_price: float
    lots: float
    stop: float
    target: float | None
    unrealized_pips: float
    initial_lots: float | None = None
    partial_exits: tuple = ()


@dataclass(frozen=True)
class ClosedTradeView:
    """一筆已全部平倉的成交（只讀）。

    lots：開倉手數；exit_price / exit_time：最後一次平倉。pnl_usd 含全部分批的金額，
    pnl_pips 是按開倉手數加權的平均點數（= pnl_usd ÷ 開倉手數每點價值），均已扣點差與滑點。
    exit_reason：stop / both_stop / target / signal_close（數據結束強平發生在最後一次判定之後，策略看不到）。
    """
    trade_id: int
    direction: str
    signal_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry_price: float
    exit_time: pd.Timestamp
    exit_price: float
    lots: float
    exit_reason: str
    pnl_pips: float
    pnl_usd: float
    partial_exits: tuple = ()


@dataclass(frozen=True)
class OrderView:
    """當前掛單（只讀）。bars_left：按 expire_bars 還剩幾次判定撤銷；None 表示沒有按根數的有效期。"""
    kind: str
    direction: str
    price: float
    stop: float
    target: float | None
    size_factor: float
    signal_time: pd.Timestamp
    expire_at: pd.Timestamp | None
    bars_left: int | None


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
    __slots__ = ("_gate", "symbol", "timeframe", "position", "equity", "_digits", "closed_trades", "order")

    def __init__(self, gate, symbol: str, timeframe: str, position: PositionView | None, equity: float,
                 digits: int | None = None, closed_trades: tuple = (), order: OrderView | None = None):
        self._gate = gate
        self.symbol = symbol
        self.timeframe = timeframe
        self.position = position
        self.equity = equity
        self._digits = digits
        self.closed_trades = tuple(closed_trades)     # 平倉成交所在 M1 收盤 ≤ 判定時刻的，舊的在前
        self.order = order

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
