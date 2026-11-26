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
    }
