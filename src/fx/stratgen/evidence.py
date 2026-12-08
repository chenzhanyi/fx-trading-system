"""Machine-readable raw market-bar evidence for independent strategy audits."""
from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left
from pathlib import Path

import numpy as np
import pandas as pd

from ..data.resample import resample
from ..backtest.strategy import ROUND_GUARD

OHLC_COLUMNS = tuple(
    f"{side}_{part}"
    for side in ("bid", "ask")
    for part in ("open", "high", "low", "close")
)
SCHEMA_VERSION = 1
MAX_ATTACHMENT_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
CUTOFF_RULE = ("cutoff_exclusive = min(last sampled trade exit_time + 1 minute, end_exclusive); "
               "the NPZ holds every M1 row with open time < cutoff_exclusive")
CUTOFF_NOTE = ("A normal exit fills at an M1 open T, so cutoff_exclusive = T + 1 minute = that bar's close and "
               "cutoff_minus_last_m1_close_seconds is 0. When the last sampled trade is a data-end forced exit "
               "(end_of_data), its exit_time is already the CLOSE of the last M1 bar, so cutoff_exclusive may exceed "
               "last_m1_close_time by up to 60 seconds (capped by end_exclusive). Locate the last bar with "
               "last_m1_open_time; do not assert last_m1_open_time + 1 minute == cutoff_exclusive.")


def _utc_ns(values) -> np.ndarray:
    utc = pd.to_datetime(values, utc=True)
    if isinstance(utc, pd.Series):
        utc = utc.dt.tz_localize(None)
    else:
        utc = utc.tz_localize(None)
    return utc.to_numpy(dtype="datetime64[ns]").astype(np.int64)


def _as_utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _floor_lots(raw: float, step: float) -> float:
    return round(math.floor(raw / step + 1e-9) * step, 10)


def _base_lots(sizing, spec: dict, balance: float, entry: float, stop: float) -> float:
    step = float(spec["lot_step"])
    if sizing.mode == "fixed":
        return _floor_lots(float(sizing.lots), step)
    risk_per_lot = abs(float(entry) - float(stop)) * float(spec["contract_size"])
    if risk_per_lot <= 0:
        return 0.0
    return _floor_lots(float(balance) * float(sizing.risk_pct) / 100 / risk_per_lot, step)


# 交易很多的策略（例如剝頭皮）逐筆資金表會撐破 manifest 上限：超過這個量就改存進同一份 npz（不刪任何一筆）。
SIZING_TABLES_INLINE_MAX_BYTES = 256 * 1024

# 截止前全部實際成交的入場索引。舊樣本只有前三欄：讀的人一律按 trade_entries_columns 的欄名取值，不按位置猜。
TRADE_ENTRIES_COLUMNS = ("trade_id", "entry_time_ns", "balance_before_entry", "direction", "exit_reason")
TRADE_ENTRIES_SEMANTICS = {
    "row": "One row per actual platform trade whose entry_time < cutoff_exclusive, sorted by entry time then trade_id.",
    "direction": "Trade direction from the engine trade record: \"long\" or \"short\" (null only if the record has none). "
                 "Use it to check rules that depend on the next/previous trade's direction, e.g. stop-and-reverse.",
    "exit_reason": "Engine exit reason of that trade (e.g. stop, both_stop, target, signal_close, end_of_data); "
                   "null when the trade exits at or after cutoff_exclusive.",
    "legacy": "Older samples only have trade_id, entry_time_ns, balance_before_entry; read columns by name via trade_entries_columns.",
}
BALANCE_TIMELINE_SEMANTICS = {
    "initial": "Row 0 only: type \"initial\", seq 0, trade_id 0, event_time_ns = tuning start, balance_after = initial balance. "
               "It is the starting balance, NOT a trade and NOT a settlement; trade_id 0 is a placeholder. "
               "Skip it when iterating settlements or grouping by trade.",
    "partial": "A partial-close settlement of trade_id; balance_after includes it.",
    "final": "The final (residual) settlement of trade_id when it fully closes; balance_after includes it.",
}


# trade_entries 各欄在 npz 裡的陣列名與型別；舊樣本只有前三欄，照 trade_entries_columns 的實際欄位搬。
_ENTRY_ARRAYS = {
    "trade_id": ("sizing_entries_trade_id", np.int64),
    "entry_time_ns": ("sizing_entries_time_ns", np.int64),
    "balance_before_entry": ("sizing_entries_balance", np.float64),
    "direction": ("sizing_entries_direction", str),
    "exit_reason": ("sizing_entries_exit_reason", str),
}


