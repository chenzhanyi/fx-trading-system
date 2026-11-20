"""Read-only local service and operations snapshot for the menu manager."""
from __future__ import annotations

import json
import importlib.util
from pathlib import Path
import sys
from datetime import datetime, timezone


def operations_snapshot(root=None):
    # Import lazily: scripts/system_manager is the owner of launchd inspection,
    # while this module is imported by the console server.
    project = Path(root or Path(__file__).resolve().parents[3]).resolve()
    source = project / "scripts" / "system_manager.py"
    src_dir = str(project / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    spec = importlib.util.spec_from_file_location("fx_manager_snapshot_owner", source)
    if spec is None or spec.loader is None:
        raise RuntimeError("service manager module is unavailable")
    system_manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(system_manager)
    service_specs = system_manager.service_specs(project)
    services = system_manager._status_result(list(service_specs), service_specs, project)
    try:
        from .cot_status import read_status
        cot = read_status(root=project)
    except Exception as exc:  # status remains readable when optional subsystem is unavailable
        cot = {"state": "unknown", "error_summary": f"{type(exc).__name__}: {exc}"[:240]}
    try:
        from .cot_pull import read_pull_status
        pull = read_pull_status(root=project)
    except Exception as exc:
        pull = {"state": "unknown", "error_summary": f"{type(exc).__name__}: {exc}"[:240]}
    market_receipts = _attach_success_receipts(project, services.get("services", []), cot)
    _recalculate_overall(services)
    console_live = any(row.get("id") == "console" and row.get("state") == "ready"
                       for row in services.get("services", []))
    if console_live:
        # The in-process Server adapter attaches its batch manager snapshot once.
        batches = {"batches": []}
    else:
        try:
            from .batches import BatchOperations
            batches = BatchOperations(repo_root=project, state_root=project / ".cache",
                                      reports_root=project / "reports").listing()
        except Exception as exc:
            batches = {"batches": [], "error_summary": f"批次狀態不可用：{type(exc).__name__}: {exc}"[:240]}
    try:
        from .lifecycle import read_recovery
        recovery = read_recovery(project)
    except Exception as exc:
        recovery = {"schema": "fx-manager-recovery-v1", "state": "unknown",
                    "notice_needed": False, "message": f"無法讀取恢復紀錄：{exc}"}
    return {**services, "cot_report": cot, "pull": pull, "batches": batches,
            "market_receipts": market_receipts,
            "recovery": recovery}


def _attach_success_receipts(root, rows, cot):
    """Report timestamps from actual service events, never from PID/liveness."""
    shadow_path = Path(root) / ".cache" / "service-manager" / "services" / "shadow-work.json"
    try:
        from ..shadow.pass_receipt import configured_ledger_root, validated_receipt
        raw_shadow = json.loads(shadow_path.read_text(encoding="utf-8"))
        shadow = validated_receipt(raw_shadow, configured_ledger_root(root, system_settings()))
    except (OSError, ValueError, TypeError): shadow = {}
    try:
        settings = system_settings()
        state_path = Path(settings.get("bridge", {}).get("state_file", ".cache/bridge/status.json"))
        if not state_path.is_absolute(): state_path = Path(root) / state_path
        bridge_state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError): bridge_state = {}
    sources = bridge_state.get("sources") or {}
    seen_by_source = {sid: data.get("last_seen") for sid, data in sources.items() if isinstance(data, dict)}
    any_seen = max((value for value in seen_by_source.values() if value), default=None)
    now_epoch = datetime.now(timezone.utc).timestamp()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    bridge_config = bridge_state.get("config") or {}
    stale_after = bridge_config.get("stale_after_s")
    if stale_after is None:
        try:
            stale_after = float(system_settings().get("bridge", {}).get("heartbeat_s", 10)) * 3
        except (TypeError, ValueError):
            stale_after = 30
    try:
        stale_after = max(1.0, float(stale_after))
    except (TypeError, ValueError):
        stale_after = 30
    poll = cot.get("poll") or {}; sync = cot.get("sync") or {}
    for row in rows:
        service = row.get("id")
        if service == "console" and row.get("state") == "ready":
            row["last_success_utc"] = now
            row["success_meaning"] = "本次本機 HTTP 健康檢查成功"
            row["error_summary"] = None
        elif service == "console":
            row["error_summary"] = row.get("detail")
        elif service == "bridge":
            row["last_success_utc"] = any_seen
            row["success_meaning"] = "最後收到來源 heartbeat"
        elif service == "shadow":
            row["last_success_utc"] = shadow.get("last_inspection_utc") or shadow.get("last_complete_pass_utc")
            row["success_meaning"] = "最近完成安全巡檢；完整逐管道輪次另列"
            row["last_complete_pass_utc"] = shadow.get("last_complete_pass_utc")
            if not shadow:
                row["success_meaning"] = "尚無可確認的影子巡檢紀錄"
            row["inspection_state"] = shadow.get("inspection_state")
            reasons = shadow.get("pending_reasons") or []
            row["pending_reason"] = "；".join(str(item) for item in reasons) or None
            if row["pending_reason"]:
                row["detail"] = (row.get("detail", "") + "；等待：" + row["pending_reason"]).strip("；")
        elif service == "relay-demo":
            _enrich_relay(row, sources.get("fxcm-usddemo02"), "windows-mt4",
                          "FXCM-USDDemo02", now_epoch, stale_after)
        elif service == "relay-office":
            _enrich_relay(row, sources.get("fxcm-usdreal03"), "windows-office",
                          "FXCM-USDReal03", now_epoch, stale_after)
        elif service == "cot-poll":
            row["last_success_utc"] = poll.get("last_success_utc")
            row["error_summary"] = poll.get("error_summary")
            row["success_meaning"] = "COT 官方來源核對與同步完成"
        elif service == "cot-sync":
            row["last_success_utc"] = sync.get("last_success_utc")
            row["error_summary"] = sync.get("error_summary")
            row["success_meaning"] = "windows-mt4 COT HEAD 同步回執完成"
    return {"bridge_updated_at": bridge_state.get("updated_at"),
            "sources": {sid: {"last_seen": data.get("last_seen"),
                              "last_bars": {symbol: (item or {}).get("last_bar")
                                            for symbol, item in (data.get("symbols") or {}).items()}}
                        for sid, data in sources.items() if isinstance(data, dict)}}


