"""Read-only adapter from a shadow Journal into normalized risk observations.

The journal is append-only for bars and ledger rows.  This module deliberately keeps the
source rows as evidence and derives event times without changing any recorded prices.
"""
from __future__ import annotations

import json
import hashlib
import math
from typing import Any

import pandas as pd

from ..backtest import Sizing
from ..backtest.costs import floor_lots, size_lots

_CHANNELS = ("trades", "orders", "rejects")
_MINUTE_NS = 60_000_000_000


def _ns(value: Any) -> int | None:
    if value is None:
        return None
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp):
            return None
        return int(stamp.tz_convert("UTC").value) if stamp.tzinfo else int(pd.Timestamp(value, tz="UTC").value)
    except (TypeError, ValueError, OverflowError):
        return None


def _clean(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _loads(value):
    return _clean(json.loads(value, parse_constant=lambda _: None))


def _json_time(row: dict, name: str) -> int | None:
    return _ns(row.get(name))


def _cursor(cursor):
    cursor = cursor or {}
    return {k: int(cursor.get(k, -1)) for k in (*_CHANNELS, "bars", "skips")}


def _sequence(value, offset=0):
    try:
        return int(value) * 1000 + int(offset)
    except (TypeError, ValueError, OverflowError):
        return int(offset)


def _event(kind, ident, channel, event_ns, signal_ns, row, **fields):
    # Evidence identity excludes mutable raw source rows (such as bars_left/status),
    # but includes the complete normalized semantic payload.
    evidence = {"id": ident, "kind": kind, "event_ns": event_ns,
                "signal_ns": signal_ns, "fields": fields}
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":"),
                                       default=str).encode()).hexdigest()
    return {"id": ident, "channel": channel, "event_ns": event_ns, "signal_ns": signal_ns,
            "input_hash": digest,
            "kind": kind, **fields, "source_row": row}


def _trade_signals(row: dict, symbol: str, spec: dict | None = None, sequence=None):
    tid = row.get("trade_id")
    if tid is None:
        return []
    tid = str(tid)
    base_sequence = _sequence(tid) if sequence is None else _sequence(sequence)
    direction = row.get("direction")
    entry_order = row.get("entry_order") or {}
    event_ns = _json_time(row, "entry_time")
    event_ns = None if event_ns is None else event_ns + _MINUTE_NS
    signal_ns = _json_time(entry_order, "signal_time") or _json_time(row, "signal_time")
    entry = row.get("entry_price")
    stop = row.get("initial_stop", row.get("stop"))
    target = row.get("initial_target", row.get("target"))
    out = [_event("entry", f"trade:{tid}:entry", "trades", event_ns, signal_ns, row,
                  symbol=row.get("symbol", symbol), direction=direction, entry=entry, stop=stop,
                  target=target, lots=row.get("lots"), size_factor=row.get("size_factor", 1),
                  trade_id=tid, order_id=entry_order.get("order_id"),
                  contract_size=(spec or {}).get("contract_size"),
                  pip_size=(spec or {}).get("pip_size"), sequence=base_sequence)]
    for i, part in enumerate(row.get("partial_exits") or (), 1):
        ts = _json_time(part, "time")
        out.append(_event("partial", f"trade:{tid}:partial:{i}", "trades",
                          None if ts is None else ts + _MINUTE_NS, _json_time(part, "signal_time"), part,
                          symbol=row.get("symbol", symbol), direction=direction, lots=part.get("lots"),
                          price=part.get("price"), lots_after=part.get("lots_after"),
                          pnl_usd=part.get("pnl_usd"), trade_id=tid,
                          sequence=base_sequence + i))
    # Modifications are carried in final trade rows and current-position status. IDs are
    # stable across the two observations, so consumers can deduplicate them.
    for i, mod in enumerate(row.get("modifications") or (), 1):
        ts = _json_time(mod, "time")
        out.append(_event("modify", f"trade:{tid}:modify:{i}", "trades",
                          None if ts is None else ts + _MINUTE_NS, _json_time(mod, "signal_time"), mod,
                          symbol=row.get("symbol", symbol), direction=direction, trade_id=tid,
                          field=mod.get("field"), old=mod.get("old"), new=mod.get("new"),
                          sequence=base_sequence + 500 + i))
    exit_ns = _json_time(row, "exit_time")
    if exit_ns is not None:
        if row.get("exit_reason") != "end_of_data":
            exit_ns += _MINUTE_NS
        out.append(_event("exit", f"trade:{tid}:exit", "trades", exit_ns,
                          _json_time(row, "exit_signal_time"), row,
                          symbol=row.get("symbol", symbol), direction=direction,
                          exit=row.get("exit_price"), reason=row.get("exit_reason"),
                          lots=row.get("exit_lots", (row.get("partial_exits") or [{}])[-1].get(
                              "lots_after", row.get("lots"))),
                          pnl_usd=float(row.get("pnl_usd", 0) or 0) - sum(
                              float(p.get("pnl_usd", 0) or 0) for p in row.get("partial_exits") or ()),
                          trade_id=tid, sequence=base_sequence + 999))
    return out