def _move_large_sizing_tables(platform_context, arrays, npz_name):
    """trade_entries／balance_timeline 太大時搬進 npz 陣列，manifest 只留欄位與陣列名；小的維持內嵌（舊格式不變）。"""
    if not platform_context:
        return platform_context
    entries = platform_context.get("trade_entries")
    timeline = platform_context.get("balance_timeline")
    if not isinstance(entries, list) or not isinstance(timeline, list):
        return platform_context
    size = len(json.dumps(entries)) + len(json.dumps(timeline))
    if size <= SIZING_TABLES_INLINE_MAX_BYTES:
        return platform_context
    out = dict(platform_context)
    columns = list(platform_context.get("trade_entries_columns") or ["trade_id", "entry_time_ns", "balance_before_entry"])
    entry_arrays = []
    for ix, col in enumerate(columns):
        name, dtype = _ENTRY_ARRAYS[col]
        values = [r[ix] for r in entries]
        if dtype is str:
            values = ["" if v is None else str(v) for v in values]
        arrays[name] = np.asarray(values, dtype=dtype)
        entry_arrays.append(name)
    arrays["sizing_timeline_time_ns"] = np.asarray([r[0] for r in timeline], dtype=np.int64)
    arrays["sizing_timeline_seq"] = np.asarray([r[1] for r in timeline], dtype=np.int64)
    arrays["sizing_timeline_trade_id"] = np.asarray([-1 if r[2] is None else r[2] for r in timeline], dtype=np.int64)
    arrays["sizing_timeline_type"] = np.asarray([str(r[3]) for r in timeline], dtype=str)
    arrays["sizing_timeline_balance"] = np.asarray([r[4] for r in timeline], dtype=np.float64)
    out["trade_entries"] = {
        "stored_in_npz": npz_name, "rows": len(entries),
        "arrays": entry_arrays,
        "note": "Too many trades to inline; the same rows (same column order as trade_entries_columns) are in the npz. "
                "In the string arrays an empty string means null (value unknown or not available before cutoff_exclusive).",
    }
    out["balance_timeline"] = {
        "stored_in_npz": npz_name, "rows": len(timeline),
        "arrays": ["sizing_timeline_time_ns", "sizing_timeline_seq", "sizing_timeline_trade_id",
                   "sizing_timeline_type", "sizing_timeline_balance"],
        "note": "Too many events to inline; same rows and column order as balance_timeline_columns. "
                "Row 0 (type initial, trade_id 0, seq 0) is the starting balance, not a trade.",
    }
    return out


def applied_trade_through(spec: dict, pips: float) -> dict:
    """止盈和 limit 單使用的價格偏移與容差，單位與引擎相同。"""
    pips = float(pips)
    offset = float(spec["pip_size"]) * pips if pips else 0.0
    return {"trade_through_pips": pips, "comparison": "trade_through" if offset else "touch",
            "offset_price": offset, "epsilon_price": float(spec["pip_size"]) * 1e-6 if offset else 0.0}


