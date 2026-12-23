"""Independent, read-only page projections for the console."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .projection_status import panel, status_card, timestamp
from ..genflow.state import STATE_LABEL, label as generation_label

GEN_STALE_SECONDS = 24 * 60 * 60
SCREEN_STALE_SECONDS = 7 * 24 * 60 * 60
SCHEDULER_STALE_SECONDS = 3 * 60


def _read_json(path: Path):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def _iso(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OSError, OverflowError):
            return None
    return None


def generation_task_rows(root, gen=None):
    """Read the workflow rows with the owning Flow's derived states and live step times."""
    from ..genflow.state import list_dirs, read
    from ..genflow.questions import open_questions
    from ..genflow.flow import Flow, superseded
    superseded_map = superseded()
    live = {}
    lock = getattr(gen, "_lock", None)
    if gen is not None and lock is not None:
        with lock:
            live = {code: dict(info) for code, info in getattr(gen, "_running", {}).items()}
    rows = []
    for directory in list_dirs(Path(root)):
        state = read(directory) or {}
        if not state:
            rows.append({"code": directory.name, "title": directory.name, "state": "state_corrupt",
                         "state_label": "流程狀態無法讀取", "updated": None, "started_at": None,
                         "finished_at": None, "current_phase": None, "running_step": None,
                         "queued_step": None, "awaiting_human": False, "questions": 0, "required": 0})
            continue
        eff_state, review_invalid, replaced = (gen.display_state(state, directory, superseded_map) if gen is not None
                                               and hasattr(gen, "display_state")
                                               else Flow.effective_state(state, directory.name, superseded_map))
        stored_state = state.get("state")
        state_label = generation_label(state) if stored_state in STATE_LABEL else "未知"
        if eff_state == "ai_pending":
            state_label = f"AI 自動處理中（{state_label}）"
        qs = open_questions(directory) if state.get("state") in {"awaiting_ruling", "engine_gap"} else []
        steps = state.get("steps") if isinstance(state.get("steps"), list) else []
        active_step = next((step for step in reversed(steps) if isinstance(step, dict) and not step.get("finished")), None)
        runtime = live.get(directory.name) or {}
        finished_steps = [step for step in steps if isinstance(step, dict) and step.get("finished")]
        finished_at = max((_iso(step.get("finished")) or "" for step in finished_steps), default="") or None
        rows.append({"code": directory.name, "title": state.get("title") or directory.name,
                     "state": eff_state or "unknown",
                     "state_label": "已被取代" if replaced else "抽查待核實" if review_invalid else state_label,
                     "state_note": state.get("state_note") if eff_state == stored_state else None,
                     "updated": _iso(state.get("updated")),
                     "started_at": _iso(runtime.get("since")) or (_iso(active_step.get("started")) if active_step else None),
                     "finished_at": finished_at,
                     "current_phase": runtime.get("phase"),
                     "running_step": runtime.get("step") or state.get("running_step"), "queued_step": state.get("queued_step"),
                     "awaiting_human": eff_state == "awaiting_ruling",
                     "recovery_hold": eff_state == "interrupted" and bool(state.get("recovery_hold")),
                     "questions": len(qs), "required": sum(bool(q.get("required")) for q in qs)})
    rows.sort(key=lambda row: row.get("updated") or "", reverse=True)
    return rows


def _generation_snapshot(app, server, now):
    gen = getattr(server, "gen", None)
    projection = getattr(gen, "projection", None)
    if projection is None:
        return {"tasks": generation_task_rows(app.strategies_dir, gen)}
    view = projection()
    health = view["generation_service"]
    if health["available"]:
        return {"tasks": view["tasks"], "generation_service": health}
    card = status_card("gen", title="策略生成與收件", state="stale" if health["state"] == "stale" else "unknown",
                       reason_code="PROJECTION_SOURCE_ERROR", message=health["detail"], next_action=health["detail"],
                       at=health.get("updated_at"), now=now)
    return {"tasks": [], "cards": [card], "generation_service": health}


def _task_rows(app, server=None):
    return _generation_snapshot(app, server, None)["tasks"]


