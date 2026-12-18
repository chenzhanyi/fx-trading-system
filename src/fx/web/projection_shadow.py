"""Read-only projection of shadow pipeline journals for the operations UI."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
from pathlib import Path

import pandas as pd

SHADOW_STALE_SECONDS = 300
_DEFAULT_SOURCE_WORKSTATIONS = {
    "fxcm-usdreal03": "windows-office",
    "fxcm-usddemo02": "windows-mt4",
}


def _source_aliases(source: str | None, *, include_served: bool = False) -> set[str]:
    if not isinstance(source, str) or not source:
        return set()
    aliases = {source}
    ws_map = dict(_DEFAULT_SOURCE_WORKSTATIONS)
    try:
        from ..data import config as data_config
        configured = (data_config.settings().get("bridge") or {}).get("source_workstations") or {}
        if isinstance(configured, dict):
            for src, ws in configured.items():
                if isinstance(src, str) and isinstance(ws, str):
                    ws_map[src] = ws
    except Exception:
        pass
    if source in ws_map:
        aliases.add(ws_map[source])
    for src, ws in ws_map.items():
        if ws == source:
            aliases.add(src)
    if include_served:
        try:
            from ..master.adapters import served_sources
            from ..master.policy import load_policy
            served = served_sources(load_policy())
        except Exception:
            served = set()
        if source in served:
            aliases.update(served)
    return aliases


def _root(app) -> Path:
    """Resolve the journal root without creating directories or touching pipelines."""
    configured = getattr(app, "shadow_root", None)
    if configured is not None:
        return Path(configured)
    # Use the same root resolver as the service, which only reads settings/env.
    from ..shadow.runner import journal_root
    return journal_root()


def _utc(value):
    if value is None:
        return None
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp):
            return None
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        else:
            stamp = stamp.tz_convert("UTC")
        return stamp.isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _read_journal(journal):
    """Read the persisted config/status and bar source trail using SQLite ro mode."""
    db_path = journal.path
    wal = Path(str(db_path) + "-wal")
    # immutable=1 prevents SQLite from creating or updating -shm files. It does
    # not consult a WAL, so refuse to present an older checkpoint as current.
    def fingerprint(path):
        try:
            st = path.lstat()
            return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode)
        except FileNotFoundError:
            return None

    before = (fingerprint(db_path), fingerprint(wal))
    if db_path.is_symlink() or wal.is_symlink():
        raise RuntimeError("SHADOW_LEDGER_READ_ERROR")
    if before[1] is not None and before[1][1]:
        raise RuntimeError("SHADOW_LEDGER_BUSY")
    uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        config, status = db.execute("SELECT config, status FROM pipeline WHERE id = 1").fetchone()
        last_time = _utc(json.loads(status).get("last_bar_time"))
        last_row = None
        if last_time:
            ns = pd.Timestamp(last_time).value
            found = db.execute("SELECT row FROM bars WHERE time = ?", (ns,)).fetchone()
            if found:
                last_row = json.loads(found[0])
    after = (fingerprint(db_path), fingerprint(wal))
    if before != after:
        raise RuntimeError("SHADOW_LEDGER_BUSY")
    return json.loads(config), json.loads(status), last_row


def _route(symbol, routes):
    route = routes.get(symbol) if isinstance(routes, dict) else None
    if not isinstance(route, dict) or route.get("mode") != "failover":
        return None
    return {"primary": route.get("primary"), "backup": route.get("backup"),
            "grace_seconds": route.get("grace_seconds"), "enabled": route.get("enabled", False)}


def _pipeline(journal, routes, now, *, admission_closed=False, route_error=None):
    config, status, last_row = _read_journal(journal)
    last_source = status.get("last_bar_source")
    current_source = last_source
    history = []
    history_error = None
    history_exception_class = None
    history_path = journal.directory / "feed_switches.jsonl"
    try:
        if history_path.is_file():
            if history_path.is_symlink():
                raise ValueError("feed switch history is a symbolic link")
            before_history = history_path.stat()
            with history_path.open(encoding="utf-8") as stream:
                for line_number, line in enumerate(stream, start=1):
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError(f"line {line_number} is not an object")
                    history.append({key: event.get(key) for key in
                                    ("time", "recorded_at", "from", "to", "reason")})
            after_history = history_path.stat()
            if (before_history.st_ino, before_history.st_size, before_history.st_mtime_ns) != (
                    after_history.st_ino, after_history.st_size, after_history.st_mtime_ns):
                raise ValueError("feed switch history changed during read")
    except Exception as exc:
        history.clear()
        history_error = "SHADOW_HISTORY_READ_ERROR"
        history_exception_class = type(exc).__name__
    route = _route(config.get("symbol"), routes)
    primary_aliases = _source_aliases(route.get("primary"), include_served=True) if route else set()
    backup_aliases = _source_aliases(route.get("backup")) if route else set()
    if route and config.get("source") not in primary_aliases:
        route["enabled"] = False
    state = str(status.get("state") or "unknown")
    # status.last_bar_time is the last bar actually admitted to strategy execution;
    # journal rows can also include warmup bars and therefore are not a cursor proxy.
    last_time = _utc(status.get("last_bar_time"))
    cursor = _utc(status.get("as_of"))
    evidence_at = min((value for value in (last_time, cursor) if value is not None), default=None)
    # Keep operational state details available while exposing a compact canonical state.
    state_map = {"current": "normal", "running": "normal", "active": "normal", "ok": "normal",
                 "waiting": "waiting", "closed": "waiting", "gap": "action_required", "stale": "stale",
                 "error": "fault", "failed": "fault", "unknown": "unknown"}
    canonical = state_map.get(state, "unknown")
    reason_code = "SHADOW_" + state.upper()
    if state == "current" and (last_time is None or cursor is None):
        canonical = "unknown"
        reason_code = "SHADOW_EVIDENCE_MISSING"
    if admission_closed:
        canonical = "waiting"
        reason_code = "SHADOW_ADMISSION_CLOSED"
    from .projection_status import status_card
    card = status_card(config.get("id") or journal.directory.name, state=canonical,
                       reason_code=reason_code,
                       next_action=("等待系統恢復作業受理。" if reason_code == "SHADOW_ADMISSION_CLOSED" else
                                    "等待下一根 M1" if canonical == "waiting" else
                                    "處理管道缺口" if canonical == "action_required" else
                                    "檢查影子管道錯誤" if canonical == "fault" else
                                    "查看最後一根已處理 M1" if canonical == "stale" else
                                    "檢查影子管道狀態" if canonical == "unknown" else
                                    "影子管道持續處理中"),
                       at=evidence_at, now=now,
                       stale_after=None if admission_closed else SHADOW_STALE_SECONDS,
                       pipeline_state=state,
                       as_of=cursor,
                       **({"display_message": "系統停機中（admission 關閉）"} if admission_closed else {}))
    if card["state"] != "normal" or admission_closed:
        current_source = None
    if route is None:
        failover = ({"state": "unknown", "primary": None, "backup": None,
                     "current_source": None, "last_switch": status.get("last_feed_switch"),
                     "source_transitions": history, "history_error": history_error,
                     "history_source": "feed_switches.jsonl" if history_error else None,
                     "history_reason_code": "PROJECTION_SOURCE_ERROR" if history_error else None,
                     "history_exception_class": history_exception_class,
                     "error": "SHADOW_ROUTE_CONFIG_ERROR" if route_error else None}
                    if route_error or history_error else None)
    else:
        if not route["enabled"]:
            failover_state = "disabled"
        elif admission_closed or card["state"] in ("waiting", "stale"):
            failover_state = "waiting"
        elif card["state"] == "unknown" or not last_source:
            failover_state = "unknown"
        elif last_source in primary_aliases:
            failover_state = "primary"
        elif last_source in backup_aliases:
            failover_state = "backup"
        else:
            failover_state = "unknown"
        failover = {**route, "state": failover_state, "current_source": current_source,
                    "last_switch": status.get("last_feed_switch"),
                    "source_transitions": history, "history_error": history_error,
                    "history_source": "feed_switches.jsonl" if history_error else None,
                    "history_reason_code": "PROJECTION_SOURCE_ERROR" if history_error else None,
                    "history_exception_class": history_exception_class}
    cost = config.get("cost") if isinstance(config.get("cost"), dict) else {}
    measured_quote = None
    estimated_quote = None
    if isinstance(last_row, dict):
        try:
            point = float(last_row.get("point"))
            pip_size = float((config.get("spec") or {}).get("pip_size"))
            spread_pts = float(last_row.get("ask_spread_pts"))
            if point > 0 and pip_size > 0 and spread_pts >= 0:
                quote = {"spread_pips": spread_pts * point / pip_size,
                         "provenance": last_row.get("ask_provenance"),
                         "ask_rule": last_row.get("ask_rule"),
                         "backfill": last_row.get("backfill")}
                if quote["ask_rule"] == "live_avg" and quote["backfill"] is False:
                    measured_quote = quote
                else:
                    estimated_quote = quote
        except (TypeError, ValueError, OverflowError):
            pass
    estimated = {key: cost.get(key) for key in
                 ("mode", "spread_pips", "spread_floor_enabled", "spread_floor_pips",
                  "slippage_pips", "commission_usd_per_lot", "trade_through_pips") if key in cost}
    return {
        "id": config.get("id") or journal.directory.name,
        "strategy": config.get("strategy"), "version": config.get("version"),
        "symbol": config.get("symbol"), "timeframe": config.get("timeframe"),
        "state": card["state"], "pipeline_state": state, "card": card,
        "last_qualified_m1_at": last_time, "cursor": cursor,
        "current_source": current_source, "last_source": last_source,
        "configured_source": config.get("source"),
        "failover": failover,
        "cost": {"configured_estimate": estimated, "measured_quote": measured_quote,
                 "estimated_quote": estimated_quote},
    }


def shadow(app, now=None) -> dict:
    """Return an observational dashboard snapshot; all pipeline databases are opened ro."""
    from ..shadow.runner import journals
    from ..shadow.feed import load_routes
    from .projection_status import admission, status_card

    now = now or datetime.now(timezone.utc)
    source_details = []
    route_error = None
    try:
        routes = load_routes()
    except Exception as exc:
        routes = {}
        route_error = "SHADOW_ROUTE_CONFIG_ERROR"
        source_details.append({"source": "shadow_feed_merge.yaml", "reason_code": "PROJECTION_SOURCE_ERROR",
                               "exception_class": type(exc).__name__})
    try:
        admission_card = admission(app, now)
    except Exception as exc:
        admission_card = status_card("admission", state="fault", reason_code="ADMISSION_READ_ERROR",
                                     next_action="檢查作業受理狀態檔。", now=now,
                                     error=type(exc).__name__)
        source_details.append({"source": "admission.json", "reason_code": "PROJECTION_SOURCE_ERROR",
                               "exception_class": type(exc).__name__})
    admission_closed = admission_card.get("closed") is True
    pipelines = []
    errors = []

    def discover_journals():
        try:
            yield from journals(_root(app))
        except Exception as exc:
            errors.append({"reason_code": "SHADOW_JOURNAL_DISCOVERY_ERROR"})
            source_details.append({"source": "shadow_journal_discovery", "reason_code": "PROJECTION_SOURCE_ERROR",
                                   "exception_class": type(exc).__name__})

    for journal in discover_journals():
        try:
            item = _pipeline(journal, routes, now, admission_closed=admission_closed,
                             route_error=route_error)
            registry = getattr(app, "registry", {}) or {}
            strategy_class = registry.get(item.get("strategy")) if isinstance(registry, dict) else None
            item["strategy_title"] = getattr(strategy_class, "title", None)
            pipelines.append(item)
        except Exception as exc:
            code = str(exc) if str(exc) in ("SHADOW_LEDGER_BUSY", "SHADOW_LEDGER_READ_ERROR") else "SHADOW_LEDGER_READ_ERROR"
            errors.append({"id": journal.directory.name, "reason_code": code})
            source_details.append({"source": "ledger.sqlite3", "pipeline_id": journal.directory.name,
                                   "reason_code": "PROJECTION_SOURCE_ERROR", "exception_class": type(exc).__name__})
            card = status_card(journal.directory.name, state="unknown", reason_code=code,
                               next_action="檢查管道資料及 WAL 狀態。", at=None, now=now,
                               pipeline_state="unknown")
            pipelines.append({"id": journal.directory.name, "state": "unknown",
                              "pipeline_state": "unknown", "card": card,
                              "last_qualified_m1_at": None, "cursor": None,
                              "current_source": None, "configured_source": None,
                              "failover": None, "cost": {}})
    counts = {}
    for item in pipelines:
        state = item["state"]
        group = counts.setdefault(state, {"count": 0, "ids": []})
        group["count"] += 1
        group["ids"].append(item["id"])
    cards = [admission_card]
    all_current = bool(pipelines) and all(p["state"] == "normal" and p.get("card", {}).get("as_of")
                                           for p in pipelines)
    if (all_current and admission_card.get("state") == "normal" and not admission_closed
            and not errors and not route_error):
        observed = min(p["card"]["as_of"] for p in pipelines)
        cards.append(status_card("shadow", state="normal", reason_code="SHADOW_PIPELINES",
                                 next_action="查看影子管道狀態。", at=observed, now=now,
                                 pipeline_count=len(pipelines)))
    if route_error:
        errors.append({"reason_code": route_error})
        if not pipelines:
            cards.append(status_card("shadow_routes", state="fault", reason_code=route_error,
                                     next_action="檢查 failover 路由配置。", now=now))
    source_details.extend({"source": "feed_switches.jsonl", "pipeline_id": p["id"],
                           "reason_code": "PROJECTION_SOURCE_ERROR",
                           "exception_class": (p.get("failover") or {}).get("history_exception_class")}
                          for p in pipelines if (p.get("failover") or {}).get("history_error"))
    source_errors = [{key: detail[key] for key in ("source", "pipeline_id", "reason_code") if key in detail}
                     for detail in source_details]
    return {"cards": cards, "pipelines": pipelines, "counts": counts, "errors": errors,
            "source_errors": source_errors, "source_details": source_details}