def build_platform_sizing_context(
    trades: list[dict], sampled: list[dict], *, spec: dict, cost, sizing, initial_balance: float,
    start_time, cutoff_time,
) -> dict:
    """Build a compact realized-balance timeline and sizing inputs without exporting cash flows."""
    events = []
    for trade in trades:
        trade_id = int(trade["trade_id"])
        partials = sorted(trade.get("partial_exits") or [], key=lambda p: _as_utc(p["time"]))
        partial_total = 0.0
        for ix, part in enumerate(partials):
            pnl = float(part["pnl_usd"])
            partial_total += pnl
            events.append((_as_utc(part["time"]), trade_id, ix, "partial", pnl))
        if "pnl_usd" not in trade:
            raise ValueError(f"trade {trade_id} lacks realized settlement data")
        residual = float(trade["pnl_usd"]) - partial_total
        events.append((_as_utc(trade["exit_time"]), trade_id, len(partials), "final", residual))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    initial = float(initial_balance)
    cutoff_ns = _as_utc(cutoff_time).value
    balance = initial
    timeline = [[_as_utc(start_time).value, 0, 0, "initial", initial]]
    event_times = []
    balances_after = [initial]
    seq = 0
    for event_time, trade_id, _, kind, cashflow in events:
        if event_time.value >= cutoff_ns:
            break
        seq += 1
        balance += cashflow
        event_times.append(event_time.value)
        balances_after.append(balance)
        timeline.append([event_time.value, seq, trade_id, kind, balance])

    all_entries = []
    balance_by_trade = {}
    for trade in sorted(trades, key=lambda t: (_as_utc(t["entry_time"]), int(t["trade_id"]))):
        trade_id = int(trade["trade_id"])
        entry_time = _as_utc(trade["entry_time"])
        if entry_time.value >= cutoff_ns:
            break
        # Fill occurs at the M1 open before that bar's intrabar event scan. Only
        # settlements strictly earlier than the fill timestamp are available.
        settled = bisect_left(event_times, entry_time.value)
        entry_balance = balances_after[settled]
        direction = trade.get("direction")
        # 出場原因只在出場早於截止時給出，與餘額時間線同一口徑（截止後的結算不出現在附件裡）。
        exit_reason = trade.get("exit_reason") if _as_utc(trade["exit_time"]).value < cutoff_ns else None
        all_entries.append([trade_id, entry_time.value, entry_balance,
                            None if direction is None else str(direction),
                            None if exit_reason is None else str(exit_reason)])
        balance_by_trade[trade_id] = entry_balance

    records = []
    for trade in sorted(sampled, key=lambda t: (pd.Timestamp(t["entry_time"]), int(t["trade_id"]))):
        trade_id = int(trade["trade_id"])
        entry_time = _as_utc(trade["entry_time"])
        balance = balance_by_trade[trade_id]

        entry_for_sizing = float(trade["entry_price"])
        order = trade.get("entry_order")
        if order and order.get("kind") == "limit" and order.get("filled_at_open") and \
                float(trade["entry_price"]) != float(order["price"]):
            # Engine sizes this rare open-through-stop limit fill from the limit price.
            entry_for_sizing = float(order["price"])
        stop = float(trade["initial_stop"])
        records.append({
            "trade_id": trade_id,
            "entry_time_ns": entry_time.value,
            "balance_before_entry": balance,
            "sizing_entry_price": entry_for_sizing,
            "initial_stop": stop,
            "base_lots": _base_lots(sizing, spec, balance, entry_for_sizing, stop),
            "size_factor": float(trade.get("size_factor", 1.0)),
        })

    cost_data = {k: getattr(cost, k) for k in ("mode", "spread_pips", "slippage_pips")}
    # Keep the established zero-cost manifest shape unchanged.
    for key in ("commission_usd_per_lot", "trade_through_pips"):
        value = getattr(cost, key, 0.0)
        if value:
            cost_data[key] = value
    sizing_data = {k: getattr(sizing, k) for k in ("mode", "lots", "risk_pct")}
    context = {
        "initial_balance": initial,
        "cost_model": cost_data,
        "sizing": sizing_data,
        "instrument_spec": dict(spec),
        "base_lots_formula": (
            "fixed: floor(lots/lot_step + 1e-9)*lot_step; risk: "
            "floor((balance_before_entry*risk_pct/100)/(abs(sizing_entry_price-initial_stop)*contract_size)/lot_step + 1e-9)*lot_step"
        ),
        "time_encoding": "UTC epoch nanoseconds, int64",
        "trade_entries_columns": list(TRADE_ENTRIES_COLUMNS),
        "trade_entries_semantics": TRADE_ENTRIES_SEMANTICS,
        "balance_timeline_columns": ["event_time_ns", "seq", "trade_id", "type", "balance_after"],
        "balance_timeline_semantics": BALANCE_TIMELINE_SEMANTICS,
        "trade_entries": all_entries,
        "balance_timeline": timeline,
        "cutoff_exclusive": cutoff_ns,
        "balance_lookup_rule": "For a candidate fill at M1 open T, use the latest balance event with event_time_ns < T. The fill happens before scanning that M1 bar, so no same-bar intrabar settlement is available.",
        "sampled_entries": records,
        "settlement_note": "Initial balance (row 0, type initial, trade_id 0 placeholder) is active before the first decision and is not a trade. Events are ordered by UTC event_time_ns, then trade_id, then within-trade settlement order; seq is the resulting global order. Partial events precede the final settlement for the same trade and timestamp. Each balance_after applies that event. The balance series can be differenced; no cashflow/P&L field or performance statistics are exported.",
    }
    # 舊 cost_model 只列非零選填成本。新證據另列實際值，舊物件未提供就無從證實。
    through = getattr(cost, "trade_through_pips", None)
    if through is None:
        return context
    applied = applied_trade_through(spec, through)
    context["applied_trade_through"] = applied
    if applied["comparison"] == "trade_through":
        epsilon = applied["epsilon_price"]
        offset = applied["offset_price"]
        boundary = ("upper(level) = level + offset − epsilon; "
                    "lower(level) = level − offset + epsilon")
        precision = f"epsilon = pip_size × 1e-6 = {epsilon!r} 價格單位；offset = {offset!r} 價格單位"
        context["trade_through_contract"] = {
            "offset": "offset = pip_size × trade_through_pips; trade_through_pips is pips and offset is in quote-price units",
            "threshold": boundary,
            "precision": precision,
            "long_take_profit": "bid_high >= upper(target)",
            "short_take_profit": "ask_low <= lower(target)",
            "long_limit_entry": "ask_open <= lower(limit_price) at open; ask_low <= lower(limit_price) intrabar",
            "short_limit_entry": "bid_open >= upper(limit_price) at open; bid_high >= upper(limit_price) intrabar",
            "comparison_tolerance": "For nonzero trade-through, upper comparisons subtract epsilon and lower comparisons add epsilon; epsilon = pip_size × 1e-6. Zero trade-through keeps the original touch comparison.",
        }
    return context


