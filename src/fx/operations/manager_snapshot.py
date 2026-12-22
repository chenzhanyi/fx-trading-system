"""Read-only local service and operations snapshot for the menu manager."""
from __future__ import annotations

import json
import importlib.util
import copy
from pathlib import Path
import sys
import re
from datetime import datetime, timezone

from ..edge.home import market_only
from ..live.gateway_status import account_conflict_notice
from .batches import FIRST_ROUND_HOLD
from .service_health import service_overall


def operations_snapshot(root=None, *, serving_console=False):
    """serving_console=True：由控制台進程自己呼叫（正在回應 /api/operations），控制台直接記為就緒，不回打自己。"""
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
    services = system_manager._status_result(list(service_specs), service_specs, project,
                                             assume_ready=("console",) if serving_console else ())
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
    if serving_console or console_live:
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
    settings = {}
    try:
        settings = system_settings()
        state_path = Path(settings.get("bridge", {}).get("state_file", ".cache/bridge/status.json"))
        if not state_path.is_absolute(): state_path = Path(root) / state_path
        bridge_state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError): bridge_state = {}
    sources = bridge_state.get("sources") or {}
    bindings = (settings.get("bridge") or {}).get("source_workstations") or {}
    probes = next((row.get("workstation_probes") or {} for row in rows
                   if row.get("id") == "research" and row.get("state") == "ready"), {})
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
            row["success_meaning"] = "最近收到的行情來源訊息"
        elif service == "shadow":
            row["last_success_utc"] = shadow.get("last_inspection_utc") or shadow.get("last_complete_pass_utc")
            row["success_meaning"] = "最近完成安全巡檢；完整逐管道輪次另列"
            row["last_complete_pass_utc"] = shadow.get("last_complete_pass_utc")
            if not shadow:
                row["success_meaning"] = "尚無可確認的影子巡檢紀錄"
            row["inspection_state"] = shadow.get("inspection_state")
            reasons = shadow.get("pending_reasons") or []
            row["pending_reason"] = "；".join(str(item) for item in reasons) or None
            from ..shadow.pause_status import summarize as summarize_pause
            pause = summarize_pause(shadow)
            row["pause_summary"] = pause["summary"]
            row["pause_estimate_utc"] = pause["estimate_utc"]
            if pause["summary"]:
                # 與影子頁同一句話（控制台計劃 P0-4）；完整時段清單留在 pending_reason
                row["detail"] = (row.get("detail", "") + "；" + pause["summary"]).strip("；")
            _note_master_stall(row, root, sources)
            _note_edge_shadow_alarm(row, root)
            _note_package_alerts(row, root)
            _note_outage_misses(row, root)
        elif service == "relay-demo" and market_only(settings):
            row["name"] = "家用工作站行情回傳"
            row["market_only"] = True
            row["success_meaning"] = "家用工作站回傳連線，行情心跳另列於歷史數據"
        elif service in ("relay-demo", "relay-office"):
            host, server = (("windows-mt4", "FXCM-USDDemo02") if service == "relay-demo" else
                            ("windows-office", "FXCM-USDReal03"))
            source = _relay_source(sources, bindings, host, server)
            actual_server = (source or {}).get("server") or server
            _enrich_relay(row, source, host, actual_server, now_epoch, stale_after, probe=probes.get(host))
        elif service == "cot-poll":
            row["last_success_utc"] = poll.get("last_success_utc")
            row["error_summary"] = poll.get("error_summary")
            row["success_meaning"] = "COT 官方來源核對與同步完成"
        elif service == "cot-sync":
            row["last_success_utc"] = sync.get("last_success_utc")
            row["error_summary"] = sync.get("error_summary")
            row["success_meaning"] = "windows-mt4 COT HEAD 同步回執完成"
        elif service == "portfolio-risk" and row.get("state") in ("running", "ready"):
            from ..risk.service import PortfolioClient
            snapshot = PortfolioClient(system_settings(), root).snapshot
            row["success_meaning"] = "組合模擬帳戶最近完成巡檢"
            row["last_success_utc"] = snapshot.get("observed_at")
            if snapshot.get("error"):
                row.update(state="degraded", detail=snapshot["error"], error_summary=snapshot["error"])
            elif not row["last_success_utc"]:
                row.update(state="starting", detail="等待組合模擬帳戶首次巡檢")
        elif service == "fxnext-live":
            _enrich_fxnext(row)
        elif service in ("order-gateway", "mt4-order-demo"):
            _enrich_order(row)
    return {"bridge_updated_at": bridge_state.get("updated_at"),
            "sources": {sid: {"last_seen": data.get("last_seen"), "last_heartbeat": data.get("last_heartbeat"),
                              "connected": data.get("connected"),
                              "last_bars": {symbol: (item or {}).get("last_bar")
                                            for symbol, item in (data.get("symbols") or {}).items()}}
                        for sid, data in sources.items() if isinstance(data, dict)}}


MASTER_STALL_S = 600   # 來源已有新根、主 K 線卻沒跟上超過這麼久 ⟹ 影子讀到的行情停住了