def _gen_state(row, now):
    s = row["state"]
    if row.get("recovery_hold"):
        state, reason, action = "action_required", "GEN_INTERRUPTED", "核對步驟日誌與已有產物，再決定是否重跑。"
    elif s == "awaiting_ruling":
        state, reason, action = "action_required", "GEN_AWAITING_HUMAN", "提交規則單裁定"
    elif s in {"impl_blocked", "review_mismatch", "review_unclear", "engine_gap", "freezable"}:
        state, reason, action = "action_required", f"GEN_{s.upper()}", "檢視此生成工作並決定下一步"
    elif s in {"sheet_failed", "impl_failed", "review_failed", "error", "interrupted", "quota"}:
        state, reason, action = "fault", f"GEN_{s.upper()}", "檢視生成工作狀態與錯誤"
    elif s == "queued":
        state, reason, action = "waiting", "GEN_QUEUED", "等待生成隊列處理"
    elif s == "running":
        state, reason, action = "normal", "GEN_RUNNING", "生成工作正在執行"
    elif s == "ai_pending":
        state, reason, action = "normal", "GEN_AI_PENDING", "AI 補完模式自動處理中，不需要你處理"
    elif s in {"frozen", "cancelled", "skipped", "eliminated"}:
        state, reason, action = "normal", f"GEN_{s.upper()}", "檢視生成工作"
    else:
        state, reason, action = ("fault", "GEN_STATE_MISSING", "檢查生成工作流程狀態檔") if s == "state_corrupt" else ("unknown", "GEN_STATE_UNKNOWN", "確認生成工作狀態")
    detail = row.get("state_note") if state == "fault" else None
    if isinstance(detail, str) and len(detail) > 160:
        detail = detail[:159] + "…"
    return status_card(f"gen:{row['code']}", state=state, reason_code=reason, next_action=action,
                       at=row.get("updated"), now=now,
                       display_message=detail,
                       stale_after=GEN_STALE_SECONDS if s in {"running", "queued"} else None,
                       **{k: row.get(k) for k in ("code", "title", "state_label", "running_step", "queued_step",
                                                   "started_at", "questions", "required")})


def generation_list_rows(tasks, now):
    """Keep the list's attention flags on the same snapshot as its action tokens."""
    rows = []
    for task in tasks:
        state = task.get("state")
        # Only active jobs need fresh progress. Reuse the overview's time rules.
        if state in {"running", "queued", "ai_pending"}:
            card = _gen_state(task, now)
            if not card["as_of"]:
                task = {**task, "report_issue": "缺少進度時間，請確認作業狀態"}
            elif card["state"] == "stale":
                task = {**task, "report_issue": "進度已過期，請核對作業"}
            elif card["reason_code"] == "TIMESTAMP_IN_FUTURE":
                task = {**task, "report_issue": "回報時間異常，請核對系統時鐘"}
        elif state not in STATE_LABEL and state not in {"state_corrupt", "superseded"}:
            task = {**task, "report_issue": "作業狀態待確認"}
        rows.append(task)
    return rows


def _gen(app, now, server=None):
    snapshot = _generation_snapshot(app, server, now)
    if "cards" in snapshot:
        return snapshot
    rows = [row for row in snapshot["tasks"] if row["state"] != "superseded"]
    cards = [_gen_state(row, now) for row in rows]
    card_by_code = {card.get("code"): card for card in cards}
    def is_current(row):
        card = card_by_code.get(row["code"], {})
        return card.get("state") not in {"stale", "unknown"}

    current_rows = [row for row in rows if is_current(row)]
    states = [row["state"] for row in current_rows]
    return {**snapshot, "cards": cards, "summary": {"total": len(rows), "running": states.count("running"),
            "queued": states.count("queued"), "awaiting_human": sum(row["awaiting_human"] for row in current_rows),
            "needs_you": sum(card_by_code[r["code"]]["state"] == "action_required" for r in current_rows),
            "freezable": states.count("freezable"), "failed": sum(s in {"sheet_failed", "impl_failed", "review_failed", "error", "interrupted", "quota"} for s in states),
            "frozen": states.count("frozen"), "historical": sum(card.get("state") == "stale" for card in cards)}, "tasks": rows}