def build_rounding_contract(digits: int) -> dict:
    return {
        "function": "fx.backtest.strategy.round_to_digits",
        "digits": int(digits),
        "guard_digits": ROUND_GUARD,
        "guard_stage": "Decimal ROUND_HALF_EVEN to digits + guard_digits",
        "final_stage": "Decimal ROUND_HALF_UP to digits",
        "halfway": "away from zero",
        "input_conversion": "Decimal(repr(float(x)))",
    }


def _cutoff_contract(ns: np.ndarray, cutoff: pd.Timestamp, last_exit_reason: str | None):
    """Explicit relation between cutoff_exclusive and the last M1 row actually in the NPZ.

    Only describes the attachment; it does not change which rows are written.
    """
    if not len(ns):
        return {"rule": CUTOFF_RULE, "last_sampled_exit_reason": last_exit_reason,
                "data_end_forced_exit": last_exit_reason == "end_of_data",
                "cutoff_minus_last_m1_close_seconds": None, "note": CUTOFF_NOTE}, None, None
    last_open = pd.Timestamp(int(ns[-1]), tz="UTC")
    last_close = last_open + pd.Timedelta(minutes=1)
    cut = _as_utc(cutoff)
    return {"rule": CUTOFF_RULE, "last_sampled_exit_reason": last_exit_reason,
            "data_end_forced_exit": last_exit_reason == "end_of_data",
            "cutoff_minus_last_m1_close_seconds": (cut - last_close).total_seconds(),
            "note": CUTOFF_NOTE}, last_open.isoformat(), last_close.isoformat()


def _timeframe_bounds(open_ns: np.ndarray, close_ns: np.ndarray, warmup_ns: int) -> dict:
    """Describe actual attachment bounds without implying rows were clipped to warmup."""
    if not len(open_ns):
        return {
            "rows": 0,
            "first_open_time": None,
            "first_close_time": None,
            "last_open_time": None,
            "last_close_time": None,
            "first_bar_crosses_warmup": False,
        }
    first_open = pd.Timestamp(int(open_ns[0]), tz="UTC")
    first_close = pd.Timestamp(int(close_ns[0]), tz="UTC")
    last_open = pd.Timestamp(int(open_ns[-1]), tz="UTC")
    last_close = pd.Timestamp(int(close_ns[-1]), tz="UTC")
    return {
        "rows": int(len(open_ns)),
        "first_open_time": first_open.isoformat(),
        "first_close_time": first_close.isoformat(),
        "last_open_time": last_open.isoformat(),
        "last_close_time": last_close.isoformat(),
        "first_bar_crosses_warmup": bool(int(open_ns[0]) < warmup_ns < int(close_ns[0])),
    }


