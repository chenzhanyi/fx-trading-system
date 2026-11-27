"""Persistent workstation preferences shared by the console and runner."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from threading import Lock

from .runner import journal_for, journals

_lock = Lock()
_UNSET = object()


class AssignmentConflict(ValueError):
    pass


def read_assignments(root: Path) -> dict[str, str]:
    try:
        assignments = json.loads((root / "_assignments.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(assignments, dict) or not all(isinstance(w, str) for w in assignments.values()):
        raise ValueError("影子工作站指派文件格式錯誤")
    return assignments


def assignments_revision(values: dict[str, str]) -> str:
    payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def snapshot(root: Path) -> tuple[dict[str, str], str]:
    with _lock:
        values = read_assignments(root)
        return values, assignments_revision(values)


def _write(root: Path, values: dict[str, str]) -> None:
    fd, path = tempfile.mkstemp(prefix=".assignments-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(values, f)
            f.write("\n")
        os.replace(path, root / "_assignments.json")
    finally:
        Path(path).unlink(missing_ok=True)


def assign(root: Path, hosts: dict, pipeline, worker, expected_worker=_UNSET) -> dict:
    if not isinstance(pipeline, str):
        raise ValueError("找不到影子管道")
    with _lock:
        values = read_assignments(root)
        if expected_worker is not _UNSET and values.get(pipeline) != expected_worker:
            raise AssignmentConflict("管道指派已變更，請重新整理後再試")
        if not journal_for(root, pipeline).path.is_file():
            raise ValueError("找不到影子管道")
        if worker is not None and (not isinstance(worker, str) or worker not in hosts or not hosts[worker].enabled):
            raise ValueError("請選擇已啟用的工作站")
        if worker is None:
            values.pop(pipeline, None)
        else:
            values[pipeline] = worker
        _write(root, values)
    return {"pipeline": pipeline, "worker": worker}


def apply_rebalance(root: Path, hosts: dict, expected_revision: str, expected_plan_id: str, planner) -> dict:
    """Plan against one assignment snapshot and commit all moves together."""
    with _lock:
        current = read_assignments(root)
        if assignments_revision(current) != expected_revision:
            raise AssignmentConflict("管道指派已變更，請重新預覽")
        pipelines = {journal.directory.name for journal in journals(root)}
        plan = planner(sorted(pipelines), current)
        if plan["plan_id"] != expected_plan_id:
            raise AssignmentConflict("管道或工作站狀態已變更，請重新預覽")
        updated = dict(current)
        for move in plan["moves"]:
            if not isinstance(move, dict):
                raise AssignmentConflict("影子改派資料格式錯誤")
            pipeline, worker = move.get("pipeline"), move.get("to")
            if not isinstance(pipeline, str) or pipeline not in pipelines:
                raise AssignmentConflict(f"找不到影子管道：{pipeline}")
            if worker == "local":
                updated.pop(pipeline, None)
            else:
                updated[pipeline] = worker
        for pipeline, worker in updated.items():
            if pipeline not in pipelines:
                raise AssignmentConflict(f"找不到影子管道：{pipeline}")
            if not isinstance(worker, str) or worker not in hosts or not hosts[worker].enabled:
                raise AssignmentConflict(f"請選擇已啟用的工作站：{worker}")
        if updated != current:
            _write(root, updated)
        return {**plan, "assignment_revision": assignments_revision(updated)}
