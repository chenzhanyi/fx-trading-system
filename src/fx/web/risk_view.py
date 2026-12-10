"""Read-only console projection for the persisted portfolio risk account."""
from __future__ import annotations

import json
import math
import sqlite3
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


def _wal_checksum(data, endian, s0=0, s1=0):
    import struct
    words = struct.unpack(endian + "%dI" % (len(data) // 4), data)
    for i in range(0, len(words), 2):
        s0 = (s0 + words[i] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[i + 1] + s0) & 0xFFFFFFFF
    return s0, s1


def _apply_wal(main: bytes, wal: bytes, info: dict | None = None) -> bytes:
    """Return the database image including every committed WAL transaction, entirely in memory.

    Follows SQLite's WAL recovery rules (salt match + cumulative checksum, stop at the first
    invalid frame, keep only frames up to the last commit frame). Nothing is written to disk.
    """
    import struct
    # Called only for a non-empty WAL; an unreadable header means we cannot know which
    # commits are pending, so raise (caller reports RISK_LEDGER_BUSY, never the old checkpoint).
    if len(wal) < 32:
        raise ValueError("truncated WAL header")
    magic, version, page_size, _seq, salt1, salt2, c1, c2 = struct.unpack(">8I", wal[:32])
    if magic not in (0x377F0682, 0x377F0683):
        raise ValueError("bad WAL magic")
    endian = ">" if magic & 1 else "<"
    if (c1, c2) != _wal_checksum(wal[:24], endian):
        raise ValueError("bad WAL header checksum")
    if version != 3007000:
        raise ValueError("unsupported WAL format version")
    if page_size == 1:
        page_size = 65536
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
        raise ValueError("invalid WAL page size")
    s0, s1 = c1, c2
    pending, committed, size = {}, {}, None
    offset = 32
    while offset + 24 + page_size <= len(wal):
        pgno, commit_size, f1, f2, k1, k2 = struct.unpack(">6I", wal[offset:offset + 24])
        page = wal[offset + 24:offset + 24 + page_size]
        if (f1, f2) != (salt1, salt2) or pgno == 0:
            break
        s0, s1 = _wal_checksum(wal[offset:offset + 8], endian, s0, s1)
        s0, s1 = _wal_checksum(page, endian, s0, s1)
        if (s0, s1) != (k1, k2):
            break
        pending[pgno] = page
        if commit_size:
            committed.update(pending)
            pending, size = {}, commit_size
        offset += 24 + page_size
    if info is not None:
        info["committed_frames"] = bool(committed)
    if size is None:
        return main
    image = bytearray(main[:size * page_size].ljust(size * page_size, b"\0"))
    for pgno, page in committed.items():
        if pgno <= size:
            image[(pgno - 1) * page_size:pgno * page_size] = page
    return bytes(image)


_HAS_DESERIALIZE = hasattr(sqlite3.Connection, "deserialize")  # Python >= 3.11


class RiskLedgerBusy(Exception):
    """A non-empty WAL holds commits not yet in the main file; refuse to show an older checkpoint."""


def _read_snapshot(path, page, page_size, decision_id=None):
    """Zero-write read: main file + committed WAL frames are merged in memory and loaded
    into an in-memory SQLite database. Nothing is written anywhere (no temp copies, no
    -shm/-wal creation, source files untouched). A malformed WAL is reported as busy."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    wal = Path(str(path) + "-wal")
    for _ in range(3):
        if wal.is_symlink():
            raise ValueError("risk account WAL must not be a symlink")
        before = _sig(path), _sig(wal)
        try:
            data = path.read_bytes()
            wal_data = wal.read_bytes() if before[1] is not None else b""
        except FileNotFoundError:
            continue
        if before != (_sig(path), _sig(wal)):
            continue
        if not data:
            return None  # zero-byte main file: no account data yet
        merged, wal_info = data, {"committed_frames": False}
        if wal_data:
            try:
                merged = _apply_wal(data, wal_data, wal_info)
            except Exception as exc:  # malformed WAL: never show an older checkpoint as current
                raise RiskLedgerBusy(str(path)) from exc
        if _HAS_DESERIALIZE:
            if len(merged) >= 20 and merged[18:20] == b"\x02\x02":
                # WAL-mode header; the in-memory image is a rollback-journal database.
                merged = merged[:18] + b"\x01\x01" + merged[20:]
            db = sqlite3.connect(":memory:")
            db.deserialize(merged)
        elif not wal_info["committed_frames"]:
            # Python < 3.11 has no deserialize. With no committed WAL frames the main file is
            # current: immutable=1 opens it without locks, -shm/-wal or any other file creation.
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        else:
            raise RiskLedgerBusy(str(path))
        db.execute("PRAGMA temp_store=MEMORY")  # sorting/paging must never spill to temp files
        db.execute("PRAGMA query_only=ON")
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
    except RiskLedgerBusy:
        if decision_id is not None:
            return 404, {"error": "帳戶庫有尚未寫回主檔的變更，暫時無法讀取這筆決策"}
        card = status_card("risk_account", state="unknown", reason_code="RISK_LEDGER_BUSY", now=now,
                           owner="系統", next_action="帳戶庫有尚未寫回主檔的變更（WAL），稍後再看；本頁不會觸發寫回。")
        return 200, {"page": "risk", "as_of": now.isoformat(), "account": card,
                     "snapshot": _empty_snapshot(risk_cfg),
                     "decisions": {"items": [], "page": page, "page_size": page_size, "total": 0, "pages": 0}}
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
    # A fresh observation confirms an open reservation regardless of its creation time.
    current_reservations = ({key: value for key, value in reservations.items() if value.get("state") == "open"}
                            if card["state"] == "normal" else {})
    historical_reservations = {key: value for key, value in reservations.items() if key not in current_reservations}
    items = [_decision_row(row, reservations, state) for row in snap["rows"]]
    state_card = card
    snapshot = _account_snapshot(state, reservations, snap["quotes"])
    snapshot["scheduled_sizing"] = _scheduled_sizing(risk_cfg, state.get("config") or {})
    snapshot["current_reservations"] = current_reservations
    snapshot["historical_reservations"] = historical_reservations
    result = {"page": "risk", "as_of": now.isoformat(), "account": state_card, "snapshot": snapshot,
              "decisions": {"items": items, "page": page, "page_size": page_size, "total": total,
                            "pages": (total + page_size - 1) // page_size}}
    if decision_id is not None:
        detail = _decision_row(snap["rows"][0], reservations, state)
        result = {"page": "risk", "as_of": now.isoformat(), "account": state_card, "decision": detail}
    return 200, result


def risk_compare_reports():
    """List saved, read-only Account.compare artifacts with evidence status."""
    from .report_files import read_reports

    rows = []
    for filename, report in read_reports(data_config.ROOT, ("reports", "risk", "compare"), "*.json"):
        # Partial compare results remain visible as "證據不足".
        equal = report.get("equal")
        mismatch = report.get("mismatch")
        reason = report.get("reason_code")
        identity_present = "input_hash" in report or "snapshot_id" in report
        evidence_fields = sum((identity_present, "end_event_id" in report, "config_hash" in report))
        cutoff = report.get("end_event_id")
        if not isinstance(cutoff, int) or isinstance(cutoff, bool):
            cutoff = None
        replayed = report.get("replayed") if isinstance(report.get("replayed"), dict) else {}
        replay_state = replayed.get("state") if isinstance(replayed.get("state"), dict) else {}
        replay_cfg = replay_state.get("config") if isinstance(replay_state.get("config"), dict) else {}
        config_version = report.get("config_version")
        if config_version is None or config_version == "":
            config_version = replay_cfg.get("version")
        readable_version = (isinstance(config_version, (str, int)) and not isinstance(config_version, bool)
                            and config_version != "")
        valid_cutoff = cutoff is not None and cutoff >= 0
        recognizable = (evidence_fields >= 2 or isinstance(equal, bool) or isinstance(mismatch, list)
                        or reason == "SNAPSHOT_ADVANCED" or (readable_version and valid_cutoff))
        if not recognizable:
            continue
        config_hash = report.get("config_hash")
        snapshot_id = report.get("snapshot_id") or report.get("input_hash")
        if not isinstance(snapshot_id, (str, int)) or isinstance(snapshot_id, bool):
            snapshot_id = None
        if not isinstance(config_hash, (str, int)) or isinstance(config_hash, bool):
            config_hash = None
        complete = (snapshot_id is not None and snapshot_id != "" and
                    config_hash is not None and config_hash != "" and valid_cutoff)
        latest = report.get("latest_event_id")
        if reason == "SNAPSHOT_ADVANCED" or (cutoff is not None and isinstance(latest, int)
                                               and not isinstance(latest, bool) and latest > cutoff):
            status, label = "advanced", "已推進" if complete else "已推進・證據不足"
        elif not complete or not isinstance(equal, bool):
            status, label = "insufficient", "證據不足"
        else:
            status, label = "compared", "已比對"
        rows.append({
            "filename": filename,
            "status": status,
            "status_label": label,
            "equal": equal if isinstance(equal, bool) else None,
            "result_label": (("一致" if equal else "不一致") if status == "compared" else None),
            "reason_code": reason,
            "message": report.get("message"),
            "version": report.get("version"),
            "config_version": config_version,
            "snapshot_id": snapshot_id,
            "input_hash": report.get("input_hash"),
            "config_hash": config_hash,
            "end_event_id": cutoff,
            "latest_event_id": latest,
            "mismatch_count": len(mismatch) if isinstance(mismatch, list) else 0,
            "mismatch_fields": list(dict.fromkeys(
                item.get("field") for item in (mismatch or [])
                if isinstance(item, dict) and isinstance(item.get("field"), str)
            ))[:20] if isinstance(mismatch, list) else [],
        })
    return 200, {"reports": rows}


def _decision_row(row, reservations, state):
    from ..risk.labels import reason_label

    def display_reason(code):
        if isinstance(code, str) and code:
            label = reason_label(code)
            return label if label != code else None
        return None

    did, channel, signal, event_ns, config_hash, input_hash, pre, post, first, reasons, phase, raw = row
    payload = _json(raw) or {}
    evidence = _evidence(payload)
    reservation = reservations.get(did)
    stored_cfg = state.get("config") or {}
    version = stored_cfg.get("version") if state.get("config_hash") == config_hash else payload.get("config_version")
    if version is None:   # 版本遷移後，舊決策的版本從配置版本史查
        history = state.get("config_history")
        version = next((h.get("version") for h in history if isinstance(h, dict) and h.get("config_hash") == config_hash),
                       None) if isinstance(history, list) else None
    reason_codes = _json(reasons) or []
    return {"decision_id": did, "channel": channel, "signal_id": signal, "event_ns": event_ns,
            "phase": phase, "first_reason": first, "first_reason_label": display_reason(first),
            "reasons": reason_codes, "reason_labels": [display_reason(code) for code in reason_codes] if isinstance(reason_codes, list) else [],
            "config_version": version, "config_hash": config_hash, "input_hash": input_hash,
            "lots": _decision_lots(payload),
            **evidence, "pre_risk": _json(pre), "post_risk": _json(post),
            "market_quote": payload.get("market"), "reservation": reservation}


def _decision_lots(payload):
    """Pipeline lots vs the account's lots for one recorded decision."""
    sizing = payload.get("sizing") if isinstance(payload.get("sizing"), dict) else None
    signal = payload.get("signal") if isinstance(payload.get("signal"), dict) else {}
    if sizing is None:
        lots = signal.get("lots")
        if not _finite(lots):
            return None
        # 照抄管道手數的決策：帳戶手數就是管道手數。
        return {"sizing_mode": "signal_lots", "pipeline": lots, "account": lots}
    return {"sizing_mode": "shared_equity", "pipeline": sizing.get("pipeline_lots"),
            "account": sizing.get("account_lots"), "pipeline_mode": sizing.get("pipeline_mode"),
            "account_equity": sizing.get("account_equity"), "pipeline_balance": sizing.get("pipeline_balance"),
            "account_pnl_usd": sizing.get("account_pnl_usd"), "pipeline_pnl_usd": sizing.get("pipeline_pnl_usd")}


def _position_lots(positions):
    rows = []
    for key, item in sorted((positions or {}).items()):
        if not isinstance(item, dict):
            continue
        account = item.get("lots")
        rows.append({"key": key, "channel": item.get("channel"), "symbol": item.get("symbol"),
                     "direction": item.get("direction"),
                     "pipeline": item.get("pipeline_lots", account), "account": account})
    return rows


def _scheduled_sizing(risk_cfg, stored_cfg):
    """A configured newer version that the account has not reached yet (display only)."""
    version, stored = risk_cfg.get("version"), stored_cfg.get("version")
    if not isinstance(version, int) or not isinstance(stored, int) or version <= stored:
        return None
    return {"version": version, "effective_from": risk_cfg.get("effective_from"),
            "sizing_mode": risk_cfg.get("sizing", "signal_lots")}


def _account_snapshot(state, reservations, quotes):
    conf = state.get("config") or {}
    return {"equity": state.get("equity"), "realized_equity": state.get("realized_equity"),
            "initial_balance": conf.get("initial_balance"),
            "sizing_mode": conf.get("sizing", "signal_lots") if conf else None,
            "position_lots": _position_lots(state.get("positions", {})),
            "peak_equity": state.get("peak_equity"), "day_start_equity": state.get("day_start_equity"),
            "open_risk_usd": state.get("open_risk_usd"), "positions": state.get("positions", {}),
            "orders": state.get("orders", {}), "quotes": quotes,
            "halted": state.get("halted"), "daily_locked": state.get("daily_locked"), "ready": state.get("ready"),
            "manual_mode": state.get("manual_mode", "allow"), "manual_revision": state.get("manual_revision", 0),
            "manual_changed_ns": state.get("manual_changed_ns"), "included": state.get("included", {}),
            "reservations": reservations, "config_version": conf.get("version"),
            "config_hash": state.get("config_hash")}


def _empty_snapshot(cfg):
    return {"equity": None, "realized_equity": None, "peak_equity": None, "day_start_equity": None,
            "initial_balance": None, "sizing_mode": None, "position_lots": [], "scheduled_sizing": None,
            "open_risk_usd": None, "positions": {}, "orders": {}, "quotes": {}, "reservations": {},
            "current_reservations": {}, "historical_reservations": {},
            "halted": None, "daily_locked": None, "ready": None,
            "config_version": cfg.get("version"), "config_hash": None}