def _screen_rows(app):
    from .api import screen_list
    _, payload = screen_list(app)
    return payload.get("strategies") or []


def _screen(app, now):
    rows = _screen_rows(app)
    current, outdated, archived = [], [], []
    for row in rows:
        if row.get("record_state") != "current" or not row.get("screened_at"):
            if row.get("archived"):
                archived.append(row["archived"])
            elif row.get("record_state") == "stale":
                outdated.append(row)
            continue
        # 當前版本的篩選結果不因時間而失效；版本變動已由 record_state 處理。
        current.append(row)
    passed = [r for r in current if r.get("passed") is True]
    failed = [r for r in current if r.get("passed") is False and any(
        (gate or {}).get("status") == "fail" for gate in (r.get("gate_results") or {}).values())]
    recent = sorted(current, key=lambda row: row.get("screened_at") or "", reverse=True)
    stamp = recent[0].get("screened_at") if recent else None
    summary = {"current": len(current), "passed": len(passed), "failed": len(failed),
               "historical": len(outdated) + len(archived),
               "not_screened": sum(r.get("record_state") == "none" and not r.get("archived") for r in rows)}
    stale_stamp = max((r.get("screened_at") or "" for r in outdated), default=None) or None
    archived_stamp = max((r.get("screened_at") or "" for r in archived), default=None) or None
    if stamp:
        state, reason, action = "normal", "SCREEN_CURRENT_RESULTS", "檢視當前凍結版本的篩選結果"
    elif stale_stamp:
        state, reason, action = "stale", "SCREEN_RESULTS_STALE", "核對結果所屬的策略版本"
    elif archived:
        state, reason, action = "normal", "SCREEN_ARCHIVED_RESULTS", "檢視已封存的舊制判定"
    else:
        state, reason, action = "unknown", "SCREEN_NO_CURRENT_RESULTS", "選擇凍結策略並執行篩選"
    card = status_card("screen", state=state, reason_code=reason, next_action=action,
                       at=stamp or stale_stamp or archived_stamp, now=now, **summary)
    return {"cards": [card], "summary": summary,
            "recent": [{"code": r.get("code"), "title": r.get("name"), "screened_at": r.get("screened_at"),
                        "passed": r.get("passed"), "stopped_at": r.get("stopped_at"), "record_state": r.get("record_state"),
                        "ruleset_id": r.get("ruleset_id"), "first_round_passed": r.get("first_round_passed")}
                       for r in recent[:10]]}