def _order_signals(row: dict, config: dict, balance: float):
    oid = str(row.get("order_id"))
    symbol = config.get("symbol")
    placed = _json_time(row, "placed_time")
    signal = _json_time(row, "signal_time")
    # Sizing is estimated from the balance at placement, reconstructed from earlier
    # realized trade legs. Actual fill lots are never used as placement sizing evidence.
    try:
        sizing = Sizing(**config["sizing"])
        lots, why = size_lots(sizing, config["spec"], balance,
                              float(row["price"]), float(row["stop"]))
        factor = float(row.get("size_factor", 1.0))
        if not why and factor != 1:
            lots = floor_lots(lots * factor, float(config["spec"]["lot_step"]))
            if lots < float(config["spec"]["min_lot"]) - 1e-12:
                lots = None
        if why:
            lots = None
    except (KeyError, TypeError, ValueError, OverflowError):
        lots = None
    place_ns = None if placed is None else placed + _MINUTE_NS
    base_sequence = _sequence(oid)
    fields = {"symbol": symbol, "direction": row.get("direction"), "entry": row.get("price"),
              "stop": row.get("stop"), "target": row.get("target"), "lots": lots,
              "size_factor": row.get("size_factor", 1), "order_id": oid,
              "contract_size": (config.get("spec") or {}).get("contract_size"),
              "pip_size": (config.get("spec") or {}).get("pip_size"),
              "sequence": base_sequence}
    out = [_event("order_place", f"order:{oid}:place", "orders", place_ns, signal, row, **fields)]
    status = row.get("status")
    # Fill corresponds to trade:<id>:entry. Other terminal outcomes release at the
    # aligned close. Expiry timestamp itself is authoritative when explicitly recorded.
    end = _json_time(row, "end_time")
    if status:
        if end is not None and status not in {"expired", "end_of_data"}:
            end += _MINUTE_NS
        release_fields = {**fields, "sequence": base_sequence + 999,
                          "reason": status, "note": row.get("note"), "trade_id": row.get("trade_id")}
        out.append(_event("order_release", f"order:{oid}:release", "orders", end,
                          _json_time(row, "end_signal_time"), row, **release_fields))
    return out


def _active_position_signals(position: dict, symbol: str, spec: dict | None = None):
    tid = position.get("trade_id")
    if tid is None:
        return []
    # Normalize the entry from as-of state using the same stable identity as a later
    # closed ledger row. This exposes open positions before their trade row is appended.
    row = {**position, "trade_id": tid, "symbol": symbol,
           "lots": position.get("entry_lots", position.get("lots")),
           "initial_stop": position.get("initial_stop", position.get("stop")),
           "initial_target": position.get("initial_target", position.get("target"))}
    events = _trade_signals(row, symbol, spec)
    return [s for s in events if s["kind"] in ("entry", "partial", "modify")]


