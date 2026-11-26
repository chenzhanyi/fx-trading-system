"""Read-only console projection for the persisted portfolio risk account."""
from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from ..data import config as data_config
from .projection_status import status_card

LABELS = {"disabled": "已合併但停用", "missing": "尚無模擬資料",
          "stale": "資料過舊", "normal": "正常"}
UNRECORDED = "未留證"


def _database(settings, root=None):
    value = (settings.get("risk_account") or {}).get("database", "data/risk/accounts.sqlite3")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (Path(root) if root is not None else data_config.ROOT) / path
    return path


def _read_snapshot(path, page, page_size, decision_id=None):
    """Read main+WAL from a private copy so SQLite cannot touch source sidecars."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    wal = Path(str(path) + "-wal")
    for _ in range(3):
        if wal.is_symlink():
            raise ValueError("risk account WAL must not be a symlink")
        before = _sig(path), _sig(wal)
        with tempfile.TemporaryDirectory(prefix="fx-risk-view-") as temp:
            snap = Path(temp) / path.name
            try:
                shutil.copyfile(path, snap)
                if before[1] is not None:
                    shutil.copyfile(wal, Path(str(snap) + "-wal"))
            except FileNotFoundError:
                # WAL may disappear after signature capture (e.g. checkpoint).
                # Retry so a still-existing main database is not misreported empty.
                continue
            if wal.is_symlink():
                raise ValueError("risk account WAL must not be a symlink")
            if before != (_sig(path), _sig(wal)):
                continue
            db = sqlite3.connect(snap.as_uri() + "?mode=ro", uri=True)
            try:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                required = {"state", "decisions", "reservations", "market_bars", "account_events"}
                if not required <= tables:
                    return None
                state = {k: json.loads(v) for k, v in db.execute("SELECT key,value FROM state")}
                total = db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
                events = db.execute("SELECT id,at_ns FROM account_events ORDER BY id DESC LIMIT 1").fetchone()
                offset = (page - 1) * page_size
                rows = db.execute("SELECT decision_id,channel,signal_id,event_ns,config_hash,input_hash,pre_risk,post_risk,first_reason,reasons,phase,payload FROM decisions WHERE (? IS NULL OR decision_id=?) ORDER BY event_ns DESC,decision_id DESC LIMIT ? OFFSET ?",
                                  (decision_id, decision_id, 1 if decision_id else page_size, 0 if decision_id else offset)).fetchall()
                reservations = {}
                for did, state_name, raw, created in db.execute(
                        "SELECT decision_id,state,payload,created_ns FROM reservations"):
                    saved = json.loads(raw)
                    reservations[did] = {"state": state_name, "created_ns": created,
                                         **{k: saved[k] for k in ("risk_usd", "usd_notional", "lots", "symbol")
                                            if k in saved}}
                quotes = {}
                for channel, close_ns, raw in db.execute("SELECT m.channel,m.close_ns,m.payload FROM market_bars m JOIN (SELECT channel,MAX(close_ns) close_ns FROM market_bars GROUP BY channel) latest USING(channel,close_ns)"):
                    quotes[channel] = {"close_ns": close_ns, "bar": json.loads(raw)}
                return {"state": state, "total": total, "events": events,
                        "rows": rows, "reservations": reservations, "quotes": quotes}
            finally:
                db.close()
    raise RuntimeError("risk account changed while reading")


def _sig(path):
    try:
        st = Path(path).stat()
        return st.st_ino, st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return None


def _card(state, reason, at=None, now=None, stale_after=None):
    now = datetime.now(timezone.utc) if now is None else now
    observed_state = {"disabled": "waiting", "missing": "waiting", "stale": "normal", "normal": "normal"}[state]
    base = status_card("risk_account", state=observed_state, reason_code=reason, at=at, now=now,
                       stale_after=stale_after,
                       stale_reason="RISK_ACCOUNT_STALE",
                       owner={"disabled": "系統", "missing": "待前置", "stale": "系統", "normal": "系統"}[state],
                       next_action={"disabled": "在風控設定中啟用後才會開始模擬。",
                                   "missing": "尚未有模擬帳戶資料。", "stale": "等待帳戶觀察更新後再確認。",
                                   "normal": "可檢視目前帳戶與已記錄決策。"}[state])
    if state in ("disabled", "missing"):
        base["label"] = LABELS[state]
    return base


def _json(value):
    if value is None:
        return None
    return json.loads(value)


def _evidence(payload):
    """Expose amounts only when a direct, same-unit pair was persisted."""
    for container in (payload, payload.get("evidence") if isinstance(payload, dict) else None):
        if not isinstance(container, dict):
            continue
        actual, limit = container.get("actual"), container.get("limit")
        shared_unit = container.get("unit")
        if _finite(actual) and _finite(limit):
            au = container.get("actual_unit", shared_unit)
            lu = container.get("limit_unit", shared_unit)
            if au == lu:
                return {"actual": {"value": actual, "unit": au},
                        "limit": {"value": limit, "unit": lu}}
        if (isinstance(actual, dict) and isinstance(limit, dict)
                and _finite(actual.get("value")) and _finite(limit.get("value"))
                and actual.get("unit") == limit.get("unit")):
            return {"actual": actual, "limit": limit}
    return {"actual": UNRECORDED, "limit": UNRECORDED}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def risk_account(settings=None, *, root=None, page=1, page_size=25, now=None, decision_id=None):
    """Build list or detail response. This code never constructs Account or evaluates risk."""
    settings = data_config.settings() if settings is None else settings
    risk_cfg = settings.get("risk_account") or {}
    now = now or datetime.now(timezone.utc)
    if isinstance(now, str):
        now = datetime.fromisoformat(now.replace("Z", "+00:00"))
    now = now.astimezone(timezone.utc)
    if not risk_cfg.get("enabled", False):
        if decision_id is not None:
            return 404, {"error": "找不到這筆風控決策"}
        card = _card("disabled", "RISK_ACCOUNT_DISABLED", now=now)
        empty = {"page": page, "page_size": page_size, "total": 0, "pages": 0, "items": []}
        return 200, {"page": "risk", "as_of": now.isoformat(), "account": card,
                     "snapshot": _empty_snapshot(risk_cfg), "decisions": empty}
    path = _database(settings, root)
    try:
        snap = _read_snapshot(path, page, page_size, decision_id)
    except FileNotFoundError:
        snap = None
    if decision_id is not None and snap is None:
        return 404, {"error": "找不到這筆風控決策"}
    if decision_id is not None and snap is not None and not snap["rows"]:
        return 404, {"error": "找不到這筆風控決策"}
    if snap is None or not snap["events"]:
        if decision_id is not None:
            return 404, {"error": "找不到這筆風控決策"}
        card = _card("missing", "RISK_ACCOUNT_NO_EVENTS", now=now)
        return 200, {"page": "risk", "as_of": now.isoformat(), "account": card,
                     "snapshot": _empty_snapshot(risk_cfg),
                     "decisions": {"items": [], "page": page, "page_size": page_size, "total": 0, "pages": 0}}
    state, total = snap["state"], snap["total"]
    last = int(snap["events"][1] or 0)
    observed = datetime.fromtimestamp(last / 1e9, timezone.utc) if snap["events"] is not None else None
    stale_after = float(risk_cfg.get("stale_minutes", 3)) * 60
    card = _card("normal", "RISK_ACCOUNT_CURRENT", observed.isoformat() if observed else None,
                 now=now, stale_after=stale_after)
    reservations = snap["reservations"]
    items = [_decision_row(row, reservations, state) for row in snap["rows"]]
    state_card = card
    snapshot = _account_snapshot(state, reservations, snap["quotes"])
    result = {"page": "risk", "as_of": now.isoformat(), "account": state_card, "snapshot": snapshot,
              "decisions": {"items": items, "page": page, "page_size": page_size, "total": total,
                            "pages": (total + page_size - 1) // page_size}}
    if decision_id is not None:
        detail = _decision_row(snap["rows"][0], reservations, state)
        result = {"page": "risk", "as_of": now.isoformat(), "account": state_card, "decision": detail}
    return 200, result


def _decision_row(row, reservations, state):
    did, channel, signal, event_ns, config_hash, input_hash, pre, post, first, reasons, phase, raw = row
    payload = _json(raw) or {}
    evidence = _evidence(payload)
    reservation = reservations.get(did)
    stored_cfg = state.get("config") or {}
    version = stored_cfg.get("version") if state.get("config_hash") == config_hash else payload.get("config_version")
    return {"decision_id": did, "channel": channel, "signal_id": signal, "event_ns": event_ns,
            "phase": phase, "first_reason": first, "reasons": _json(reasons) or [],
            "config_version": version, "config_hash": config_hash, "input_hash": input_hash,
            **evidence, "pre_risk": _json(pre), "post_risk": _json(post),
            "market_quote": payload.get("market"), "reservation": reservation}


def _account_snapshot(state, reservations, quotes):
    conf = state.get("config") or {}
    return {"equity": state.get("equity"), "realized_equity": state.get("realized_equity"),
            "peak_equity": state.get("peak_equity"), "day_start_equity": state.get("day_start_equity"),
            "open_risk_usd": state.get("open_risk_usd"), "positions": state.get("positions", {}),
            "orders": state.get("orders", {}), "quotes": quotes,
            "halted": state.get("halted"), "daily_locked": state.get("daily_locked"), "ready": state.get("ready"),
            "reservations": reservations, "config_version": conf.get("version"),
            "config_hash": state.get("config_hash")}


def _empty_snapshot(cfg):
    return {"equity": None, "realized_equity": None, "peak_equity": None, "day_start_equity": None,
            "open_risk_usd": None, "positions": {}, "orders": {}, "quotes": {}, "reservations": {},
            "halted": None, "daily_locked": None, "ready": None,
            "config_version": cfg.get("version"), "config_hash": None}
