"""成本模型與手數。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

FIELDS = ("open", "high", "low", "close")


def validate_cost_value(value, field: str, *, allow_none: bool = False):
    """Validate a numeric cost setting and preserve its original numeric type."""
    if value is None and allow_none:
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} 必須為有限非負數值")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{field} 必須為有限非負數值")
    return value


def validate_cost_settings(settings: dict) -> dict:
    """Validate cost keys from a settings backtest section, if present."""
    for field in ("spread_pips", "spread_floor_pips", "slippage_pips", "commission_usd_per_lot", "trade_through_pips"):
        if field in settings:
            value = settings[field]
            if field == "spread_floor_pips":
                if not isinstance(value, dict):
                    raise ValueError("spread_floor_pips 必須為品種 → 點差映射")
                for symbol, floor in value.items():
                    validate_cost_value(floor, f"spread_floor_pips[{symbol}]", allow_none=True)
            else:
                validate_cost_value(value, field, allow_none=(field in ("spread_pips", "spread_floor_pips")))
    return settings


def cost_mismatch(params: dict, request: dict) -> str | None:
    """Describe a recorded/requested cost mismatch; only the two added costs default to zero."""
    if not isinstance(params, dict) or not isinstance(request, dict):
        return "invalid params or request"
    fields = (("cost_model", "cost"), ("spread_pips", "spread"), ("spread_floor_pips", "spread_floor_pips"),
              ("slippage_pips", "slippage"),
              ("commission_usd_per_lot", "commission_usd_per_lot"),
              ("trade_through_pips", "trade_through_pips"))
    optional_defaults = {"commission_usd_per_lot": 0.0, "trade_through_pips": 0.0,
                         "spread_floor_pips": None}
    for recorded_key, request_key in fields:
        optional = recorded_key in optional_defaults
        if not optional and request_key not in request:
            return f"{request_key}: missing requested value"
        if not optional and recorded_key not in params:
            return f"{recorded_key}: missing recorded value"
        expected = request.get(request_key, optional_defaults.get(recorded_key))
        recorded = params.get(recorded_key, optional_defaults.get(recorded_key))
        if recorded_key == "cost_model":
            if expected not in ("data", "fixed") or recorded not in ("data", "fixed"):
                return f"{recorded_key}: invalid or missing cost mode"
            if recorded != expected:
                return f"{recorded_key}: expected {expected!r}, got {recorded!r}"
            continue
        allow_none = recorded_key in ("spread_pips", "spread_floor_pips")
        try:
            validate_cost_value(expected, recorded_key, allow_none=allow_none)
            validate_cost_value(recorded, recorded_key, allow_none=allow_none)
        except (TypeError, ValueError, OverflowError):
            return f"{recorded_key}: invalid expected or recorded value"
        if recorded != expected:
            return f"{recorded_key}: expected {expected!r}, got {recorded!r}"
    return None


def backtest_overrides_mismatch(params: dict, request: dict) -> str | None:
    """Validate costs and the recorded backtest overrides used by web jobs."""
    mismatch = cost_mismatch(params, request)
    if mismatch:
        return mismatch
    if any(key not in request for key in ("balance", "sizing", "size")):
        return "missing requested backtest override"
    sizing = request.get("sizing")
    expected = {
        "initial_balance": request.get("balance"),
        "sizing": sizing,
        "risk_pct": request.get("size") if sizing == "risk" else None,
        "lots": request.get("size") if sizing == "fixed" else None,
    }
    for key, value in expected.items():
        if key not in params:
            return f"{key}: missing recorded value"
        if params[key] != value:
            return f"{key}: expected {value!r}, got {params[key]!r}"
    return None


@dataclass(frozen=True)
class CostModel:
    """回測成本設定。風險手數計算不計入直接佣金。"""
    mode: str = "data"               # data：用數據自帶買賣價；fixed：中間價 ± 點差一半
    spread_pips: float | None = None
    slippage_pips: float = 0.0
    commission_usd_per_lot: float = 0.0
    trade_through_pips: float = 0.0
    spread_floor_pips: float | None = None

    def __post_init__(self):
        if self.mode not in ("data", "fixed"):
            raise ValueError(f"成本模型只能是 data/fixed，收到 {self.mode!r}")
        validate_cost_value(self.spread_pips, "spread_pips", allow_none=True)
        validate_cost_value(self.spread_floor_pips, "spread_floor_pips", allow_none=True)
        validate_cost_value(self.slippage_pips, "slippage_pips")
        validate_cost_value(self.commission_usd_per_lot, "commission_usd_per_lot")
        validate_cost_value(self.trade_through_pips, "trade_through_pips")
        if self.mode == "fixed" and self.spread_floor_pips is not None:
            raise ValueError("fixed 成本模型不可設定 spread_floor_pips")
        if self.mode == "fixed" and self.spread_pips is None:
            raise ValueError("fixed 成本模型須指定非負的 spread_pips")

    def apply(self, m1: pd.DataFrame, pip_size: float) -> pd.DataFrame:
        if self.mode == "data" and self.spread_floor_pips is None:
            return m1
        out = m1.copy()
        half = self.spread_pips * pip_size / 2 if self.mode == "fixed" else 0
        for f in FIELDS:
            mid = (m1[f"bid_{f}"] + m1[f"ask_{f}"]) / 2
            if self.mode == "fixed":
                out[f"bid_{f}"] = mid - half
                out[f"ask_{f}"] = mid + half
            else:
                floor_half = self.spread_floor_pips * pip_size / 2
                current_half = (m1[f"ask_{f}"] - m1[f"bid_{f}"]) / 2
                widen = current_half < floor_half
                out[f"bid_{f}"] = m1[f"bid_{f}"].mask(widen, mid - floor_half)
                out[f"ask_{f}"] = m1[f"ask_{f}"].mask(widen, mid + floor_half)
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