def _pregate(app, now):
    from .api import CODE_RE
    root = Path(app.data_dir) / "screen_pregate"
    reports = []
    if root.is_dir() and not root.is_symlink():
        for path in root.glob("*.json"):
            if path.is_symlink() or not path.is_file():
                continue
            data = _read_json(path)
            if data is None:
                continue
            code = path.stem
            strategy_dir = Path(app.strategies_dir) / code
            freeze_path = strategy_dir / "凍結.json"
            safe_strategy = CODE_RE.fullmatch(code) and not strategy_dir.is_symlink()
            freeze_doc = _read_json(freeze_path) if safe_strategy and not freeze_path.is_symlink() else None
            frozen = (freeze_doc or {}).get("current") if isinstance(freeze_doc, dict) else None
            identity_fields = ("version", "code_sha256", "sheet_sha256")
            report_identity = {key: data.get(key) for key in identity_fields}
            identity_present = (data.get("code") == code and type(report_identity["version"]) is int
                                and report_identity["version"] > 0 and all(isinstance(report_identity[key], str)
                                and bool(report_identity[key].strip()) for key in ("code_sha256", "sheet_sha256")))
            frozen_present = (isinstance(frozen, dict) and type(frozen.get("version")) is int
                              and frozen["version"] > 0 and all(isinstance(frozen.get(key), str)
                              and bool(frozen[key].strip()) for key in ("code_sha256", "sheet_sha256")))
            identity_current = (frozen_present and all(report_identity[key] is not None and
                report_identity[key] == frozen.get(key) for key in identity_fields))
            projected = data.get("projected_tune_trades")
            threshold = data.get("threshold")
            complete = (identity_present and frozen_present and identity_current and data.get("status") in {"pass", "low"} and timestamp(data.get("time")) is not None
                        and isinstance(projected, (int, float))
                        and not isinstance(projected, bool) and math.isfinite(projected)
                        and isinstance(threshold, (int, float)) and not isinstance(threshold, bool)
                        and math.isfinite(threshold))
            if identity_present and frozen_present and not identity_current:
                state, reason, action, display = "stale", "PREGATE_HISTORICAL_IDENTITY", "重新執行預檢以對應目前凍結版本。", "歷史估算"
            elif not complete:
                state, reason, action, display = "unknown", "PREGATE_INSUFFICIENT_DATA", "等待完整的凍結驗證資料後重新估算。", "無法估算"
            elif data["status"] == "low":
                state, reason, action, display = "action_required", "PREGATE_FREQUENCY_BELOW_THRESHOLD", "檢視觸發頻率是否符合篩選門檻。", "低於門檻"
            else:
                state, reason, action, display = "normal", "PREGATE_FREQUENCY_ESTIMATED", "觸發頻率預估已完成。", "已估算"
            at = _iso(data.get("time"))
            card = status_card(f"pregate:{path.stem}", state=state, reason_code=reason,
                                next_action=action, at=at, now=now, stale_after=SCREEN_STALE_SECONDS,
                                code=data.get("code") or path.stem, mode=data.get("mode"),
                                projected_tune_trades=projected if complete else None,
                                threshold=threshold if complete else None, display_message=display)
            current = complete and identity_current and card["state"] not in {"stale", "unknown"}
            if complete and not current:
                display = "歷史估算"
                card["display_message"] = display
            reports.append({"code": code, "mode": data.get("mode"),
                            "status": data.get("status"), "projected_tune_trades": projected if complete else None,
                            "threshold": threshold if complete else None, "display_message": display,
                            "identity_current": identity_current, "current": current,
                            "reason": data.get("reason"), "at": at, "card": card})
    reports.sort(key=lambda row: row.get("at") or "", reverse=True)
    if not reports:
        reports = [{"code": None, "mode": None, "status": "unknown", "projected_tune_trades": None,
                    "threshold": None, "display_message": "無法估算", "at": None,
                    "card": status_card("pregate", state="unknown", reason_code="PREGATE_INSUFFICIENT_DATA",
                        next_action="執行凍結版本篩選以取得觸發頻率預估。", now=now,
                        display_message="無法估算")}]
    return {"cards": [item["card"] for item in reports], "reports": [{k: v for k, v in item.items() if k != "card"} for item in reports]}


def _screen_jobs(server, now):
    manager = getattr(server, "screen_jobs", None) if server is not None else None
    if manager is None:
        return {"cards": [status_card("screen_jobs", state="unknown", reason_code="SCREEN_JOBS_UNAVAILABLE",
                    next_action="確認篩選工作佇列是否已啟用。", now=now)], "current": [], "recent": []}
    jobs = manager.listing().get("jobs") or []
    active = [job for job in jobs if job.get("state") in {"queued", "running"}]
    recent = [job for job in jobs if job.get("state") not in {"queued", "running"}]
    cards = []
    for job in active:
        at = job.get("started") or job.get("created")
        observed = timestamp(at)
        cards.append(status_card(f"screen_job:{job.get('id')}",
                         state=("unknown" if observed is None else "normal" if job.get("state") == "running" else "waiting"),
                         reason_code="SCREEN_JOB_TIMESTAMP_UNKNOWN" if observed is None else f"SCREEN_JOB_{str(job.get('state')).upper()}",
                         next_action="篩選工作正在執行" if job.get("state") == "running" else "等待篩選工作開始",
                         at=at, now=now, stale_after=SCREEN_STALE_SECONDS,
                         **{k: job.get(k) for k in ("id", "code", "created", "started", "updated")}))
    fields = ("id", "code", "state", "created", "started", "finished", "updated", "message", "pregate_skipped")
    by_id = {card.get("id"): card for card in cards}
    current, stale_work = [], []
    for job in active:
        item = {k: job.get(k) for k in fields if k in job}
        card = by_id.get(job.get("id"), {})
        if card.get("state") in {"normal", "waiting"}:
            current.append(item)
        else:
            stale_work.append({**item, "status": card.get("state", "unknown"),
                               "reason_code": card.get("reason_code", "SCREEN_JOB_TIMESTAMP_UNKNOWN")})
    return {"cards": cards, "current": current, "stale_work": stale_work,
            "recent": [{k: job.get(k) for k in fields if k in job} for job in recent[:10]]}


