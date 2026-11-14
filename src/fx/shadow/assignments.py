"""Persistent workstation preferences shared by the console and runner."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from threading import Lock

from .runner import journal_for

_lock = Lock()


def read_assignments(root: Path) -> dict[str, str]:
    try:
        assignments = json.loads((root / "_assignments.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(assignments, dict) or not all(isinstance(w, str) for w in assignments.values()):
        raise ValueError("影子工作站指派文件格式錯誤")
    return assignments


def assign(root: Path, hosts: dict, pipeline, worker) -> dict:
    if not isinstance(pipeline, str) or not journal_for(root, pipeline).path.is_file():
        raise ValueError("找不到影子管道")
    if worker is not None and (not isinstance(worker, str) or worker not in hosts or not hosts[worker].enabled):
        raise ValueError("請選擇已啟用的工作站")
    with _lock:
        values = read_assignments(root)
        if worker is None:
            values.pop(pipeline, None)
        else:
            values[pipeline] = worker
        fd, path = tempfile.mkstemp(prefix=".assignments-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(values, f)
                f.write("\n")
            os.replace(path, root / "_assignments.json")
        finally:
            Path(path).unlink(missing_ok=True)
    return {"pipeline": pipeline, "worker": worker}