def _master_stall_texts(root, sources) -> list[str]:
    """已切主 K 線（serve=true）的品種：來源最後一根比主 K 線前沿新 MASTER_STALL_S 以上 ⟹ 卡在某一分鐘。

    以來源最後一根為準而不是牆鐘：每週五來源停送、週末休市、本機斷網時兩者一起停，不算卡住；
    只有「來源有數據、主 K 線不發布」才報（2026-12-14 實例：等一段沒人確認的缺口，卡了整個週末到開市後）。"""
    import os
    try:
        from ..master.policy import apply_live_collection, load_policy
        override = os.environ.get("FX_MASTER_POLICY")
        policy = load_policy(Path(override) if override else Path(root) / "config" / "master_bars.yaml")
    except Exception:  # noqa: BLE001 — 沒有主 K 線設定就不查
        return []
    settings = system_settings()
    if not override:
        try:
            data_dir = Path(root) / (os.environ.get("FX_DATA_DIR") or settings.get("data_dir") or "data")
            policy = apply_live_collection(policy, data_dir)
        except (OSError, TypeError, ValueError):
            pass  # 仍可使用已驗證的靜態政策檢查原有品種。
    raw = os.environ.get("FX_MASTER_DIR") or (settings.get("master") or {}).get("dir") or "data/master"
    mdir = Path(raw) if Path(raw).is_absolute() else Path(root) / raw
    candidates = [c for c in dict.fromkeys([*(policy.get("priority") or ()), policy.get("serve_as_source")]) if c]
    out = []
    for symbol, on in sorted((policy.get("serve") or {}).items()):
        if not on:
            continue
        last, best_dt = None, None
        for sid in candidates:
            src = (sources or {}).get(sid)
            if not isinstance(src, dict):
                continue
            bar_str = ((src.get("symbols") or {}).get(symbol) or {}).get("last_bar")
            if not bar_str:
                continue
            try:
                bar_dt = datetime.fromisoformat(str(bar_str).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if best_dt is None or bar_dt > best_dt:
                best_dt = bar_dt
                last = bar_str
        try:
            status = json.loads((mdir / symbol / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            status = {}
        front = status.get("frontier")
        if not last or not front or best_dt is None:
            continue
        try:
            lag = (best_dt - datetime.fromisoformat(str(front).replace("Z", "+00:00"))).total_seconds()
        except (ValueError, TypeError):
            continue
        if lag <= MASTER_STALL_S:
            continue
        reason = ((status.get("waiting") or {}).get("reason") or "").strip()
        text = f"主 K 線 {symbol} 停在 {_local_clock(front) or front}，來源已到 {_local_clock(last) or last}"
        out.append(text + (f"：{reason[:160]}" if reason else ""))
    return out


def _note_master_stall(row, root, sources):
    texts = _master_stall_texts(root, sources)
    if not texts:
        return
    problems = [row["error_summary"]] if row.get("error_summary") else []
    for text in texts:
        _note(row, problems, "attention", text)
    row["error_summary"] = "；".join(problems)
    row["detail"] = "；".join(x for x in (row.get("detail"), *texts) if x)


def _edge_shadow_alarm_texts(root) -> list[str]:
    """E2 併帳器的告警（data/edge/<工作站>/shadow_alarm.json，每管道一條）：該管道已停止併帳。"""
    import os
    try:
        pull = ((system_settings().get("edge") or {}).get("pull") or {})
        raw = Path(os.environ.get("FX_EDGE_PULL_DIR") or pull.get("data_dir") or "data/edge")
        base = raw if raw.is_absolute() else Path(root) / raw
        paths = sorted(base.glob("*/shadow_alarm.json"))
    except Exception:  # noqa: BLE001 — 讀不到設定或目錄就不查
        return []
    out = []
    for path in paths:
        try:
            alarms = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out.append(f"工作站影子告警檔讀不懂：{path.parent.name}")
            continue
        for name, item in sorted(alarms.items() if isinstance(alarms, dict) else ()):
            reason = str((item or {}).get("reason") or "原因未記錄") if isinstance(item, dict) else "原因未記錄"
            out.append(f"工作站影子 {name}（{path.parent.name}）停止併帳：{reason[:200]}")
    return out


def _note_edge_shadow_alarm(row, root):
    texts = _edge_shadow_alarm_texts(root)
    if not texts:
        return
    problems = [row["error_summary"]] if row.get("error_summary") else []
    for text in texts:
        _note(row, problems, "attention", text)
    row["error_summary"] = "；".join(problems)
    row["detail"] = "；".join(x for x in (row.get("detail"), *texts) if x)


def _package_alert_texts(root) -> list[str]:
    """E3 策略包匯總的注意事項（data/edge/<工作站>/packages/state.json）：目標單核對不符、工作站拒收策略包。"""
    import os
    try:
        pull = ((system_settings().get("edge") or {}).get("pull") or {})
        raw = Path(os.environ.get("FX_EDGE_PULL_DIR") or pull.get("data_dir") or "data/edge")
        base = raw if raw.is_absolute() else Path(root) / raw
        from ..shadow.package_mirror import alert_texts
        return alert_texts(base) + gateway_alert_texts(base)
    except Exception:  # noqa: BLE001 — 讀不到就不查
        return []


def gateway_alert_texts(base: Path) -> list[str]:
    """E4 工作站下單網關的注意事項（data/edge/<工作站>/gateway/latest.json：當下登入的帳戶摘要）：
    登入真倉而未開啟（有送單條目卻只算不送）、券商規則未確認可對沖（停新增風險）、帳戶回撤全停。"""
    out = []
    for path in sorted(Path(base).glob("*/gateway/latest.json")):
        try:
            g = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(g, dict):
            continue
        ws, login = path.parent.parent.name, g.get("login")
        if notice := account_conflict_notice(g):
            out.append(f"工作站 {ws} 帳號 {login} · {notice}")
        elif g.get("send_state") == "real_unarmed" and g.get("exec_strategies"):
            out.append(f"工作站 {ws} 目前登入真倉（帳號 {login}），真倉未開啟：送單條目只算不送")
        rules = g.get("rules") if isinstance(g.get("rules"), dict) else {}
        if rules and rules.get("mode") != "hedging":
            out.append(f"工作站 {ws} 帳號 {login} 的券商規則未確認可對沖，停新增風險：{str(rules.get('note'))[:160]}")
        risk = g.get("risk") if isinstance(g.get("risk"), dict) else {}
        if risk.get("halted"):
            out.append(f"工作站 {ws} 帳號 {login} 帳戶回撤全停，需人工恢復")
    return out


def _note_package_alerts(row, root):
    texts = _package_alert_texts(root)
    if not texts:
        return
    problems = [row["error_summary"]] if row.get("error_summary") else []
    for text in texts:
        _note(row, problems, "attention", text)
    row["error_summary"] = "；".join(problems)
    row["detail"] = "；".join(x for x in (row.get("detail"), *texts) if x)


OUTAGE_WINDOW_S = 24 * 3600
_OUTAGE_CACHE: dict = {}


def _recent(stamp, now=None) -> bool:
    age = _age_s(stamp, now)
    return age is not None and -300 <= age <= OUTAGE_WINDOW_S


def _direction_word(value) -> str:
    return {"long": "做多", "short": "做空"}.get(value, str(value or "方向未記"))


def _ledger_outage(path: Path):
    """一本影子帳本狀態裡的斷網錯過摘要；按檔案時間快取，沒變就不重讀。"""
    import sqlite3
    try:
        key = tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None
                    for p in (path, path.with_name(path.name + "-wal")))
    except OSError:
        return None
    cached = _OUTAGE_CACHE.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        from contextlib import closing
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id = 1").fetchone()[0])
        value = status.get("network_outage_misses") if isinstance(status, dict) else None
    except Exception:  # noqa: BLE001 — 讀不到就不提示
        value = None
    _OUTAGE_CACHE[path] = (key, value)
    return value


def _outage_miss_texts(root) -> list[str]:
    """最近 24 小時有「斷網錯過」的影子管道（信號時刻在 24 小時內）。"""
    try:
        from ..shadow.pass_receipt import configured_ledger_root
        base = configured_ledger_root(root, system_settings())
        ledgers = sorted(base.glob("*/ledger.sqlite3"))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for path in ledgers:
        summary = _ledger_outage(path)
        last = (summary or {}).get("last") if isinstance(summary, dict) else None
        if not isinstance(last, dict) or not _recent(last.get("signal_time")):
            continue
        out.append(f"影子 {path.parent.name} 因斷網錯過信號：最近一筆 {last.get('signal_time')} "
                   f"{_direction_word(last.get('direction'))}，累計 {summary.get('count')} 筆（錯過的不補下）")
    return out


def _note_outage_misses(row, root):
    texts = _outage_miss_texts(root)
    if not texts:
        return
    problems = [row["error_summary"]] if row.get("error_summary") else []
    for text in texts:
        _note(row, problems, "attention", text)
    row["error_summary"] = "；".join(problems)
    row["detail"] = "；".join(x for x in (row.get("detail"), *texts) if x)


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


def _all_markets_closed(now_epoch: float) -> bool:
    """所有配置品種此刻都在休市時段（按 config/symbols.yaml 的 session）。讀不到配置就當開市（保守）。"""
    try:
        import pandas as pd
        from ..data.config import symbols as load_symbols
        from ..data.quality import open_mask
        stamp = pd.DatetimeIndex([pd.Timestamp(now_epoch, unit="s", tz="UTC")])
        sessions = [spec.get("session") for spec in load_symbols().values() if spec.get("session")]
        return bool(sessions) and not any(bool(open_mask(stamp, session)[0]) for session in sessions)
    except Exception:  # noqa: BLE001
        return False


BARS_REJECT_ATTENTION = 3  # 連續拒收這麼多包就不算就緒（審計 A4）


def _relay_source(sources, bindings, host, server):
    """Only an explicitly bound terminal instance or workstation-keyed entry identifies the workstation."""
    from ..bridge.livestore import source_id

    if isinstance(sources, dict):
        direct = sources.get(host)
        if isinstance(direct, dict):
            return direct
        ws_candidates = [source for sid, source in sources.items()
                         if isinstance(source, dict)
                         and (source.get("workstation") == host or sid.startswith(host + "-i-"))]
        if len(ws_candidates) == 1:
            return ws_candidates[0]
    if not isinstance(bindings, dict):
        return None
    candidates = [source for sid, source in sources.items()
                  if isinstance(source, dict) and bindings.get(sid) == host
                  and source.get("server") == server and isinstance(source.get("instance"), str)
                  and source["instance"] and sid == source_id(server, source["instance"])]
    return candidates[0] if len(candidates) == 1 else None


def _enrich_relay(row, source, host_name, server_name, now_epoch, stale_after, *, probe=None):
    """Describe market liveness from a host-bound terminal, alongside an independent research probe."""
    from ..edge.outbox import parse_iso
    from ..web.offnetwork import PROBE_FRESH_S

    source = source if isinstance(source, dict) else {}
    value = source.get("last_heartbeat")
    row["last_success_utc"] = value
    row["success_meaning"] = f"{host_name} 已登記終端的 {server_name} 心跳"
    row["source_server"] = server_name
    if row.get("conflicting_service"):
        return
    if row.get("unmanaged_process") or row.get("state") == "unmanaged":
        row.update(state="unmanaged", detail=row.get("unmanaged_process") or row.get("detail") or "轉接有未受管理的程序")
        return
    if not row.get("pid") or row.get("state") == "stopped":
        if not row.get("standby_for"):
            row["detail"] = f"{host_name} 轉接服務已停止"
        row.update(state="stopped", error_summary=None, heartbeat_state="service_stopped")
        return
    try:
        recent_probe = isinstance(probe, dict) and -5 <= now_epoch - parse_iso(probe.get("last_checked")) <= PROBE_FRESH_S
    except (ValueError, OverflowError, OSError):
        recent_probe = False
    probe_offline = recent_probe and probe.get("state") == "offline"
    if recent_probe:
        row["workstation_probe"] = {"state": probe.get("state"), "last_checked": probe.get("last_checked")}
    if not value:
        detail = f"{host_name} 轉接的 {server_name} 心跳來源尚未核實"
        if probe_offline:
            detail = f"{host_name} 研究派工探測離線，{server_name} 心跳來源尚未核實"
        row.update(state="offline" if probe_offline else "unknown", detail=detail, error_summary=detail if probe_offline else None,
                   heartbeat_state="unknown")
        return
    try:
        stamp = parse_iso(value)
    except (ValueError, TypeError, OverflowError, OSError):
        row["state"] = "unknown"
        row["detail"] = f"{host_name} heartbeat 時刻無法解析"
        row["error_summary"] = "heartbeat 時刻無法解析"
        row["heartbeat_state"] = "unknown"
        return
    age = now_epoch - stamp
    row["heartbeat_age_s"] = age
    if age > stale_after and _all_markets_closed(now_epoch):
        # 休市時 EA 心跳停住不算問題；開市後仍沒有心跳才轉「注意」（菜單欄審查 2026-11-22）
        row["state"] = "waiting"
        row["detail"] = f"休市中，{host_name} 暫無心跳（最後 {_local_clock(value) or value}）；開市後恢復"
        row["error_summary"] = None
        row["pending_reason"] = row["detail"]
        row["heartbeat_state"] = "closed_market"
        return
    if age < -5 or age > stale_after:
        row["state"] = "stale" if age >= 0 else "offline"
        row["detail"] = (f"{host_name} 最近 heartbeat 已逾時" if age >= 0
                         else f"{host_name} heartbeat 時刻晚於本機時鐘")
        row["error_summary"] = (f"heartbeat 已超過 {int(stale_after)} 秒" if age >= 0
                                else "heartbeat 時刻晚於本機時鐘")
        row["heartbeat_state"] = row["state"]
        return
    if type(source.get("connected")) is not bool:
        row.update(state="unknown", detail=f"{host_name} 心跳未回報券商連線狀態", error_summary=None,
                   heartbeat_state="unknown")
        return
    if not source["connected"]:
        row["state"] = "degraded"
        row["detail"] = f"{host_name} heartbeat 有效，但 {server_name} 未連接券商"
        row["error_summary"] = f"{server_name} 回報 connected=false"
        row["heartbeat_state"] = "fresh_broker_down"
        return
    streak = int(source.get("bars_reject_streak") or 0)
    if streak >= BARS_REJECT_ATTENTION:
        last = source.get("last_bars_reject") or {}
        row["state"] = "degraded"
        row["detail"] = f"{host_name} heartbeat 有效，但 {server_name} 的行情包連續被拒收 {streak} 次"
        row["error_summary"] = f"行情包被拒收：{str(last.get('reason') or '')[:120]}"
        row["heartbeat_state"] = "fresh_bars_rejected"
        return
    row["heartbeat_state"] = "fresh_connected"
    if probe_offline:
        detail = f"{host_name} 的 {server_name} 行情心跳已核實，研究派工探測離線"
        row.update(state="degraded", detail=detail, error_summary=detail)
        return
    row.update(state="ready", detail=f"{host_name} 轉接就緒，{server_name} 已連線（heartbeat 已驗證）",
               error_summary=None)


def _recalculate_overall(snapshot):
    snapshot["overall"] = service_overall(snapshot.get("services") or [])
    if any(item.get("state") == "uncertain" for item in snapshot.get("dependencies", [])):
        snapshot["overall"] = "degraded"


# Stable presentation contract consumed by the native menu, HTTP cards and CLI.
_PRESENTATION = {
    "normal": ("正常", "green"), "waiting": ("等待中", "grayblue"),
    "attention": ("注意", "yellow"), "failure": ("故障", "red"),
}


def _level(state, *, pending=False):
    if state in {"error", "failed", "invalid", "unreadable", "halted", "cancelled", "cancelling", "interrupted", "blocked"}:
        level = "failure"
    elif state in {"degraded", "stale", "offline", "partial", "overdue", "uncertain", "unavailable"}:
        level = "attention"
    elif state in {"ready", "running", "success", "completed", "not_due", "not_overdue", "idle", "available"}:
        level = "normal"
    elif state in {"queued", "waiting", "drill_paused", "awaiting_ea_bars", "awaiting_receiver", "awaiting_heartbeat",
                   "second_round_tracking", "paused", "unknown", "busy", "stopped"}:
        level = "waiting"
    else:
        level = "attention"
    if not pending or level in {"failure", "attention"}:
        return level
    return "waiting"


def _localized(level, detail=None):
    label, color = _PRESENTATION[level]
    return {"level": level, "label": label, "color": color, "detail": detail}


_NETWORK_HINTS = (
    (r"ssh: connect to host (\S+) port \d+: Operation timed out", "連不上 {0}（SSH 逾時）"),
    (r"ssh: connect to host (\S+) port \d+: Connection refused", "{0} 拒絕 SSH 連線"),
    (r"ssh: connect to host (\S+) port \d+: No route to host", "沒有通往 {0} 的網路路徑"),
    (r"ssh: Could not resolve hostname (\S+)", "無法解析主機 {0}"),
)
_HOST_NAMES = {"100.83.90.53": "家裡工作站（100.83.90.53）", "100.86.44.110": "辦公室工作站（100.86.44.110）"}


def _network_hint(message: str) -> str | None:
    """把常見的英文 SSH 連線錯誤翻成看得懂的一句（菜單欄審查 2026-11-22）。"""
    for pattern, template in _NETWORK_HINTS:
        m = re.search(pattern, message)
        if m:
            host = m.group(1).rstrip(":")
            return template.format(_HOST_NAMES.get(host, host))
    return None


def _operator_error(value, state, subsystem="服務"):
    if not value:
        return None
    message = str(value)
    if re.search(r"[\u4e00-\u9fff]", message):
        return message
    hint = _network_hint(message)
    if hint:
        return f"{subsystem}失敗：{hint}"
    if state in {"error", "failed", "offline", "interrupted", "blocked"}:
        return f"{subsystem}執行失敗，請檢查狀態回執"
    if state == "partial":
        return f"{subsystem}尚未完整，請檢查來源回執"
    return f"{subsystem}狀態需檢查"


def _pull_steps(pull):
    names = {"fxcm_demo02": "FXCM Demo", "fxcm_real03": "FXCM Real",
             "cot_poll": "COT 官方來源", "home_sync": "COT 回家同步", "oanda_history": "OANDA 歷史庫"}
    result_rows = []
    for step in pull.get("steps") or []:
        result = step.get("result") or {}
        state = step.get("state", "unknown")
        receipt = result.get("receiver_receipt") or {}
        gaps = result.get("source_empty_gaps") or receipt.get("source_empty_gaps") or []
        minutes = (sum(int(item.get("minutes", 0) or 0) for item in gaps if isinstance(item, dict))
                   if isinstance(gaps, list) and gaps and isinstance(gaps[0], dict) else
                   len(gaps) if isinstance(gaps, list) else int(gaps) if isinstance(gaps, (int, float)) else 0)
        stale = result.get("stale_symbols") or receipt.get("stale_symbols") or []
        unresolved = result.get("unresolved_targets") or receipt.get("unresolved_targets") or []
        targets = result.get("targets") or receipt.get("targets") or []
        confirmed_empty = (bool(minutes) and not stale and not unresolved
            and result.get("state") == state
            and (not result.get("request_id") and not targets and not result.get("target")
                 or receipt.get("state") == "completed"))
        confirmed_no_action = (state in {"fresh", "closed"} and isinstance(step.get("result"), dict)
                               and result.get("state") == state and not stale and not unresolved)
        confirmed_empty_state = state in {"fresh", "closed", "partial", "completed", "success"}
        level = _level(state)
        if confirmed_empty and confirmed_empty_state or confirmed_no_action:
            level = "normal"
        elif stale or unresolved or state == "partial" or state in {"fresh", "closed"} and not confirmed_no_action:
            level = "attention"
        if step.get("id") in {"fxcm_demo02", "fxcm_real03"} and state == "offline":
            level = "failure"
        detail_parts = []
        ws_names = {"windows-office": "辦公室工作站", "windows-mt4": "家用工作站"}
        res_sid = result.get("source_id")
        ws_label = None
        if isinstance(res_sid, str):
            ws_label = ws_names.get(res_sid) or next(
                (label for ws_key, label in ws_names.items() if res_sid.startswith(ws_key + "-i-")), None)
        if ws_label:
            source_name = ws_label
        else:
            source_name = names.get(step.get("id"), step.get("id", "來源"))
            source_name = {"FXCM Demo": "Demo02", "FXCM Real": "Real03"}.get(source_name, source_name)
        if confirmed_empty:
            detail_parts.append(f"{source_name}：{minutes} 分鐘券商無報價，已記錄")
        elif minutes:
            detail_parts.append(f"{source_name}：來源無報價 {minutes} 分鐘")
        if unresolved:
            detail_parts.append(f"仍有 {len(unresolved)} 個目標未完成")
        if stale:
            detail_parts.append(f"仍有 {len(stale)} 個商品資料過期")
        error = step.get("error_summary") or result.get("error_summary")
        if confirmed_no_action and str(error or "").startswith("步驟回傳非成功狀態"):
            # 休市／已是最新：拉取器把非 success 一律寫成這句通用錯誤，實際是「無需補數」，不算部分完成
            error = None
            if result.get("receipt"):
                detail_parts.append(str(result["receipt"]))
        source_empty_note = minutes and any(term in str(error or "") for term in ("來源無報價", "無來源報價", "source empty"))
        if result.get("state") in {"error", "failed"}:
            level = "failure"
        elif error and not source_empty_note and level not in {"failure", "attention"}:
            level = "attention"
        if error and not source_empty_note:
            detail_parts.append(_operator_error(error, result.get("state", state), "行情補數"))
        detail = "；".join(dict.fromkeys(detail_parts)) or None
        outcome = ("completed" if level == "normal" else "partial" if level == "attention" else
                   "failed" if level == "failure" else "waiting")
        result_rows.append({"id": step.get("id"), "name": names.get(step.get("id"), step.get("id")),
            "state": outcome, "level": level, "label": _PRESENTATION[level][0],
            "color": _PRESENTATION[level][1], "outcome": outcome, "detail": detail,
            "started_at_utc": step.get("started_at_utc"), "finished_at_utc": step.get("finished_at_utc")})
    return result_rows


def _pull_summary(steps):
    details = [step.get("detail") for step in steps if step.get("detail")]
    return "；".join(dict.fromkeys(details)) or None


def _batch_detail(row):
    state = row.get("state")
    if state == "paused":
        reason = row.get("pause_reason") or row.get("control", {}).get("reason")
        if not reason and row.get("control", {}).get("pause_requested"):
            reason = "manual_pause"
        reason_labels = {
            "quota_unknown_or_below_25_percent_reserve": "等待 Codex 額度",
            "manual_pause": "操作員暫停", "development_work": "等待開發作業完成",
            "development_busy": "等待開發作業完成",
            "model_policy_changed": "等待模型政策確認",
            "resource_shortage": "等待可用資源", "resource_unavailable": "等待可用資源",
            "resource_timeout": "等待資源時限解除", "resource_limit": "等待可用資源",
            "resource_capacity": "等待可用資源",
        }
        row["pause_reason_label"] = reason_labels.get(str(reason), "原因未記錄")
        explanation = ("（配額未知或剩餘低於 25% 保留線）"
                       if reason == "quota_unknown_or_below_25_percent_reserve" else "")
        return f"{row.get('short_name') or row.get('id')}: 已暫停（{row['pause_reason_label']}）{explanation}"
    if row.get("error_summary"):
        return f"{row.get('short_name') or row.get('id')}: {_operator_error(row['error_summary'], state, '批次') }"
    if state == "second_round_tracking":
        return f"{row.get('short_name') or row.get('id')}: 第二輪追蹤中，尚有項目等待條件滿足"
    if state == "queued":
        return f"{row.get('short_name') or row.get('id')}: 排隊等待執行"
    return None


def _shadow_summary(value):
    """Summarize long spread-missing period lists while retaining full raw detail."""
    if not isinstance(value, str) or "缺 " not in value:
        return value
    parts = []
    for match in re.finditer(r"([A-Z0-9]+) 缺 ([^；]+)", value):
        periods = [item.strip() for item in match.group(2).split(",") if item.strip()]
        if len(periods) > 8:
            parts.append(f"{match.group(1)} 缺 {len(periods)} 個時段（{periods[0]} 至 {periods[-1]}）")
        elif periods:
            parts.append(f"{match.group(1)} 缺 {', '.join(periods)}")
    if not parts:
        return value[:240]
    prefix = value.split("：", 1)[0]
    weekdays = {"Mon": "週一", "Tue": "週二", "Wed": "週三", "Thu": "週四", "Fri": "週五", "Sat": "週六", "Sun": "週日"}
    summary = f"{prefix}：" + "；".join(parts)
    return re.sub(r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)/(\d{2})\b",
                  lambda m: f"{weekdays[m.group(1)]} {m.group(2)} 時", summary)


_SEVERITY = {"normal": 0, "waiting": 1, "attention": 2, "failure": 3}
GATEWAY_CYCLE_S = 30          # 網關狀態檔的刷新週期（settings live_gateway.cycle_s 可覆蓋）；停更判據＝3 倍
STALE_CYCLES = 3


def _note(row, problems, level, text):
    """記一條問題：文字進詳情，等級抬高這一行（只升不降），讓整體摘要跟著變色。"""
    problems.append(text)
    if _SEVERITY[level] > _SEVERITY.get(row.get("problem_level") or "normal", 0):
        row["problem_level"] = level


def _age_s(stamp, now=None):
    try:
        return ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                ).total_seconds() if stamp else None
    except (ValueError, TypeError):
        return None


