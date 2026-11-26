"""Common state and freshness rules for the read-only console projections."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .api import clean

LABELS = {
    "normal": "正常",
    "waiting": "等待中",
    "action_required": "待你處理",
    "stale": "資料過舊",
    "fault": "故障",
    "unknown": "未知",
}
OWNERS = {"normal": "系統", "waiting": "待前置", "action_required": "你",
          "stale": "系統", "fault": "你", "unknown": "待前置"}


def timestamp(value):
    """Normalize the stored ISO time or epoch seconds to a UTC datetime."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, tz=timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def status_card(entity_id, *, state, reason_code, next_action, at=None, now=None,
                stale_after=None, owner=None, missing_reason=None, stale_reason=None, **details):
    observed = timestamp(at)
    now = datetime.now(timezone.utc) if now is None else timestamp(now)
    age = (now - observed).total_seconds() if observed is not None else None
    original_state = state
    if age is not None and age < 0:
        age = None
        if state == "normal" or stale_after is not None:
            state, reason_code = "unknown", "TIMESTAMP_IN_FUTURE"
            next_action = "檢查來源與控制台的時鐘是否一致。"
    elif stale_after is not None and age is not None and age > stale_after:
        state, reason_code = "stale", stale_reason or f"{reason_code}_STALE"
        next_action = "等待來源更新後再確認目前狀態。"
    elif state == "normal" and observed is None:
        state, reason_code = "unknown", missing_reason or f"{reason_code}_MISSING"
        next_action = "等待來源回報有效的時間。"
    return {
        **details,
        "entity_id": str(entity_id),
        "state": state,
        "label": LABELS[state],
        "reason_code": reason_code,
        "as_of": observed.isoformat() if observed is not None else None,
        "freshness_age_seconds": age,
        "stale": state == "stale",
        "stale_after_seconds": stale_after,
        "owner": owner if state == original_state and owner in OWNERS.values() else OWNERS[state],
        "next_action": next_action,
    }


def panel(name, loader, *, now=None):
    """Keep a bad source or response from masking the other panels."""
    try:
        result = clean(loader())
        if not isinstance(result, dict):
            raise ValueError("projection panel must be an object")
        json.dumps(result, allow_nan=False)
        return result
    except Exception:
        return {"error": status_card(name, state="fault", reason_code="PROJECTION_SOURCE_ERROR",
                                     next_action="暫時讀不到這個區塊，請重試或檢查來源紀錄。", now=now)}


def admission(app, now):
    """Read only the admission decision and its time from the atomic snapshot."""
    path = app.runs_dir / "_operations" / "admission.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("invalid admission snapshot path")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return status_card("admission", state="unknown", reason_code="ADMISSION_MISSING", now=now,
                           closed=None, next_action="等待系統記錄作業受理狀態。")
    if (not isinstance(data, dict) or data.get("schema") != "fx-operation-admission-v1"
            or not isinstance(data.get("closed"), bool)):
        raise ValueError("invalid admission snapshot")
    if data["closed"]:
        return status_card("admission", state="waiting", reason_code="ADMISSION_CLOSED",
                           at=data.get("closed_at"), now=now, closed=True, owner="你",
                           display_message="系統停機中（admission 關閉）",
                           next_action="需要接受新作業時，請由系統管理員恢復受理。")
    return status_card("admission", state="normal", reason_code="ADMISSION_OPEN",
                       at=data.get("released_at"), now=now, closed=False,
                       missing_reason="ADMISSION_OPEN_TIME_MISSING", next_action="可以提交新作業。")
