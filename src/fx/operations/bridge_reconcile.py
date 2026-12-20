"""Authenticated, local operator intents consumed by the bridge receiver under its lock."""
from __future__ import annotations

import hashlib
import hmac
import fcntl
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc
SCHEMA = "fx-bridge-reconcile-request-v1"
RECEIPT_SCHEMA = "fx-bridge-reconcile-receipt-v1"
REQUEST_TTL_S = 600


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def reconcile_root(state_path: Path) -> Path:
    return Path(state_path).parent / "operations-reconcile"


def _key(root: Path, *, create: bool) -> bytes | None:
    path = root / "request.key"
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".request-key.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if path.is_symlink():
                raise ValueError("bridge local reconciliation key may not be a symlink")
            raw = path.read_bytes()
        except FileNotFoundError:
            if not create:
                return None
            raw = os.urandom(32)
            fd, temp_name = tempfile.mkstemp(prefix=".request-key-", dir=root)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw); stream.flush(); os.fsync(stream.fileno())
                try:
                    os.link(temp_name, path)
                except FileExistsError:
                    raw = path.read_bytes()
            finally:
                Path(temp_name).unlink(missing_ok=True)
    if len(raw) != 32:
        raise ValueError("bridge local reconciliation key is invalid")
    return raw


def _atomic_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".reconcile-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical(value) + b"\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _session_states(symbols: list[str]) -> dict[str, bool | None]:
    """一次對帳使用同一份時段設定與檢查時間。未回報品種時沿用靜態清單。"""
    states: dict[str, bool | None] = dict.fromkeys(symbols)
    try:
        from ..bridge.collection import merged_symbols
        from ..data.config import symbols as load_symbols
        from ..data.quality import open_mask
        import pandas as pd
        base = load_symbols()
        if not states:
            states = dict.fromkeys(base)
        specs = merged_symbols(base)
        now = pd.DatetimeIndex([pd.Timestamp.now(tz="UTC")])
    except Exception:
        return states
    for symbol in states:
        try:
            states[symbol] = bool(open_mask(now, specs[symbol]["session"])[0])
        except Exception:
            continue  # 未知品種或時段無法判讀，保留 None。
    return states


def _all_closed(symbols: list[str], *, session_states=None) -> list[str] | None:
    """所有品種均可確認休市才回傳清單。"""
    states = _session_states(symbols) if session_states is None else session_states
    return sorted(states) if states and all(v is False for v in states.values()) else None