def read_pipeline(journal, cursor=None, effective_ns=None) -> dict:
    """Read a coherent, incremental, read-only view of a shadow Journal.

    ``effective_ns`` is the first risk evaluation instant. Historical bars before it are
    returned only for the configured warmup window. ``cursor`` is per-channel and may be
    persisted verbatim by the consumer.
    """
    # Do not follow a journal file alias into an unrelated location even though the
    # normal shadow discovery path also rejects symlinked pipeline directories.
    if journal.path.is_symlink():
        raise ValueError("shadow journal must not be a symlink")
    cur = _cursor(cursor)
    with journal.connect() as db:
        db.execute("BEGIN")
        config_text, status_text = db.execute(
            "SELECT config, status FROM pipeline WHERE id=1").fetchone()
        config, status = _loads(config_text), _loads(status_text)
        pid = config.get("id", getattr(journal.directory, "name", ""))
        execution = status.get("execution") or {}
        state = execution.get("position")
        newcur = dict(cur)
        rows_by = {}
        for channel in _CHANNELS:
            rows = db.execute("SELECT seq,row FROM ledger WHERE kind=? AND seq>? ORDER BY seq",
                              (channel, cur[channel])).fetchall()
            rows_by[channel] = [(int(seq), _loads(raw)) for seq, raw in rows]
            if rows:
                newcur[channel] = rows[-1][0]
        # Risk replay needs only a preceding closed minute for session/day context;
        # strategy warmup history is not needed by the account engine.
        lower = (int(effective_ns) - 2 * _MINUTE_NS) if effective_ns is not None else None
        bar_query = "SELECT time,row FROM bars WHERE time>?"
        args: list[Any] = [cur["bars"]]
        if lower is not None:
            bar_query += " AND time>=?"
            args.append(lower)
        bar_query += " ORDER BY time"
        bars = []
        last_bar = cur["bars"]
        for t, raw in db.execute(bar_query, args):
            row = _loads(raw)
            ot = int(t)
            if effective_ns is not None and ot + _MINUTE_NS < int(effective_ns) - 2 * _MINUTE_NS:
                continue
            bars.append({**row, "time_ns": ot, "close_ns": ot + _MINUTE_NS,
                         "recv_ns": _json_time(row, "recv_time")})
            last_bar = max(last_bar, ot)
        newcur["bars"] = last_bar
        skip_rows = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skips'").fetchone():
            for start, raw in db.execute("SELECT start,row FROM skips WHERE start>? ORDER BY start",
                                         (cur["skips"],)):
                row = _loads(raw)
                skip_rows.append({**row, "start_ns": int(start), "end_ns": _json_time(row, "end")})
                newcur["skips"] = int(start)

        # Balance before each order is reconstructed in ledger order from initial funds
        # and the realized changes visible before that placement event.
        initial = float(config.get("initial_balance", 0) or 0)
        current_order = execution.get("order")
        order_events = []
        if rows_by["orders"] or current_order:
            all_trades = [_loads(raw) for (raw,) in db.execute(
                "SELECT row FROM ledger WHERE kind='trades' ORDER BY seq")]
            def balance_at(order):
                placed_ns = _json_time(order, "placed_time")
                realized = []
                for trade in all_trades:
                    for part in trade.get("partial_exits") or ():
                        ts = _json_time(part, "time")
                        if ts is not None and placed_ns is not None and ts < placed_ns:
                            realized.append((ts, float(part.get("pnl_usd", 0) or 0)))
                    exit_ns = _json_time(trade, "exit_time")
                    if exit_ns is not None and placed_ns is not None and exit_ns < placed_ns:
                        exit_pnl = float(trade.get("pnl_usd", 0) or 0) - sum(
                            float(part.get("pnl_usd", 0) or 0)
                            for part in trade.get("partial_exits") or ())
                        realized.append((exit_ns, exit_pnl))
                return initial + sum(pnl for _, pnl in realized)

            for _, order in rows_by["orders"]:
                order_events.extend(_order_signals(order, config, balance_at(order)))

        signals = []
        for _, trade in rows_by["trades"]:
            signals.extend(_trade_signals(trade, config.get("symbol", ""), config.get("spec")))
        signals.extend(order_events)
        for seq, reject in rows_by["rejects"]:
            ts = _json_time(reject, "bar_time") or _json_time(reject, "signal_time")
            if _json_time(reject, "bar_time") is not None:
                ts += _MINUTE_NS
            signals.append(_event("reject_evidence", f"reject:{seq}", "rejects", ts,
                                  _json_time(reject, "signal_time"), reject,
                                  symbol=config.get("symbol"), reason=reject.get("reason"),
                                  direction=reject.get("direction"), sequence=_sequence(seq)))
        signals.extend(_active_position_signals(state, config.get("symbol", ""), config.get("spec")) if state else [])
        if current_order:
            # It is still open and absent from terminal order ledger. Estimate lots from
            # as-of balance, explicitly without implying a fill.
            signals.extend(_order_signals({**current_order, "status": None}, config,
                                          balance_at(current_order))[:1])

        safe_status = {k: v for k, v in status.items() if k not in {"cot_evidence"}}
        safe_status["execution"] = execution
        return {"id": pid, "config": config, "status": safe_status,
                "as_of_ns": _ns(status.get("as_of")), "cursor": newcur,
                "signals": sorted((s for s in signals if s.get("event_ns") is not None),
                                  key=lambda s: (s["event_ns"], s["id"])),
                "bars": bars, "skips": skip_rows,
                "paused": status.get("state") == "paused" or bool(status.get("paused"))}