def _scheduler(server, now):
    research = getattr(server, "research", None)
    if research is not None:
        snapshot = research.snapshot()
        raw = snapshot.get("batches") if snapshot["available"] else None
    else:
        scheduler = getattr(server, "batch_scheduler", None)
        raw = scheduler.status() if scheduler is not None else None
    if not isinstance(raw, dict) or type(raw.get("running")) is not bool:
        return {"cards": [status_card("scheduler", state="unknown", reason_code="SCHEDULER_UNAVAILABLE",
                    next_action="請確認研究派工是否已啟動。", now=now)], "running": False,
                "heartbeat_alive": False, "last_tick": None, "last_error": None}
    tick = _iso(raw.get("last_tick"))
    thread_alive = bool(raw.get("running"))
    tick_valid = timestamp(tick) is not None
    initial_state = "normal" if thread_alive and tick_valid else "waiting" if not thread_alive else "unknown"
    initial_reason = "SCHEDULER_HEARTBEAT_ALIVE" if initial_state == "normal" else "SCHEDULER_STOPPED" if not thread_alive else "SCHEDULER_HEARTBEAT_MISSING"
    initial_action = "排程器心跳正常。" if initial_state == "normal" else "排程器未運行。" if not thread_alive else "等待排程器回報心跳。"
    card = status_card("scheduler", state=initial_state, reason_code=initial_reason,
                       next_action=initial_action, at=tick, now=now,
                       stale_after=SCHEDULER_STALE_SECONDS, stale_reason="SCHEDULER_HEARTBEAT_STALE")
    heartbeat_alive = bool(thread_alive and tick and card["state"] == "normal")
    if raw.get("last_error"):
        card = status_card("scheduler", state="fault", reason_code="SCHEDULER_TICK_FAILED",
                           next_action="檢視排程錯誤並處理。", at=tick, now=now,
                           stale_after=SCHEDULER_STALE_SECONDS, stale_reason="SCHEDULER_HEARTBEAT_STALE",
                           last_error=raw.get("last_error"))
        heartbeat_alive = False
    elif heartbeat_alive:
        card = status_card("scheduler", state="normal", reason_code="SCHEDULER_HEARTBEAT_ALIVE",
                           next_action="排程器心跳正常。", at=tick, now=now,
                           stale_after=SCHEDULER_STALE_SECONDS, stale_reason="SCHEDULER_HEARTBEAT_STALE",
                           heartbeat_alive=True)
    return {"cards": [card], "running": heartbeat_alive, "heartbeat_alive": heartbeat_alive,
            "thread_alive": thread_alive, "last_tick": tick,
            "last_error": raw.get("last_error")}


def _work_generation(app, server, now):
    snapshot = _generation_snapshot(app, server, now)
    if "cards" in snapshot:
        return {"error": snapshot["cards"][0]}
    gen_rows = snapshot["tasks"]
    current = [{"kind": "generation", "code": r["code"], "title": r["title"], "state": r["state"],
                "running_step": r["running_step"], "current_phase": r["current_phase"],
                "started_at": r["started_at"], "updated_at": r["updated"]}
               for r in gen_rows if r["state"] == "running"]
    pending = [{"kind": "generation", "code": r["code"], "title": r["title"], "state": r["state"],
                "queued_step": r["queued_step"], "updated_at": r["updated"]}
               for r in gen_rows if r["state"] == "queued"]
    awaiting = [{"kind": "generation", "code": r["code"], "title": r["title"], "questions": r["questions"],
                 "required": r["required"], "updated_at": r["updated"]} for r in gen_rows if r["awaiting_human"]]
    completed = [{"kind": "generation", "code": r["code"], "title": r["title"], "state": r["state"],
                  "finished_at": r.get("finished_at"), "updated_at": r.get("updated")}
                 for r in gen_rows if r["state"] not in {"running", "queued", "awaiting_ruling"}
                 and r.get("finished_at")]
    return {"current": current, "pending": pending, "awaiting_human": awaiting, "last_completed": completed}


