"""成本模型與手數。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

FIELDS = ("open", "high", "low", "close")


@dataclass(frozen=True)
class CostModel:
    """回測成本設定。風險手數計算不計入直接佣金。"""
    mode: str = "data"               # data：用數據自帶買賣價；fixed：中間價 ± 點差一半
    spread_pips: float | None = None
    slippage_pips: float = 0.0
    commission_usd_per_lot: float = 0.0
    trade_through_pips: float = 0.0

    def __post_init__(self):
        if self.mode not in ("data", "fixed"):
            raise ValueError(f"成本模型只能是 data/fixed，收到 {self.mode!r}")
        if self.mode == "fixed" and (self.spread_pips is None or self.spread_pips < 0):
            raise ValueError("fixed 成本模型須指定非負的 spread_pips")
        if self.slippage_pips < 0:
            raise ValueError("滑點不能為負")
        if not math.isfinite(self.commission_usd_per_lot) or self.commission_usd_per_lot < 0:
            raise ValueError("每手佣金必須為有限非負數值")
        if not math.isfinite(self.trade_through_pips) or self.trade_through_pips < 0:
            raise ValueError("穿價點數必須為有限非負數值")

    def apply(self, m1: pd.DataFrame, pip_size: float) -> pd.DataFrame:
        if self.mode == "data":
            return m1
        out = m1.copy()
        half = self.spread_pips * pip_size / 2
        for f in FIELDS:
            mid = (m1[f"bid_{f}"] + m1[f"ask_{f}"]) / 2
            out[f"bid_{f}"] = mid - half
            out[f"ask_{f}"] = mid + half
        return out


@dataclass(frozen=True)
class Sizing:
    mode: str = "fixed"              # fixed：固定手數；risk：按風險比例
    lots: float = 0.1
    risk_pct: float = 1.0

    def __post_init__(self):
        if self.mode not in ("fixed", "risk"):
            raise ValueError(f"手數方式只能是 fixed/risk，收到 {self.mode!r}")


def check_spec(symbol: str, spec: dict) -> None:
    """帳戶貨幣為美元；只支持以美元報價的品種。"""
    for k in ("pip_size", "contract_size", "min_lot", "lot_step", "quote_currency"):
        if k not in spec:
            raise ValueError(f"{symbol} 的品種規格缺 {k}（config/symbols.yaml）")
    if spec["quote_currency"] != "USD":
        raise NotImplementedError(f"{symbol} 以 {spec['quote_currency']} 報價；目前只支持 USD 報價品種")


def floor_lots(raw: float, step: float) -> float:
    k = math.floor(raw / step + 1e-9)
    return round(k * step, 10)


def size_lots(sizing: Sizing, spec: dict, equity: float, entry: float, stop: float) -> tuple[float, str | None]:
    """返回 (手數, 拒絕原因)。風險法：權益 × 風險% ÷ (止損距離 × 合約大小)，向下取整到步長。"""
    step, min_lot = float(spec["lot_step"]), float(spec["min_lot"])
    if sizing.mode == "fixed":
        lots = floor_lots(sizing.lots, step)
    else:
        per_lot = abs(entry - stop) * float(spec["contract_size"])
        if per_lot <= 0:
            return 0.0, "止損距離為零"
        lots = floor_lots(equity * sizing.risk_pct / 100 / per_lot, step)
    if lots < min_lot - 1e-12:
        return lots, f"手數 {lots} 低於最小手 {min_lot}"
    return lots, None