def write_ohlc_evidence(
    frame: pd.DataFrame,
    path: Path,
    *,
    symbol: str,
    tuning_start,
    tuning_end,
    warmup_start,
    cutoff_exclusive,
    timeframes: tuple[str, ...] = (),
    platform_context: dict | None = None,
    rounding_contract: dict | None = None,
    last_exit_reason: str | None = None,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> tuple[Path, Path]:
    """Write source M1 bid/ask OHLC and optional volume/source fields through cutoff (exclusive)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    required = {"time", *OHLC_COLUMNS}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"M1 evidence is missing columns: {', '.join(sorted(missing))}")

    cutoff = pd.Timestamp(cutoff_exclusive)
    times = pd.to_datetime(frame["time"], utc=True)
    keep = times < cutoff
    optional_columns = [name for name in ("volume", "source") if name in frame.columns]
    data = frame.loc[keep, ["time", *OHLC_COLUMNS, *optional_columns]].copy()
    times = pd.to_datetime(data.pop("time"), utc=True)
    ns = _utc_ns(times)
    if len(ns) and (np.any(np.diff(ns) <= 0)):
        raise ValueError("M1 evidence times must be strictly increasing and unique")
    arrays = {name: data[name].to_numpy(dtype=np.float64, copy=True) for name in OHLC_COLUMNS}
    arrays["time"] = ns
    if "volume" in optional_columns:
        arrays["volume"] = data["volume"].to_numpy(dtype=np.float64, copy=True)
    if "source" in optional_columns:
        arrays["source"] = data["source"].astype(str).to_numpy(dtype=str, copy=True)
    row_counts = {"M1": len(ns)}
    columns_by_timeframe = {"M1": ["time", *OHLC_COLUMNS, *optional_columns]}
    warmup_ns = _as_utc(warmup_start).value
    timeframe_bounds = {
        "M1": _timeframe_bounds(ns, ns + 60_000_000_000, warmup_ns),
    }
    for tf in sorted(set(timeframes) - {"M1"}):
        source_columns = ["time", *OHLC_COLUMNS]
        if "volume" in frame:
            source_columns.append("volume")
        if "source" in frame:
            source_columns.append("source")
        m1 = frame.loc[keep, source_columns].copy()
        if "volume" not in m1:
            m1["volume"] = 0.0
        bars = resample(m1, tf)
        bars = bars[pd.to_datetime(bars["close_time"], utc=True) <= cutoff]
        open_ns = _utc_ns(bars["open_time"])
        close_ns = _utc_ns(bars["close_time"])
        arrays[f"{tf}_open_time"] = open_ns
        arrays[f"{tf}_close_time"] = close_ns
        for name in OHLC_COLUMNS:
            arrays[f"{tf}_{name}"] = bars[name].to_numpy(dtype=np.float64, copy=True)
        if "volume" in optional_columns:
            arrays[f"{tf}_volume"] = bars["volume"].to_numpy(dtype=np.float64, copy=True)
        if "source" in optional_columns:
            arrays[f"{tf}_source"] = bars["source"].astype(str).to_numpy(dtype=str, copy=True)
        row_counts[tf] = len(close_ns)
        timeframe_bounds[tf] = _timeframe_bounds(open_ns, close_ns, warmup_ns)
        columns_by_timeframe[tf] = [f"{tf}_open_time", f"{tf}_close_time",
                                    *(f"{tf}_{name}" for name in OHLC_COLUMNS),
                                    *([f"{tf}_volume"] if "volume" in optional_columns else []),
                                    *([f"{tf}_source"] if "source" in optional_columns else [])]

    platform_context = _move_large_sizing_tables(platform_context, arrays, path.name)
    np.savez_compressed(path, **arrays)
    size_bytes = path.stat().st_size
    if size_bytes > max_bytes:
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
        raise ValueError(f"OHLC evidence attachment exceeds {max_bytes} bytes ({size_bytes}); refusing to truncate")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    sidecar = path.with_suffix(".json")
    cutoff_contract, last_open, last_close = _cutoff_contract(ns, cutoff, last_exit_reason)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "format": "numpy.npz",
        "timeframe": "M1",
        "time_encoding": "UTC epoch nanoseconds, int64",
        "price_encoding": "float64",
        "columns": ["time", *OHLC_COLUMNS, *optional_columns],
        "timeframes": sorted(row_counts),
        "rows_by_timeframe": row_counts,
        "timeframe_bounds": timeframe_bounds,
        "columns_by_timeframe": columns_by_timeframe,
        "column_semantics": {
            "volume": "source-specific raw field; not a cross-source normalized unit",
            "source": "M1 market-source id; a higher-timeframe value is mixed if source ids differ",
        },
        "volume_contract": {
            "available": "volume" in optional_columns,
            "source_available": "source" in optional_columns,
            "source_values": sorted(set(data["source"].astype(str))) if "source" in optional_columns else [],
            "m1_field": "volume" if "volume" in optional_columns else None,
            "higher_timeframe_field": "<tf>_volume" if "volume" in optional_columns else None,
            "aggregation": "sum of the available M1 volume values in each resampled bar" if "volume" in optional_columns else None,
            "archive_semantics": "The project quality report describes archive-source volume as decimal-valued source volume; its upstream provenance is source-specific.",
            "oanda_semantics": "The project quality report describes OANDA-source volume as an integer quote count.",
            "limitations": "Do not compare values across source types or treat FX bar volume as equity traded volume, trade-by-trade price-volume distribution, Level 2 depth, order flow, or sentiment.",
        },
        "higher_timeframe_gap_policy": (
            "Higher-timeframe OHLC uses the same direct resample of available M1 rows as Gate; "
            "source gaps and partial edge bars are preserved, with no synthetic minutes or edge filtering."
        ),
        "size_bytes": size_bytes,
        "symbol": symbol,
        "tuning_start": pd.Timestamp(tuning_start).isoformat(),
        "end_exclusive": pd.Timestamp(tuning_end).isoformat(),
        "warmup_start": pd.Timestamp(warmup_start).isoformat(),
        "warmup_contract": (
            "warmup_start is the requested lower bound, not a claim that every timeframe has a row at that instant; "
            "this writer retains supplied rows through cutoff_exclusive; upstream verify.py clips supplied M1 rows at warmup_start before they reach this writer. "
            "Higher-timeframe bars are resampled directly from available source M1 rows, so a first bar may open before "
            "warmup_start and close after it; it can be a partial edge bar because upstream M1 rows were clipped at warmup_start. "
            "A bar is available to a decision only when close_time <= decision_time."
        ),
        "time_contract": {
            "encoding": "All attachment timestamps are UTC; M1 time is bar open and its close is open + 60 seconds.",
            "decision_window": (
                "A platform decision bar must have open_time >= tuning_start and close_time <= end_exclusive; the decision "
                "occurs at that bar's close_time. A higher-timeframe bar whose open_time < tuning_start is history only, "
                "even if it closes after tuning_start; it is not a decision bar. Do not emit decisions or hold positions "
                "before tuning_start. warmup_start is the requested history lower bound and is separate from actual starts."
            ),
            "source_m1": "Every supplied source M1 row with open_time < cutoff_exclusive is included; source gaps are preserved.",
            "higher_timeframes": (
                "M5/M15/H1 buckets align to UTC; H4/D1 use America/New_York trading-day boundaries at 17:00 local "
                "with daylight-saving conversion. These platform resampling boundaries do not define any strategy-specific clock."
            ),
            "strategy_clock": (
                "Not inferred or exported: strategy-specific session/day boundaries must be read from its explicit rules; "
                "do not assume they equal platform resampling boundaries."
            ),
            "decision_availability": "A timeframe bar may be used only when its close_time <= decision_time.",
            "cutoff_exclusive": "M1 rows have open_time < cutoff_exclusive; higher-timeframe rows have close_time <= cutoff_exclusive.",
        },
        "cutoff_exclusive": cutoff.isoformat(),
        "last_m1_open_time": last_open,
        "last_m1_close_time": last_close,
        "cutoff_contract": cutoff_contract,
        "rows": len(ns),
        "sha256": digest,
        "platform_context": platform_context,
        "rounding_contract": rounding_contract,
    }
    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    manifest_bytes = manifest_text.encode("utf-8")
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        path.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        raise ValueError(f"OHLC evidence manifest exceeds {MAX_MANIFEST_BYTES} bytes; refusing to omit history")
    sidecar.write_bytes(manifest_bytes)
    return path, sidecar