def _work_screen(server):
    manager = getattr(server, "screen_jobs", None) if server is not None else None
    jobs = manager.listing().get("jobs") if manager is not None else []
    jobs = jobs or []
    current, pending = [], []
    current.extend({"kind": "screen", "id": j.get("id"), "code": j.get("code"), "state": j.get("state"),
                    "started_at": j.get("started"), "updated_at": j.get("updated")}
                   for j in jobs if j.get("state") == "running")
    pending.extend({"kind": "screen", "id": j.get("id"), "code": j.get("code"), "state": j.get("state"),
                    "updated_at": j.get("updated") or j.get("created")}
                   for j in jobs if j.get("state") == "queued")
    completed = [{"kind": "screen", "id": j.get("id"), "code": j.get("code"), "state": j.get("state"),
                  "started_at": j.get("started"), "finished_at": j.get("finished"), "updated_at": j.get("updated")}
                 for j in jobs if j.get("finished")]
    return {"current": current, "pending": pending, "last_completed": completed}


def _work(app, server, now):
    gen = panel("work_generation", lambda: _work_generation(app, server, now), now=now)
    screen = panel("work_screen", lambda: _work_screen(server), now=now)
    current_all = gen.get("current", []) + screen.get("current", [])
    pending_all = gen.get("pending", []) + screen.get("pending", [])
    current, stale_current = [], []
    for row in current_all:
        target = row.get("updated_at") or row.get("started_at")
        observed = timestamp(target)
        age = (timestamp(now) - observed).total_seconds() if observed is not None else None
        if age is not None and 0 <= age <= GEN_STALE_SECONDS:
            current.append(row)
        else:
            stale_current.append({**row, "status": "stale", "reason_code": "WORK_HEARTBEAT_STALE"})
    pending, stale_pending = [], []
    for row in pending_all:
        observed = timestamp(row.get("updated_at"))
        age = (timestamp(now) - observed).total_seconds() if observed is not None else None
        if age is not None and 0 <= age <= GEN_STALE_SECONDS:
            pending.append(row)
        else:
            stale_pending.append({**row, "status": "stale", "reason_code": "WORK_QUEUE_STALE"})
    completed = gen.get("last_completed", []) + screen.get("last_completed", [])
    completed.sort(key=lambda r: r.get("finished_at") or "", reverse=True)
    awaiting = gen.get("awaiting_human", [])
    work_card = status_card(
        "work", state="normal" if current else "waiting" if pending else "unknown",
        reason_code="WORK_ACTIVE" if current else "WORK_QUEUED" if pending else "WORK_IDLE",
        next_action="檢視目前執行與排隊工作。" if current or pending else "目前沒有執行中工作。",
        at=max((r.get("updated_at") or r.get("started_at") or "" for r in current + pending), default=None) or None,
        now=now)
    if not current and not pending and "error" in gen:
        work_card = gen["error"]
    return {"cards": [work_card], "current": current, "pending": pending,
            "last_completed": completed[:10], "awaiting_human": awaiting,
            "stale_work": stale_current + stale_pending,
            "source_errors": {key: value["error"] for key, value in (("generation", gen), ("screen", screen)) if "error" in value}}


