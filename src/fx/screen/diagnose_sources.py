"""Readers for the recorded first-round diagnosis. No execution, admission or ledger access."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from ..operations import tune_batch
from ..stratgen.sheet import normalized_text, table_rows
from . import tune_gate
from .worker_failure import worker_failure_kind

HASHES = tune_batch.HASH_FIELDS
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, tune_batch.TuneBatchError, subprocess.SubprocessError)
SHA = re.compile(r"[0-9a-f]{64}")


def document(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("不是一般檔案")
    if not path.exists():
        return None
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("記錄格式不符")
    return value


def identity(row):
    if not isinstance(row, dict) or type(row.get("version")) is not int or row["version"] < 1:
        return None
    if not all(isinstance(row.get(k), str) and SHA.fullmatch(row[k]) for k in HASHES):
        return None
    return row["version"], row[HASHES[0]], row[HASHES[1]]


def sheet_info(raw):
    # Only the basic-info table is relevant. Use the rulesheet parser's own table and hash conventions.
    match = re.search(r"^## 基本信息[ \t]*\n(.*?)(?=^## |\Z)", raw, re.M | re.S)
    cells = table_rows(list(enumerate(match[1].splitlines(), 1))) if match else []
    info = {values[0]: values[1] for _, values in reversed(cells) if len(values) >= 2}
    metadata = {k: info.get(label) for k, label in (("name", "名稱"), ("symbol", "品種"), ("timeframe", "判定週期"),
                                                    ("strategy_type", "類型"), ("source", "收件來源"))}
    return metadata, hashlib.sha256(normalized_text(raw).encode()).hexdigest()


@lru_cache(maxsize=256)
def historical_sheet(root, head, code, digest):
    """Resolve the old metadata solely from tracked versions of this strategy's named rulesheet."""
    if not head or not SHA.fullmatch(digest):
        return {}
    raw = tune_gate._git(root, "log", "--format=", "--raw", "--no-renames", "--no-abbrev", head, "--",
                         f"strategies/{code}/規則單.md")
    seen = set()
    for line in raw.splitlines():
        change = line.split(b"\t", 1)[0].split()
        if len(change) != 5 or not change[1].startswith(b"100") or change[3] in seen:
            continue
        seen.add(change[3])
        meta, actual = sheet_info(tune_gate._git(root, "cat-file", "blob", change[3].decode()).decode())
        if actual == digest:
            return meta
    return {}


def _original(root, head, rel, entry, stage):
    # Older manifests predate pinned hashes. Use the freeze at registration, as the admission gate does.
    original = identity(entry)
    if original is None:
        commit = tune_gate._registered_commit(root, head, rel)
        version, hashes = tune_gate._committed_identity(root, commit, entry["code"])
        if version != entry["version"] or not hashes:
            raise ValueError("舊清單的凍結版本未能核實")
        original = (version, *hashes)
    checked = stage.get("preflight") or {}
    if any(k in checked for k in HASHES) and identity({**checked, "version": entry["version"]}) != original:
        raise ValueError("調參記錄與登記版本不符")
    return original


def _grid_interruption(job_id, code, stage):
    """Explain a recorded interruption only. Retry eligibility belongs to the optimizer."""
    grid = stage.get("grid")
    if (not isinstance(grid, dict) or grid.get("kind") != "grid"
            or grid.get("client_ref") != f"tb-{job_id}-{code}-grid"
            or not isinstance(grid.get("batch_id"), str) or not tune_batch.JOB_ID_RE.fullmatch(grid["batch_id"])):
        return None
    phase = (stage.get("phase"), grid.get("state"))
    message = grid.get("message")
    if phase == ("grid", "submitted") and message == "Windows 工作站記憶體不足，已暫停派發這批調優。":
        return "tune_memory"
    if (phase == ("error", "failed") and isinstance(message, str)
            and (message == "遠端SCP傳檔逾時" or re.fullmatch(
                r"遠端工作站傳檔失敗（SCP rc=[0-9]+, type=(?:connection_timeout|scp_failure|sftp_failure)）", message))):
        return "tune_upload"
    return None


def tuning_receipts(root, states, warnings):
    """Read named tuning receipts, matching each to its committed plan and exact freeze."""
    by_identity = defaultdict(list)
    if states.is_symlink() or states.parent.is_symlink():
        warnings.add("調參目錄無法安全讀取。")
        return by_identity
    if not states.is_dir():
        return by_identity
    batches = []
    for directory in sorted(states.iterdir()):
        if directory.is_symlink() or not directory.is_dir() or not tune_batch.JOB_ID_RE.fullmatch(directory.name):
            continue
        try:
            saved = document(directory / "state.json")
            if not saved:
                continue
            rel = saved["manifest_path"]
            # Restrict the source to the tuning manifest directories. Never follow an arbitrary receipt path.
            if not isinstance(rel, str) or not re.fullmatch(r"docs/(?:auto-tune/[^/]+|B類調優批次-[^/]+)\.json", rel):
                raise ValueError("登記清單路徑未能核對")
            batches.append((directory, saved, rel))
        except READ_ERRORS:
            warnings.add(f"調參批次 {directory.name} 的登記資料未能核對。")
    if not batches:
        return by_identity
    try:
        head = tune_gate._git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        tracked = tune_gate._tracked_manifests(root, head, tuple(sorted({rel for _, _, rel in batches})))
    except READ_ERRORS:
        warnings.add("調參清單的已提交版本無法核對。")
        return by_identity
    for directory, state, rel in batches:
        try:
            path = root / rel
            if path.resolve() != path or rel not in tracked:
                raise ValueError("未核實的登記清單")
            plan, digest = tune_gate._plan_at(path, tune_gate._signature(path), tracked[rel])
            if (digest != state.get("manifest_sha256") or digest[:12] != directory.name
                    or plan["manifest_id"] != state.get("manifest_id")):
                raise ValueError("登記清單與調參收據不符")
            stages = state["strategies"]
            for entry in plan["strategies"]:
                code = entry["code"]
                stage = stages.get(code, {})
                try:
                    original = _original(root, head, rel, entry, stage)
                    screen = stage.get("screen") or {}
                    target = identity(screen)
                    if (target is None and screen.get("version") == original[0]
                            and (stage.get("retune") or {}).get("skipped") is True and not any(k in screen for k in HASHES)):
                        target = original
                    # Store only the decision and handoff metadata. Scores of tuning candidates are unnecessary.
                    receipt = {"phase": stage.get("phase", "pending"), "plateau": (stage.get("plateau") or {}).get("status"),
                               "interruption": _grid_interruption(directory.name, code, stage),
                               "screen_state": screen.get("state"), "target": target,
                               "paused": (directory / tune_batch.PAUSE_NAME).is_file(),
                               "stuck": bool(tune_batch.screen_stuck(screen))}
                    for key in {original, target} - {None}:
                        by_identity[(code, key)].append(receipt)
                except READ_ERRORS:
                    warnings.add(f"{code} 的調參版本未能核對。")
        except READ_ERRORS:
            warnings.add(f"調參批次 {directory.name} 與已提交清單未能核對。")
    return by_identity