def _enrich_fxnext(row):
    """fx-next lane（只記不送）：心跳取 lane.json，各管道狀態取 status.json；讀不到只留原狀態，不報錯。"""
    import json as _json
    try:
        from ..live.fx_next_lane import lane_root
        root = lane_root()
        lane = _json.loads((root / "lane.json").read_text(encoding="utf-8"))
    except Exception:
        row["success_meaning"] = "尚無 fx-next lane 心跳紀錄"
        return
    row["last_success_utc"] = lane.get("wall_clock")
    row["success_meaning"] = "fx-next lane 最近一輪巡檢完成（只記不送）"
    problems = []
    try:
        from ..live.fx_next_lane import lane_settings
        poll = lane_settings(system_settings())["poll_seconds"]
    except Exception:
        poll = 10.0
    limit = max(STALE_CYCLES * poll, 120.0)       # 一輪含紙上對照可能較長，留底 2 分鐘
    age = _age_s(lane.get("wall_clock"))
    if age is not None and age > limit:
        _note(row, problems, "failure", f"fx-next lane 停更：{int(age)} 秒沒有完成巡檢")
    for pid in lane.get("pipelines") or []:
        try:
            st = _json.loads((root / pid / "status.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if st.get("state") in ("paused", "error", "gap", "warmup_incomplete"):
            _note(row, problems, "failure" if st.get("state") == "error" else "attention",
                  f"{pid}：{st.get('state')}（{st.get('reason')}）")
        misses = st.get("network_outage_misses")
        last = (misses or {}).get("last") if isinstance(misses, dict) else None
        if isinstance(last, dict) and _recent(last.get("as_of_bar")):
            _note(row, problems, "attention",
                  f"{pid} 因斷網錯過信號：最近一筆 {last.get('as_of_bar')} {_direction_word(last.get('side'))}，"
                  f"累計 {misses.get('count')} 筆（錯過的不補下）")
    row["error_summary"] = "；".join(problems) or None
    # 紙上對照期（只讀對照結果；讀不到就不列）
    compare = []
    try:
        from ..live import paper_compare as pc
        from ..live.fx_next_registry import load_registry
        for spec in load_registry():
            if not spec.compare:
                continue
            rep = pc.read_report(spec.id)
            s = (rep or {}).get("summary") or {}
            compare.append({"pipeline": spec.id, "text": pc.summary_text(spec.id, rep), "pass": s.get("pass"),
                            "days_elapsed": s.get("days_elapsed"), "trades_compared": s.get("trades_compared"),
                            "unexplained": s.get("unexplained"), "generated_at": (rep or {}).get("generated_at")})
    except Exception:
        compare = []
    row["paper_compare"] = compare
    if compare:
        row["detail"] = "；".join(x for x in (row.get("detail"), *(c["text"] for c in compare)) if x)


ORDER_EA_ONLINE_S = 30


def order_ea_status(st: dict, now: datetime | None = None) -> dict:
    """下單 EA 在線與否：只看網關收到的 EA 快照（帳號、服務器、是否模擬、trade_allowed、最後快照時間）。
    attached 模式（EA 掛在原有 MT4 上）時這是唯一依據；年齡由最後快照時刻現算，網關停了也不會顯示成「在線」。"""
    ea = (st or {}).get("ea") or {}
    now = now or datetime.now(timezone.utc)
    last = ea.get("last_book_at")
    try:
        age = (now - datetime.fromisoformat(last)).total_seconds() if last else None
    except ValueError:
        age = None
    term = ea.get("terminal") or {}
    out = {"online": age is not None and age <= ORDER_EA_ONLINE_S, "age_s": None if age is None else int(age),
           "last_book_at": last, "login": ea.get("login"), "server": ea.get("server"),
           "trade_mode": ea.get("trade_mode"), "trade_allowed": term.get("trade_allowed"),
           "connected": term.get("connected"), "guard_ok": term.get("guard_ok")}
    if age is None:
        out["text"] = "下單 EA：尚未連上"
    elif not out["online"]:
        out["text"] = f"下單 EA：離線 {int(age)} 秒"
    else:
        flags = []
        if out["trade_mode"] != "demo":
            flags.append("非模擬帳戶")
        if not out["connected"]:
            flags.append("未連券商")
        if not out["trade_allowed"]:
            flags.append("未允許自動交易")
        if not out["guard_ok"]:
            flags.append("EA 守衛未過")
        out["text"] = (f"下單 EA：在線（#{out['login']} {out['server']}）"
                       + ("；" + "、".join(flags) if flags else ""))
    return out


def _halt_from_close_all(halt, last) -> bool:
    """目前的人工全停是不是那次全部平倉設下的：來源標記為 close_all（舊記錄看原因前綴），且不早於該次確認。"""
    if not halt or not last:
        return False
    if (halt.get("source") or ("close_all" if str(halt.get("reason") or "").startswith("全部平倉") else None)) != "close_all":
        return False
    h, c = _age_s(halt.get("at")), _age_s(last.get("at"))
    return h is None or c is None or h <= c      # 全停發生得比確認晚（年齡更小）＝之後另行手動全停

def _enrich_order(row):
    """下單網關／無介面下單 MT4：都以網關狀態檔裡「下單 EA 經 v2 回報的快照」為成功依據；讀不到只留原狀態。"""
    import json as _json
    try:
        from ..live.routing import gateway_dir
        st = _json.loads((gateway_dir(system_settings()) / "status.json").read_text(encoding="utf-8"))
    except Exception:
        row["success_meaning"] = "尚無下單網關狀態紀錄"
        return
    ea = st.get("ea") or {}
    problems = []
    if row.get("id") == "order-gateway":
        row["last_success_utc"] = st.get("updated_at")
        try:
            cycle = float((system_settings().get("live_gateway") or {}).get("cycle_s") or GATEWAY_CYCLE_S)
        except (TypeError, ValueError):
            cycle = float(GATEWAY_CYCLE_S)
        gap = _age_s(st.get("updated_at"))
        if gap is not None and gap > STALE_CYCLES * cycle:
            _note(row, problems, "failure", f"網關巡檢停更：{int(gap)} 秒沒有刷新狀態（以下為停更前的舊狀態）")
        row["success_meaning"] = ("網關巡檢完成；" + ("可送單" if st.get("mode") == "live" else "只算不送")
                                  + ("（總開關關）" if not st.get("send_enabled") else ""))
        if st.get("send_enabled") and st.get("gate_reasons"):
            _note(row, problems, "attention", "不送原因：" + "；".join(st["gate_reasons"][:3]))
        rk = st.get("risk") or {}
        # 合約大小核對／帳戶身份：狀態檔只留在告警裡，取最近一條定論（較新的「已通過」會蓋掉舊的「未過」）
        for al in st.get("alerts") or []:
            msg = str((al or {}).get("msg") or "")
            if msg.startswith("合約大小核對已通過"):
                break
            if msg.startswith("合約大小核對未過"):
                _note(row, problems, "attention", msg)
                break
        if st.get("halt"):
            _note(row, problems, "attention", f"人工全停新風險：{(st['halt'] or {}).get('reason')}（減倉照常；resume 解除）")
        ca = st.get("close_all") or {}
        if ca.get("in_progress"):
            _note(row, problems, "attention", "全部平倉進行中：" + "、".join(ca["in_progress"]))
        elif (ca.get("last") or {}).get("dry") and _halt_from_close_all(st.get("halt"), ca.get("last")):
            # 只在「那一次」全部平倉帶來的全停仍生效時提示；resume 之後、或之後另行手動全停，都只是歷史
            _note(row, problems, "attention", "最近一次全部平倉在總開關關閉時確認：只記下將平的票據，未送出")
        rd = st.get("ready") or {}
        if rd and rd.get("ready") is False and st.get("ea"):
            _note(row, problems, "attention", rd.get("note") or "重啟／重連後尚未就緒：只放行減倉")
        if st.get("stopless"):
            _note(row, problems, "failure", f"系統票據沒有止損 {len(st['stopless'])} 張（已補送目標止損；風控按上限計）")
        if rk.get("halted"):
            _note(row, problems, "failure", f"組合風控全停（系統單峰值回撤 {(rk['halted'] or {}).get('drawdown_pct')}%），需人工恢復")
        elif rk.get("daily_locked"):
            _note(row, problems, "attention", "系統單當日虧損達上限：今天不再新增風險")
        stat_lines = []
        for sid, s in (st.get("strategies") or {}).items():
            if s.get("frozen"):
                _note(row, problems, "failure", f"{sid} 已凍結：{s['frozen']}")
            br = s.get("breaker") or {}
            sts = s.get("stats") or {}
            if sts:
                stat_lines.append(f"{sid}：已實現 {sts.get('realized')}、浮動 {sts.get('floating')}、"
                                  f"回撤 {sts.get('drawdown_pct')}%（上限 {sts.get('max_drawdown_pct')}%）")
            if "drawdown" in br:
                _note(row, problems, "attention", f"{sid} 回撤熔斷（{br['drawdown'].get('drawdown_pct')}%），需人工恢復")
            if "consecutive" in br:
                _note(row, problems, "attention", f"{sid} 連虧熔斷（{br['consecutive'].get('losses')} 筆），需人工恢復")
            elif "daily" in br:
                _note(row, problems, "attention", f"{sid} 當日虧損熔斷，下一個 UTC 日自動解除")
        if st.get("orphans"):
            _note(row, problems, "attention", f"孤兒票據 {len(st['orphans'])} 張（只報告）")
        row["strategy_stats"] = stat_lines                    # 選單列逐條顯示每條策略的統計
        um = rk.get("unmanaged") or {}
        row["unmanaged"] = (f"人手單／孤兒單 {um['count']} 張（不計入風控額度，只供參考）" if um.get("count") else None)
        oe = order_ea_status(st)
        row["order_ea"] = oe                                  # 附屬狀態：下單 EA 在線／離線
        row["detail"] = "；".join(x for x in (row.get("detail"), oe["text"], *stat_lines, row["unmanaged"]) if x)
        if st.get("send_enabled") and not oe["online"]:
            _note(row, problems, "failure", oe["text"])
    else:
        row["last_success_utc"] = ea.get("last_book_at")
        row["success_meaning"] = "下單 EA 經 v2 回報持倉快照；會話保活 SSH 成功"
        try:
            sess = _json.loads((gateway_dir(system_settings()) / "mt4order.json").read_text(encoding="utf-8"))
        except Exception:
            sess = {}
        ok_at = sess.get("last_keepalive_ok_at")
        try:
            keep_age = (datetime.now(timezone.utc) - datetime.fromisoformat(ok_at)).total_seconds() if ok_at else None
        except ValueError:
            keep_age = None
        if keep_age is None:
            _note(row, problems, "attention", "尚無成功的保活紀錄")
        elif keep_age > 30:
            _note(row, problems, "failure", f"保活 SSH 已 {int(keep_age)} 秒未成功（{sess.get('last_error') or '原因不明'}）")
        if sess.get("state") in ("start_failed", "remote_down", "stop_failed"):
            _note(row, problems, "failure", f"會話狀態 {sess['state']}：{sess.get('last_error')}")
        age = _age_s(ea.get("last_book_at"))          # 由最後快照時刻現算；status.json 裡的 age_s 是凍結值
        if not ea:
            _note(row, problems, "attention", "下單 EA 尚未回報")
        elif age is not None and age > ORDER_EA_ONLINE_S:
            _note(row, problems, "failure", f"下單 EA 已 {int(age)} 秒沒有回報")
        elif not (ea.get("terminal") or {}).get("connected", True):
            _note(row, problems, "failure", "下單 MT4 未連上券商")
    row["error_summary"] = "；".join(problems) or None


def _service_detail(row):
    value = row.get("pending_reason") or row.get("error_summary") or row.get("detail")
    if row.get("id") == "order-gateway" and row.get("order_ea") and not row.get("error_summary") \
            and row.get("state") in {"ready", "running"}:
        extra = [*(row.get("strategy_stats") or []), row.get("unmanaged")]
        return "；".join(x for x in ["網關就緒", row["order_ea"]["text"], *extra] if x)   # 下單 EA 在線／離線＋逐條策略統計
    if row.get("state") == "ready":
        if row.get("id") == "relay-demo" and row.get("market_only"):
            return "家用回傳已連線"
        ready_text = {"console": "控制台就緒", "bridge": "接收端就緒",
                      "relay-demo": "家裡行情已連線", "relay-office": "辦公室行情已連線",
                      "edge-pull-office": "工作站行情回傳正常",
                      "cot-poll": "持倉報告已核對", "cot-sync": "家裡持倉已同步"}
        if row.get("id") in ready_text:
            return ready_text[row["id"]]
    if row.get("id") == "shadow" and not row.get("pending_reason"):
        return "影子賬本就緒" if row.get("state") in {"ready", "running"} else value
    if row.get("id") == "shadow" and row.get("pending_reason"):
        return _shadow_summary(row["pending_reason"])
    if isinstance(value, str) and "根路徑 404 合法" in value:
        return "接收端就緒"
    if isinstance(value, str) and "HTTP 404" in value:
        return "本機服務路徑未找到"
    if not value:
        return None
    value = re.sub(r"\bPID\s*[=:]?\s*\d+\b", "", str(value), flags=re.I).strip(" ;,，；")
    if value and not re.search(r"[\u4e00-\u9fff]", value):
        if row.get("state") in {"failed", "error", "halted"}:
            return "服務回報故障，請查看診斷紀錄"
        if row.get("state") in {"degraded", "stale", "offline"}:
            return "服務狀態需檢查"
        return "服務狀態已更新"
    return value[:240]


def _local_clock(value):
    if not value:
        return None
    try:
        from zoneinfo import ZoneInfo
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(ZoneInfo("Asia/Singapore")).strftime("%m/%d %H:%M")
    except (ValueError, TypeError):
        return None


def attach_pause_reasons(batch_rows, root=None):
    """舊快照從 checkpoint 補暫停原因，帶版本的快照已包含同次讀取的原因。"""
    legacy_rows = [row for row in batch_rows if "version" not in row]
    if not legacy_rows:
        return batch_rows
    try:
        project = Path(root or Path(__file__).resolve().parents[3])
        checkpoint = json.loads((project / ".cache/main-batch-coordinator/checkpoint.json").read_text(encoding="utf-8"))
        active = checkpoint.get("active_batch") or {}
        if active.get("paused_reason"):
            for batch in legacy_rows:
                reported_plan = ((batch.get("active") or {}).get("plan_id") or
                                 (batch.get("native_plan") or {}).get("id"))
                if (batch.get("id") == f"main:{int(active.get('number', 0)):03d}"
                        and (not active.get("plan_id") or reported_plan == active.get("plan_id"))):
                    batch["pause_reason"] = str(active["paused_reason"])
    except (OSError, ValueError, TypeError):
        pass
    return batch_rows


def _batch_labels(row):
    kind = row.get("kind")
    namespace = row.get("namespace")
    prefix = "主批" if namespace == "main" or kind == "main" else "COT 補批" if namespace == "cot" or kind == "cot" else "原生計劃"
    number = row.get("batch_number")
    row["short_name"] = f"{prefix} {int(number):03d}" if prefix != "原生計劃" and number is not None else prefix
    row["phase_label"] = {"queued": "排隊", "paused": "已暫停", "running": "執行中",
                          "completed": "完成", "cancelled": "已取消", "halted": "已停止",
                          "second_round_tracking": "第二輪追蹤", "cancelling": "正在取消"}.get(
                              row.get("state"), "狀態待核")


def present_snapshot(raw, batches=None, root=None):
    """Present an API/offline snapshot consistently at the manager UI boundary."""
    snapshot = copy.deepcopy(raw or {})
    if batches is not None:
        snapshot["batches"] = batches if isinstance(batches, dict) else {"batches": batches}
    return localize_snapshot(snapshot, root=root)


def localize_snapshot(snapshot, root=None):
    """Add localized status details and a compact digest without changing service behavior."""
    services = snapshot.get("services") or []
    cot, pull = snapshot.get("cot_report") or {}, snapshot.get("pull") or {}
    batches = snapshot.get("batches") or {}
    batch_rows = batches.get("batches") or []
    attach_pause_reasons(batch_rows, root)
    schedule = cot.get("schedule") or {}
    alert = schedule.get("alert") or {}
    severity = {"normal": 0, "waiting": 1, "attention": 2, "failure": 3}
    expected_sg = next_release_date = next_report_date = None
    if schedule.get("state") == "current":
        try:
            from zoneinfo import ZoneInfo
            now_utc = datetime.now(timezone.utc)
            future_events = [(datetime.fromisoformat(str(event["scheduled_instant_utc"]).replace("Z", "+00:00")), event)
                             for event in (schedule.get("events") or []) if event.get("scheduled_instant_utc")]
            future_events = [(stamp, event) for stamp, event in future_events if stamp > now_utc]
            if future_events:
                instant, next_event = min(future_events, key=lambda item: item[0])
                next_release_date = next_event.get("scheduled_release_date")
                from .cot_schedule import _report_date_for_release
                next_report_date = _report_date_for_release(next_release_date)
                expected_sg = instant.astimezone(ZoneInfo("Asia/Singapore")).strftime("%Y-%m-%d %H:%M")
        except (ValueError, KeyError, TypeError, IndexError):
            pass
    cot_parent_rows = [row for row in services if row.get("id") in {"cot-poll", "cot-sync"}]
    problems = []
    sources = []   # 與 problems 一一對應：sync＝家裡同步（cot-sync 一行），其餘＝官方來源與排期（cot-poll 一行）
    def add_cot_problem(level, detail, source="poll"):
        if level != "normal":
            problems.append((level, detail))
            sources.append(source)
    poll = cot.get("poll") or {}
    sync = cot.get("sync") or {}
    poll_state, sync_state = poll.get("state", "unknown"), sync.get("state", "unknown")
    add_cot_problem(_level(poll_state), _operator_error(poll.get("error_summary"), poll_state, "COT 官方來源核對") or
                    ("COT 官方來源核對未完成" if poll_state in {"partial", "error"} else "持倉報告狀態尚未確認"))
    add_cot_problem(_level(sync_state), _operator_error(sync.get("error_summary"), sync_state, "家裡持倉同步") or
                    ("家裡持倉同步未完成" if sync_state in {"partial", "error"} else "家裡持倉同步狀態尚未確認"),
                    source="sync")
    if alert.get("state") == "overdue":
        add_cot_problem("attention", f"COT 週報逾期：{alert.get('expected_report_date', '期別未明')} 尚未完整")
    elif alert.get("state") == "unknown" or schedule.get("state") in {None, "unknown", "stale"}:
        add_cot_problem("attention", alert.get("action") or "COT 官方排期尚無可核驗資料")
    if not (cot.get("latest_verified_release") or {}).get("report_date"):
        add_cot_problem("attention", "尚無已核驗的最新 COT 持倉日期")
    if schedule.get("state") == "current" and expected_sg is None:
        add_cot_problem("attention", "COT 下一發布時刻尚無可核驗排期")
    for parent_row in cot_parent_rows:
        parent_level = _level(parent_row.get("state", "unknown"))
        if parent_level != "normal":
            add_cot_problem(parent_level, _service_detail(parent_row) or "COT 子流程狀態需檢查",
                            source="sync" if parent_row.get("id") == "cot-sync" else "poll")
    cot_level = max((level for level, _ in problems), key=lambda item: severity[item], default="normal")
    cot_problem = next((detail for level, detail in problems if level == cot_level), None)
    # cot-poll 這一行只反映官方來源核對與排期，不吃家裡同步的錯（同步另有 cot-sync 一行）
    poll_problems = [item for item, src in zip(problems, sources) if src == "poll"]
    poll_level = max((level for level, _ in poll_problems), key=lambda item: severity[item], default="normal")
    poll_problem = next((detail for level, detail in poll_problems if level == poll_level), None)
    levels = []
    for row in services:
        state = row.get("state", "unknown")
        pending = bool(row.get("pending_reason")) or state in {"queued", "waiting"}
        detail = _service_detail(row)
        view = _localized(_level(state, pending=pending), detail)
        status_level = view["level"]
        if row.get("id") == "shadow" and row.get("pending_reason"):
            detail = _shadow_summary(row.get("pending_reason"))
        # A child COT poll/sync failure or overdue alert wins over the launchd parent state.
        if row.get("id") == "cot-poll":
            status_level = max((status_level, poll_level), key=lambda item: severity[item])
            detail = poll_problem or detail
        elif row.get("id") == "cot-sync":
            sync_level = _level(sync_state)
            status_level = max((status_level, sync_level), key=lambda item: severity[item])
            if sync_level != "normal":
                detail = (sync.get("error_summary") if sync_state == "partial" and sync.get("secondary") else None) or \
                    _operator_error(sync.get("error_summary"), sync_state, "家裡持倉同步") or (
                    "家裡持倉同步失敗" if sync_level == "failure" else
                    "家裡持倉同步部分完成" if sync_level == "attention" else
                    "家裡持倉同步狀態尚未確認")
        if row.get("problem_level") in _SEVERITY and state != "stopped":
            # 網關／EA／lane 自報的問題（全停、熔斷、凍結、無止損票、停更…）也要抬高這一行與整體
            status_level = max((status_level, row["problem_level"]), key=lambda item: severity[item])
        row.update(status_label=_PRESENTATION[status_level][0], status_color=_PRESENTATION[status_level][1],
                   status_detail=detail, status_level=status_level)
        row["recent_at_local"] = _local_clock(row.get("last_success_utc"))
        if state == "stopped" and row.get("standby_for"):
            row["status_label"] = "備用"
        else:
            levels.append(status_level)

    if cot_problem:
        levels.append(cot_level)

    pull_steps = _pull_steps(pull)
    pull_detail = _pull_summary(pull_steps)
    pull_state = pull.get("state", "idle")
    if pull_state in {"failed", "error", "interrupted", "blocked"}:
        pull_detail = _operator_error(pull.get("error_summary"), pull_state, "行情補數") or pull_detail or "行情補數未完成"
    pull_pending = pull_state in {"running", "already_running"}
    required_pull_steps = {"fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync"}
    step_ids = [step.get("id") for step in pull_steps]
    # OANDA 歷史庫步驟（P0-3）新增於 2026-11-22：之前記錄的四步週期仍算完整；有這一步就必須也完成。
    if "oanda_history" in step_ids:
        required_pull_steps = required_pull_steps | {"oanda_history"}
    complete_cycle = (len(step_ids) == len(required_pull_steps) and set(step_ids) == required_pull_steps
                      and all(step.get("outcome") == "completed" for step in pull_steps)
                      and pull_state in {"success", "completed", "completed_with_errors"})
    if complete_cycle:
        pull_level = "normal"
    elif pull_state in {"failed", "error", "interrupted", "blocked"} or any(step.get("outcome") == "failed" for step in pull_steps):
        pull_level = "failure"
    elif any(step.get("outcome") == "partial" for step in pull_steps) or pull_state in {"partial", "completed_with_errors"}:
        pull_level = "attention"
    elif pull_state in {"success", "completed"}:
        pull_level = "attention"
    else:
        pull_level = _level(pull_state, pending=pull_pending)
    pull_finished_at = pull.get("finished_at_utc") or max(
        (step.get("finished_at_utc") for step in pull.get("steps") or [] if step.get("finished_at_utc")),
        default=None)
    pull_age = _age_s(pull_finished_at)
    pull_stale = False
    if pull_level == "failure" and pull_age is not None and pull_age > 24 * 3600:
        # 一次舊的失敗不該一直亮紅到下次拉取：超過 24 小時只提示「已過時」，下次拉取再重新判定
        pull_level, pull_stale = "attention", True
        pull_detail = f"上次拉取已過時（{int(pull_age // 3600)} 小時前）：{pull_detail}" if pull_detail else "上次拉取已過時"
    elif pull_level == "attention" and pull_age is not None and pull_age > 24 * 3600:
        # 舊的「部分完成」也要標明是幾小時前的結果，免得「無報價 N 分鐘」被讀成現況
        pull_stale = True
        pull_detail = f"上次拉取已過時（{int(pull_age // 3600)} 小時前）：{pull_detail}" if pull_detail else "上次拉取已過時"
    if pull_state not in {None, "idle"}:
        levels.append(pull_level)
    normalized_pull_state = ("completed" if complete_cycle else "failed" if pull_level == "failure" else
                             "partial" if pull_level == "attention" else "waiting" if pull_level == "waiting" else "idle")

    for row in batch_rows:
        _batch_labels(row)
        detail = _batch_detail(row)
        level = _level(row.get("state", "unknown"), pending=row.get("state") in {"paused", "queued", "second_round_tracking"})
        if row.get("state") == "halted" and row.get("error_summary") == FIRST_ROUND_HOLD:
            # 第一輪停在人工核對點是刻意的停等，不是故障：等用戶裁定放行或取消
            level = "attention"
            detail = f"{row.get('short_name') or row.get('id')}: 第一輪停在人工核對點，等你核對派工／來源後放行"
        row.update(status_level=level, status_label=_PRESENTATION[level][0],
                   status_color=_PRESENTATION[level][1], status_detail=detail)
        if detail:
            levels.append(level)

    dependency_details = []
    deps = list(snapshot.get("dependencies") or [])
    # 本機 Tailscale 停了是家裡、辦公室都連不上的總根因：排第一，且不再另列各條 SSH 連不上
    tailscale_down = any(d.get("id") == "tailscale" and d.get("state") == "unavailable" for d in deps)
    deps.sort(key=lambda d: 0 if d.get("id") == "tailscale" else 1)
    for dependency in deps:
        if tailscale_down and dependency.get("id") != "tailscale":
            levels.append(_level(dependency.get("state", "unknown")))
            continue
        dep_state = dependency.get("state", "unknown")
        dep_level = _level(dep_state)
        levels.append(dep_level)
        if dep_level in {"attention", "failure"}:
            dependency_details.append(dependency.get("summary") or
                                      ("外部連線依賴暫時不可用" if dep_state == "unavailable" else "外部依賴狀態尚未確認"))

    priority = severity
    overall = max(levels, key=lambda item: priority[item]) if levels else "normal"
    details = []
    if overall in {"attention", "failure"}:
        details.extend(dependency_details)
        details.extend(row.get("status_detail") for row in services
                       if row.get("status_detail") and row.get("status_level") == overall)
        if cot_problem and cot_level == overall:
            details.append(cot_problem)
        if pull_detail and pull_level == overall:
            details.append(pull_detail)
        affected_batches = [row for row in batch_rows
                            if row.get("status_detail") and row.get("status_level") == overall]
        if len(affected_batches) == 1:
            details.append(affected_batches[0]["status_detail"])
        elif affected_batches:
            details.append(f"另有 {len(affected_batches)} 個批次{_PRESENTATION[overall][0]}")
    elif overall == "waiting":
        details.extend(dependency_details)
        details.extend(row.get("status_detail") for row in services
                       if row.get("status_detail") and row.get("status_level") == "waiting" and not row.get("standby_for"))
        waiting_batches = [row for row in batch_rows
                          if row.get("status_detail") and row.get("status_level") == "waiting"]
        if len(waiting_batches) == 1:
            details.append(waiting_batches[0]["status_detail"])
        elif waiting_batches:
            details.append(f"另有 {len(waiting_batches)} 個批次等待處理")
    digest = _localized(overall, "；".join(dict.fromkeys(details)) or None)
    latest_release = cot.get("latest_verified_release") or {}
    pull_finished = pull.get("finished_at_utc") or max(
        (step.get("finished_at_utc") for step in pull.get("steps") or [] if step.get("finished_at_utc")),
        default=None)
    completion_label = None
    if pull_finished:
        try:
            from zoneinfo import ZoneInfo
            stamp = datetime.fromisoformat(str(pull_finished).replace("Z", "+00:00"))
            outcome = ("完成" if complete_cycle else
                       "失敗" if pull_level == "failure" else
                       "失敗（已過時）" if pull_stale else
                       "部分完成" if pull_level == "attention" else
                       "等待中" if pull_level == "waiting" else "完成")
            completion_label = f"上次拉取：{stamp.astimezone(ZoneInfo('Asia/Singapore')).strftime('%m/%d %H:%M')} {outcome}"
        except (ValueError, TypeError):
            pass
    digest.update({"services": [{"id": row.get("id"), "name": row.get("name"),
                                 "state": row.get("state"), "status_level": row.get("status_level"),
                                 "status_label": row.get("status_label"), "status_color": row.get("status_color"),
                                 "status_detail": row.get("status_detail"),
                                 "recent_at_local": row.get("recent_at_local")}
                                for row in services],
                   "pull": {**_localized(pull_level, pull_detail), "state": normalized_pull_state,
                            "steps": pull_steps,
                            "finished_at_utc": pull.get("finished_at_utc"),
                            "completion_label": completion_label,
                            "last_success_utc": pull.get("last_success_utc")},
                   "cot": {**_localized(cot_level, cot_problem),
                           "latest_report_date": latest_release.get("report_date"),
                           "expected_report_date": next_report_date or alert.get("expected_report_date"),
                           "alert_expected_report_date": alert.get("expected_report_date"),
                           "next_report_date": next_report_date,
                           "next_release_date": next_release_date,
                           "expected_release_at_sg": expected_sg,
                           "schedule_state": schedule.get("state", "missing"),
                           "schedule_time_state": "available" if expected_sg else "missing",
                           "alert_state": alert.get("state")},
                   "batches": [{key: row.get(key) for key in
                       ("id", "kind", "state", "status_level", "status_label", "status_color",
                        "status_detail", "short_name", "phase_label", "pause_reason_label",
                        "batch_number", "batch_count", "completed", "total", "phase", "round",
                        "error_summary")} for row in batch_rows]})
    snapshot["manager_digest"] = digest
    # Keep the legacy overall status semantics while exposing canonical UI severity.
    snapshot["overall_level"] = overall
    snapshot["overall_label"] = _PRESENTATION[overall][0]
    snapshot["overall_color"] = _PRESENTATION[overall][1]
    return snapshot
