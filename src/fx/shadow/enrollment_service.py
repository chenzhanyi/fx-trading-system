"""The shadow writer owns periodic enrolment. Requests coalesce across console restarts."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from ..data import config
from ..edge.outbox import atomic_write_json
from ..operations.admission import AdmissionClosed, AdmissionGate
from . import enroll

REQUEST = ".enroll-request.json"
RESULT = ".enroll-result.json"


def _read(path):
    try:
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else {}
    except (ValueError, OSError):
        return {}


def request_scan(root):
    root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(root / REQUEST, {"id": uuid.uuid4().hex})
    return {"state": "queued", "message": "已請影子服務掃描，完成後會更新清單"}


def status(root):
    result = _read(root / RESULT)
    rid = _read(root / REQUEST).get("id")
    return {"scan_pending": bool(rid and result.get("completed") != rid),
            "scan_error": result.get("message")}


def scan_once(root, settings, view):
    from ..bridge.httpd import paths_from_settings
    from ..bridge.status import load_view
    from ..strategies.loader import STRATEGIES_DIR
    from .hosts import load_hosts
    from .runner import registration_symbols

    _, state_file = paths_from_settings(settings, config.ROOT)
    symbols = registration_symbols()
    def inventory():
        return [dict(row, state="paused") if row["state"] == "ready"
                and (row.get("client") or {}).get("accepting") is False else row
                for row in view["workers"]]
    return enroll.scan(root, STRATEGIES_DIR, settings, symbols, hosts=load_hosts(settings),
                       inventory=inventory, bridge_view=lambda: load_view(state_file, symbols),
                       bursts=view["bursts"], local_free=lambda: view["local_free"])


class Enrollment:
    def __init__(self, root: Path, runs_dir: Path):
        self.root = root
        self.runs_dir = runs_dir
        self.gate = AdmissionGate(runs_dir / "_operations")
        self.due = 0
        self.seen = _read(root / RESULT).get("completed")

    def tick(self):
        from ..web.research_service import snapshot

        requested = _read(self.root / REQUEST).get("id")
        now = time.monotonic()
        if now < self.due and (not requested or requested == self.seen):
            return
        self.due = now + enroll.DEFAULTS["interval_s"]
        try:
            with self.gate.work_lease("shadow-auto-enroll-scan"):
                cfg = config.settings()
                policy = enroll.auto_settings(cfg)
                self.due = now + policy["interval_s"]
                view = snapshot(self.runs_dir)
                if not view["available"] or view.get("bursts") is None:
                    # No resource evidence, so leave the request pending. Failures
                    # here must never interrupt trading-day processing.
                    atomic_write_json(self.root / RESULT, {
                        "completed": self.seen, "message": view["detail"] if not view["available"]
                        else "等候工作站負載核對完成"})
                    return
                scan_once(self.root, cfg, view)
                atomic_write_json(self.root / RESULT, {"completed": requested})
                self.seen = requested
        except AdmissionClosed:
            self.due = 0
        except Exception as exc:
            print(f"影子自動加入稍後重試（{type(exc).__name__}）", flush=True)
            try:
                atomic_write_json(self.root / RESULT, {"completed": self.seen, "message": "暫時無法掃描，稍後重試"})
            except OSError:
                pass