ERROR_LABELS = {
    "worker_timeout": "工作站連線逾時",
    "eligibility": "凍結版本缺兩輪制資格", "local_only": "該版需指定本機派工", "timeout": "執行逾時",
    "permission": "工作站拒絕存取", "invalid_result": "工作站未回傳可讀結果", "resource": "工作站資源或連線不足",
    "program": "程式例外", "validation": "驗證段已使用或狀態不明", "unknown": "錯誤原因未能確認",
}
ACTIONS = {"completed": "同版本與指紋已有完成收據", "superseded": "舊版本或指紋已變更", "active": "同版已在排隊或執行",
           "excluded": "原版本不具送篩資格", "conditional": "恢復後可交由原流程檢查資格及驗證段用量",
           "review": "需查明後再決定"}


def _cause(message):
    # Never publish raw process output, diagnostic paths, request snapshots or credentials.
    text = message.lower() if isinstance(message, str) else ""
    for key, terms in (("validation", ("驗證段保護", "已使用驗證段", "驗證段已用")),
                       ("eligibility", ("凍結版本沒有兩輪制", "來源證據不足")), ("local_only", ("指定本機派工",)),
                       ("timeout", ("逾時", "超時", "timed out", "timeout")), ("permission", ("permission denied", "拒絕存取")),
                       ("invalid_result", ("未回傳有效回測結果", "輸出不是有效結果")),
                       ("resource", ("記憶體不足", "連線中斷", "connection reset", "out of memory")),
                       ("program", ("typeerror:", "attributeerror:", "keyerror:", "nameerror:", "assertionerror:"))):
        if any(term in text for term in terms):
            return key
    return "unknown"


def job_receipts(runs, warnings, *, project_root=None):
    path = runs / "_screen" / "jobs.json"
    by_identity = defaultdict(list)
    errors = []
    try:
        if runs.is_symlink() or path.parent.is_symlink():
            raise ValueError("不安全的目錄")
        queue = document(path)
        if queue is None:
            warnings.add("未見篩選任務簿，無法核對派工或錯誤數。")
            return by_identity, errors, None
        if queue.get("schema") != 1 or not isinstance(queue.get("jobs"), list):
            raise ValueError("不支援的任務簿")
        for job in queue["jobs"]:
            if not isinstance(job, dict) or not tune_batch.CODE_RE.fullmatch(str(job.get("code", ""))) \
                    or not tune_batch.JOB_ID_RE.fullmatch(str(job.get("id", ""))):
                warnings.add("部分任務缺少有效代號，已略過。")
                continue
            ident = identity(job)
            state, version = job.get("state"), job.get("version")
            if state not in ("queued", "running", "done", "error", "skipped", "cancelled", "interrupted"):
                warnings.add("部分任務狀態未能核對，已略過。")
                continue
            item = {"id": job["id"], "state": state, "code": job["code"],
                    "version": version if type(version) is int and version > 0 else None}
            if ident:
                by_identity[(job["code"], ident)].append(item)
            if item["state"] == "error":
                item["cause"] = worker_failure_kind(project_root or runs.parent, job) or _cause(job.get("message"))
                errors.append((item, ident, item["cause"]))
        return by_identity, errors, queue.get("auto_enabled")
    except READ_ERRORS:
        warnings.add("篩選任務簿無法核對，錯誤與派工狀態未知。")
        return by_identity, errors, None


def job_errors(errors, jobs, freezes, recorded):
    rows = []
    for item, ident, cause in errors:
        key = item["code"], ident
        states = {j["state"] for j in jobs.get(key, ())}
        if ident and (key in recorded or "done" in states):
            action = "completed"
        elif not ident or not freezes.get(item["code"]):
            action = "review"
        elif ident != freezes[item["code"]]:
            action = "superseded"
        elif states & {"queued", "running"}:
            action = "active"
        elif cause == "eligibility":
            action = "excluded"
        elif cause in ("timeout", "worker_timeout", "resource", "permission", "local_only"):
            action = "conditional"
        else:
            action = "review"
        rows.append({"id": item["id"], "code": item["code"], "version": item["version"], "cause": cause,
                     "detail": ERROR_LABELS[cause], "action": action, "action_label": ACTIONS[action]})
    return rows