def _batches(server, now):
    manager = getattr(server, "batch_manager", None) if server is not None else None
    if manager is None:
        return {"cards": [status_card("batches", state="unknown", reason_code="BATCH_MANAGER_UNAVAILABLE",
                    next_action="確認批次管理是否已啟用。", now=now)], "current": [], "recent": []}
    rows = manager.listing().get("batches") or []
    pending = [row for row in rows if row.get("state") in {"queued", "paused", "cancelling", "second_round_tracking"}]
    recent = sorted(rows, key=lambda row: row.get("updated_at") or "", reverse=True)[:20]
    def project(row):
        batch_state = row.get("state")
        active = batch_state in {"running", "active"}
        pending_state = row.get("state") in {"queued", "paused", "cancelling", "second_round_tracking"}
        r2 = row.get("second_round") if isinstance(row.get("second_round"), dict) else {}
        batch_projection_state = ("fault" if batch_state == "halted" else "waiting" if pending_state
                                  else "normal" if active or batch_state in {"completed", "cancelled"}
                                  else "unknown")
        updated = row.get("updated_at")
        freshness = row.get("freshness")
        reason = "BATCH_ACTIVE" if active else f"BATCH_{str(batch_state).upper()}"
        next_action = "檢視批次進度" if active else "檢視批次結果"
        if freshness == "fault":
            batch_projection_state, reason = "fault", "BATCH_SOURCE_ERROR"
        elif batch_projection_state != "fault" and freshness == "stale":
            batch_projection_state, reason = "stale", f"{reason}_STALE"
        elif batch_projection_state != "fault" and freshness == "unknown":
            batch_projection_state, reason = "unknown", f"{reason}_MISSING"
        if freshness and batch_projection_state in {"fault", "stale", "unknown"}:
            next_action = row.get("control_reason") or next_action
        # Versioned rows already assessed their age when the control snapshot was read.
        card = status_card(f"batch:{row.get('id')}",
            state=batch_projection_state,
            reason_code=reason, next_action=next_action, at=updated,
            now=(timestamp(updated) or now) if freshness else now,
            stale_after=None if freshness else GEN_STALE_SECONDS,
            batch_id=row.get("id"), kind=row.get("kind"), state_label=row.get("state"), phase=row.get("phase"),
            round=row.get("round"), completed=row.get("completed"), total=row.get("total"),
            second_round={k: r2.get(k) for k in ("eligible", "tracked", "terminal", "state_counts", "state")})
        if freshness:
            card.update(freshness_age_seconds=row.get("age_seconds"),
                        stale_after_seconds=row.get("freshness_threshold_seconds"))
        return card
    cards = [project(row) for row in recent]
    def view(row):
        r2 = row.get("second_round") if isinstance(row.get("second_round"), dict) else {}
        return {**{k: row.get(k) for k in ("id", "kind", "batch_number", "batch_count", "state", "phase", "round",
                                           "completed", "total", "namespace_completed", "namespace_total", "updated_at",
                                           "dispatch_terminal", "error_summary")},
                "second_round": {k: r2.get(k) for k in ("eligible", "tracked", "terminal", "state_counts", "state")}}
    cards_by_id = {card.get("batch_id"): card for card in cards}
    current, stale_work, fault_work = [], [], []
    for row in rows:
        item = view(row)
        card = cards_by_id.get(row.get("id")) or project(row)
        if row.get("state") in {"running", "active"} and card["state"] == "normal":
            current.append(item)
        elif row.get("state") in {"running", "active"} and card["state"] == "stale":
            stale_work.append({**item, "status": "stale", "reason_code": card["reason_code"]})
        elif card["state"] == "fault":
            fault_work.append({**item, "status": "fault", "reason_code": card["reason_code"]})
    return {"cards": cards, "current": current, "pending": [view(row) for row in pending],
            "stale_work": stale_work, "fault_work": fault_work, "recent": [view(row) for row in recent]}


def loaders(app, page, now, server=None) -> dict[str, Callable[[], dict]]:
    """Return only the independent read-only panels required for a console page."""
    panels = {
        "overview": {"gen": lambda: _gen(app, now, server), "screen": lambda: _screen(app, now),
                     "pregate": lambda: _pregate(app, now), "scheduler": lambda: _scheduler(server, now)},
        "gen": {"gen": lambda: _gen(app, now, server)},
        "screen": {"screen": lambda: _screen(app, now), "pregate": lambda: _pregate(app, now),
                   "screen_jobs": lambda: _screen_jobs(server, now), "batches": lambda: _batches(server, now)},
        "system": {"scheduler": lambda: _scheduler(server, now), "work": lambda: _work(app, server, now),
                   "batches": lambda: _batches(server, now)},
    }
    return panels[page]