def system_settings():
    from ..data import config
    return config.settings()


def _mark_heartbeat(row, value, now_epoch):
    if not value:
        row["error_summary"] = "尚無此來源的已確認 heartbeat"
        row["heartbeat_state"] = "unknown"
        return
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        row["heartbeat_state"] = "fresh" if now_epoch - stamp <= 120 else "stale"
        if row["heartbeat_state"] == "stale":
            row["error_summary"] = "heartbeat 已超過 120 秒"
    except ValueError:
        row["heartbeat_state"] = "unknown"
        row["error_summary"] = "heartbeat 時刻無法解析"


def _enrich_relay(row, source, host_name, server_name, now_epoch, stale_after):
    """Use only a fresh, authenticated source heartbeat to declare relay ready."""
    source = source if isinstance(source, dict) else {}
    value = source.get("last_seen")
    row["last_success_utc"] = value
    row["success_meaning"] = f"{server_name} 最近通過驗證的來源 heartbeat"
    row["source_server"] = source.get("server") or server_name
    pid_present = bool(row.get("pid"))
    if not pid_present or row.get("state") == "stopped":
        row["state"] = "stopped"
        row["detail"] = f"{host_name} 轉接服務已停止"
        row["error_summary"] = None
        row["heartbeat_state"] = "service_stopped"
        return
    if not value:
        row["state"] = "offline"
        row["detail"] = f"{host_name} 轉接監控運行中，尚無已驗證的 {server_name} heartbeat"
        row["error_summary"] = f"尚無 {server_name} 的已確認 heartbeat"
        row["heartbeat_state"] = "unknown"
        return
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        row["state"] = "offline"
        row["detail"] = f"{host_name} heartbeat 時刻無法解析"
        row["error_summary"] = "heartbeat 時刻無法解析"
        row["heartbeat_state"] = "unknown"
        return
    age = now_epoch - stamp
    row["heartbeat_age_s"] = age
    if age < -5 or age > stale_after:
        row["state"] = "stale" if age >= 0 else "offline"
        row["detail"] = (f"{host_name} 最近 heartbeat 已逾時" if age >= 0
                         else f"{host_name} heartbeat 時刻晚於本機時鐘")
        row["error_summary"] = (f"heartbeat 已超過 {int(stale_after)} 秒" if age >= 0
                                else "heartbeat 時刻晚於本機時鐘")
        row["heartbeat_state"] = row["state"]
        return
    if source.get("connected") is not True:
        row["state"] = "degraded"
        row["detail"] = f"{host_name} heartbeat 有效，但 {server_name} 未連接券商"
        row["error_summary"] = f"{server_name} 回報 connected=false"
        row["heartbeat_state"] = "fresh_broker_down"
        return
    row["state"] = "ready"
    row["detail"] = f"{host_name} 轉接就緒；{server_name} 已連線（heartbeat 已驗證）"
    row["error_summary"] = None
    row["heartbeat_state"] = "fresh_connected"


def _recalculate_overall(snapshot):
    rows = snapshot.get("services") or []
    states = {row.get("state") for row in rows}
    if any(
            item.get("state") == "uncertain" for item in snapshot.get("dependencies", [])):
        snapshot["overall"] = "degraded"
    elif states <= {"ready", "running"} and "running" in states:
        snapshot["overall"] = "running"
    elif states <= {"ready"}:
        snapshot["overall"] = "ready"
    elif states <= {"stopped"}:
        snapshot["overall"] = "stopped"
    else:
        snapshot["overall"] = "degraded"
