"""Read-only description of the local FX engine contract."""
from __future__ import annotations

import inspect

from fx.backtest import costs, strategy
from fx.data.config import symbols
from fx.data.resample import TIMEFRAMES
from fx import indicators


def capability_catalog() -> dict:
    # Lazy import avoids freeze/strategy import cycles and always reports the current tree hash.
    from fx.stratgen.freeze import deps_sha256

    return {
        "schema": "engine_capabilities_v1",
        "deps_combined": deps_sha256()["combined"],
        "engine": {
            "actions": {name: {"fields": list(cls.__dataclass_fields__)} for name, cls in (
                ("Open", strategy.Open), ("Modify", strategy.Modify), ("Close", strategy.Close),
                ("PlaceOrder", strategy.PlaceOrder), ("CancelOrder", strategy.CancelOrder))},
            "entry_types": list(strategy.ORDER_KINDS) + ["market"],
            "position_limit": 1,
            "required_entry_fields": {"Open": ["direction", "stop"], "PlaceOrder": ["kind", "direction", "price", "stop"]},
            "stop_loss": "required concrete price on Open and PlaceOrder; Modify can change it",
            "take_profit": "optional concrete price; same-M1 stop wins when both touched",
            "partial_exit": "Close.fraction (0,1]; remaining position retains stop/target; trigger logic is strategy-defined",
            "strategy_defined_exits": ["trailing stop via Modify", "time exit via Close"],
            "pending_order_timing": "signal at timeframe close; order begins at first M1 open at/after signal",
            "pending_same_bar": {"at_open_fill": "scan stop and target from that M1; stop wins if both touched",
                                 "intrabar_fill": "same M1 scans stop only; target scan starts next M1"},
            "market_timing": "instruction fills at first M1 open at/after signal",
        },
        "costs": {"fields": list(costs.CostModel.__dataclass_fields__),
                  "modes": ["data", "fixed"], "sizing_fields": list(costs.Sizing.__dataclass_fields__),
                  "sizing_modes": ["fixed", "risk"]},
        "indicators": {name: str(inspect.signature(fn)) for name, fn in inspect.getmembers(indicators, inspect.isfunction)
                       if not name.startswith("_")},
        "timeframes": ["M1", *TIMEFRAMES],
        "instruments": sorted(symbols()),
        # Separate, non-local backend used only by external validation. Its relative-stop entry
        # (RelativeOpen) is NOT accepted by the local engine above; strategy generation for the
        # local engine must not use it.
        "fx_next_backend": fx_next_backend_capabilities(),
    }


def fx_next_backend_capabilities() -> dict:
    """Contract of the fx-next compatible backend (fx.external.fx_next_fill); not the local engine."""
    from . import fx_next_fill

    return {
        "backend": fx_next_fill.BACKEND,
        "scope": "外部驗證專用的 fx-next 相容撮合；本機引擎與策略生成不支援這些欄位",
        "not_for_local_strategy_generation": True,
        "entry_action": "RelativeOpen",
        "entry_fields": {"required": ["direction", "stop_distance"], "optional": ["target_distance", "indicators", "size_factor"],
                         "units": "price", "anchor": "actual_fill"},
        "also_accepts": ["Open (absolute stop/target)", "Close (fraction=1 only)"],
        "instruments": ["EURUSD"],
        "cost_mode": "data",
        "spread_floor_pips": fx_next_fill.SPREAD_FLOOR_PIPS,
        "slippage_per_side_pips": dict(fx_next_fill.SLIPPAGE_BY_TIER),
        "unsupported": ["Modify", "PlaceOrder", "CancelOrder", "partial Close"],
    }