def request_for_source(state_path: Path, source_id: str, *, expected_server: str | None = None,
                       expected_instance: str | None = None, request_id: str | None = None) -> dict:
    """Create a signed, scoped intent only for current reported open gaps."""
    state_path = Path(state_path)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"state": "offline", "error_summary": f"bridge 狀態不可讀：{type(exc).__name__}"}
    updated = state.get("updated_at")
    try:
        age = time.time() - datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return {"state": "unknown", "error_summary": "bridge 狀態時間無效"}
    if not state.get("running") or age > float((state.get("config") or {}).get("stale_after_s", 30)):
        return {"state": "offline", "error_summary": "bridge receiver 未在線"}
    all_sources = state.get("sources") or {}
    source = all_sources.get(source_id)
    if not isinstance(source, dict):
        candidates = [key for key, value in all_sources.items()
                      if isinstance(value, dict)
                      and (expected_server is None or value.get("server") == expected_server)
                      and (key == source_id or key.startswith(source_id + "-i-"))]
        if len(candidates) > 1:
            return {"state": "ambiguous", "candidate_source_ids": sorted(candidates),
                    "error_summary": ("指定來源對應多個有 instance 的來源；未代選來源" if expected_server is None
                                      else "指定 broker server 對應多個有 instance 的來源；未代選來源")}
        if candidates:
            return {"state": "identity_mismatch", "candidate_source_ids": sorted(candidates),
                    "error_summary": "只有帶 instance 的來源；設定要求的精確來源 ID 不存在，未替代"}
        return {"state": "unknown", "error_summary": f"bridge 未見精確來源 {source_id}"}
    if ((expected_server is not None and source.get("server") != expected_server)
            or source.get("instance") != expected_instance):
        return {"state": "identity_mismatch", "error_summary": "實際 bridge source identity 與固定設定不符"}
    resolved_server = source.get("server") if expected_server is None else expected_server
    # 先看時段：該來源的品種全部休市 ⟹ 本來就沒有可補的分鐘；週末 MT4 常自己斷線，不能因此記成故障。
    source_symbols = source.get("symbols") or {}
    symbols = list(source_symbols)
    sessions = _session_states(symbols)
    closed_all = _all_closed(symbols, session_states=sessions)
    if closed_all:
        return {"state": "closed", "source_id": source_id, "closed_symbols": closed_all,
                "checked_at_utc": _now(), "receipt": "市場時段目前關閉；未建立補缺請求"}
    if source.get("connected") is not True:
        return {"state": "offline", "error_summary": "來源 MT4 未連上券商"}
    heartbeat = _epoch(source.get("last_seen"))
    if not heartbeat or time.time() - heartbeat > float((state.get("config") or {}).get("stale_after_s", 30)):
        return {"state": "offline", "error_summary": "指定來源自己的 heartbeat 已過期"}
    if not source_symbols:
        return {"state": "unknown", "source_id": source_id,
                "error_summary": "來源尚無品種 heartbeat，不能判定新鮮或無缺口"}
    targets = []
    source_empty_gaps = []
    stale_symbols = []
    closed_symbols = []
    open_symbols = []
    for symbol, record in sorted(source_symbols.items()):
        last_live = _epoch(record.get("last_live_bar"))
        # A connected EA with an old tail is not evidence of a current clean
        # feed. Closed sessions are reported separately; no new pull is made.
        is_open = sessions[symbol]
        if is_open is None:
            return {"state": "unknown", "error_summary": f"無法判定 {symbol} 的交易時段"}
        if not is_open:
            closed_symbols.append(symbol)
            continue
        open_symbols.append(symbol)
        if not last_live or time.time() - last_live > max(180, 3 * float((state.get("config") or {}).get("heartbeat_s", 10))):
            stale_symbols.append(symbol)
        gaps = record.get("gaps") or {}
        for gap in gaps.values():
            if gap.get("status") == "source_empty":
                source_empty_gaps.append({"symbol": symbol, "start": gap.get("start"), "end": gap.get("end"),
                                          "minutes": gap.get("minutes"), "reason": "receiver 已記為來源無報價"})
                continue
            if gap.get("status") not in {"open", "given_up"}:
                continue
            targets.append({"symbol": symbol, "start": gap.get("start"), "end": gap.get("end"),
                            "before_asked": int(gap.get("asked", 0)),
                            "before_backfill_count": int((record.get("counts") or {}).get("backfill", 0))})
    if not targets:
        if stale_symbols:
            return {"state": "partial", "source_id": source_id, "stale_symbols": stale_symbols,
                    "closed_symbols": closed_symbols, "source_empty_gaps": source_empty_gaps,
                    "checked_at_utc": _now(),
                    "error_summary": "交易時段開啟但來源報價尾端過舊，且 receiver 未列出可補缺區間"}
        if source_empty_gaps:
            return {"state": "partial", "source_id": source_id, "source_empty_gaps": source_empty_gaps,
                    "closed_symbols": closed_symbols, "checked_at_utc": _now(),
                    "error_summary": "receiver 記錄有交易時段分鐘無來源報價；未建立 EA 補缺請求"}
        if closed_symbols and not open_symbols:
            return {"state": "closed", "source_id": source_id, "closed_symbols": closed_symbols,
                    "checked_at_utc": _now(), "receipt": "市場時段目前關閉；未建立補缺請求"}
        return {"state": "fresh", "source_id": source_id,
                "closed_symbols": closed_symbols,
                "checked_at_utc": _now(), "receipt": "來源 heartbeat 與交易時段尾端新鮮，無 open gap"}
    rid = request_id or uuid.uuid4().hex
    body = {"schema": SCHEMA, "request_id": rid, "created_at_utc": _now(),
            "source_id": source_id, "expected_server": resolved_server,
            "expected_instance": expected_instance, "targets": targets,
            "state_snapshot_updated_at": updated}
    secret = _key(reconcile_root(state_path), create=True)
    body["hmac_sha256"] = hmac.new(secret, _canonical(body), hashlib.sha256).hexdigest()
    root = reconcile_root(state_path)
    _atomic_json(root / "requests" / f"{rid}.json", body)
    return {"state": "requested", "request_id": rid, "source_id": source_id,
            "target_count": len(targets), "targets": targets, "requested_at_utc": body["created_at_utc"],
            "source_empty_gaps": source_empty_gaps,
            "receipt_state": "awaiting receiver acknowledgement and EA heartbeat"}


def _write_receipt(root: Path, body: dict):
    _atomic_json(root / "receipts" / f"{body['request_id']}.json", body)


def consume_pending(receiver, only_source: str | None = None) -> list[dict]:
    """Consume signed local requests. Caller must already hold receiver.lock."""
    root = reconcile_root(receiver.state_path)
    requests = root / "requests"
    if not requests.is_dir():
        return []
    secret = _key(root, create=False)
    now = receiver.now()
    outcomes = []
    for path in sorted(requests.glob("*.json")):
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            if only_source is not None and body.get("source_id") != only_source:
                continue
            signature = body.pop("hmac_sha256")
            expected = hmac.new(secret or b"", _canonical(body), hashlib.sha256).hexdigest()
            if (secret is None or not hmac.compare_digest(signature, expected)
                    or body.get("schema") != SCHEMA):
                raise ValueError("request signature/schema rejected")
            created = datetime.fromisoformat(body["created_at_utc"].replace("Z", "+00:00")).timestamp()
            if now - created > REQUEST_TTL_S or created > now + 30:
                raise ValueError("request is expired or from the future")
            source_id = body["source_id"]
            source = receiver.state["sources"].get(source_id)
            if not isinstance(source, dict) or source.get("server") != body.get("expected_server") \
                    or source.get("instance") != body.get("expected_instance"):
                raise ValueError("source identity changed before request consumption")
            if source.get("connected") is not True or now - _epoch(source.get("last_seen")) > receiver.cfg.heartbeat_s * 3:
                raise ValueError("source is not online for reconciliation")
            accepted, skipped = [], []
            for target in body.get("targets", []):
                symbol = target.get("symbol")
                if symbol not in (source.get("symbols") or {}):
                    skipped.append({**target, "reason": "symbol no longer present"}); continue
                ss = receiver._sym(source_id, symbol)
                receiver._refresh_symbol(source_id, symbol, now)
                gap = next((g for g in ss["gaps"].values()
                            if g.get("start") == target.get("start") and g.get("status") in {"open", "given_up"}), None)
                if gap is None:
                    skipped.append({**target, "reason": "gap already resolved, unavailable, or outside current window"}); continue
                gap["asked"] = 0
                ss.setdefault("asked_at", {}).pop(str(int(datetime.fromisoformat(gap["start"].replace("Z", "+00:00")).timestamp())), None)
                accepted.append({**target, "gap_state": "requeued_for_next_EA_heartbeat"})
            receipt = {"schema": RECEIPT_SCHEMA, "request_id": body["request_id"],
                       "source_id": source_id, "state": "awaiting_ea_bars" if accepted else "not_actionable",
                       "accepted_at_utc": datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
                       "targets_accepted": accepted, "targets_skipped": skipped,
                       "note": "bridge will return need on the next ordinary EA heartbeat; no EA command was sent"}
        except Exception as exc:
            rid = body.get("request_id", path.stem) if "body" in locals() and isinstance(body, dict) else path.stem
            receipt = {"schema": RECEIPT_SCHEMA, "request_id": rid, "state": "rejected",
                       "error_summary": f"{type(exc).__name__}: {exc}", "checked_at_utc": _now()}
        _write_receipt(root, receipt)
        done = root / "processed" / path.name
        done.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, done)
        outcomes.append(receipt)
    return outcomes


def observe_backfill(receiver, source_id: str, symbol: str, before: int, after: int,
                     requested_targets: list[dict]) -> list[dict]:
    """Update request receipts from actual receiver data and contiguous gap coverage."""
    from ..bridge.collection import CATALOG_SPECS
    root = reconcile_root(receiver.state_path)
    updated = []
    for path in (root / "receipts").glob("*.json") if (root / "receipts").is_dir() else []:
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if receipt.get("source_id") != source_id or receipt.get("state") not in {"awaiting_ea_bars", "partial"}:
            continue
        touched, all_complete = False, True
        for target in receipt.get("targets_accepted", []):
            start, end = target.get("start"), target.get("end")
            target_symbol = target.get("symbol")
            spec = {**CATALOG_SPECS.get(target_symbol, {}), **(receiver.symbols.get(target_symbol) or {})}
            if not start or not end or spec.get("session") is None:
                all_complete = False
                continue
            minutes = __import__("pandas").date_range(start, end, freq="min", inclusive="left")
            from ..data.quality import open_mask
            try:
                expected_minutes = minutes[open_mask(minutes, spec["session"])]
            except (KeyError, ValueError, TypeError, IndexError, AttributeError):
                all_complete = False
                continue
            frame = receiver.store.read(source_id, target_symbol, start=start, end=end)
            received = set(frame["time"].tolist()) if len(frame) else set()
            missing = [str(t) for t in expected_minutes if t not in received]
            target["expected_open_minutes"] = int(len(expected_minutes))
            target["received_open_minutes"] = int(len(expected_minutes) - len(missing))
            target["missing_open_minutes"] = missing[:120]
            target["contiguous_complete"] = not missing
            target["actual_backfill_count_delta"] = max(0, after - before) if target_symbol == symbol else target.get("actual_backfill_count_delta")
            if missing:
                all_complete = False
            if target_symbol == symbol:
                touched = True
        if touched:
            receipt["state"] = "completed" if all_complete else "partial"
            receipt["checked_at_utc"] = _now()
            if all_complete:
                receipt["completed_at_utc"] = receipt["checked_at_utc"]
            else:
                receipt.pop("completed_at_utc", None)
            receipt["verification"] = "actual bridge store minute coverage checked"
            _write_receipt(root, receipt)
            updated.append(receipt)
    return updated


def _epoch(value) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0
