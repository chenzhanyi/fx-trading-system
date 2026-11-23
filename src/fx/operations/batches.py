"""Read/control facade for immutable main and COT batch cohorts.

The console owns one :class:`BatchOperations` instance. It reads coordinator
checkpoints/reports and writes only durable control markers; the coordinator
remains the sole writer of native plan progress and batch reports.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path


MAIN_MANIFEST = "main-batch-manifest-2026-11-20.json"


def _canonical_sha(data):
    body = dict(data)
    stated = body.pop("manifest_sha256", None)
    actual = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    if stated != actual:
        raise ValueError("manifest hash mismatch")
    return stated


class BatchOperations:
    def __init__(self, *, repo_root: Path, state_root: Path, reports_root: Path,
                 native_plan=None, native_action=None, quota_reader=None, guard_reader=None,
                 wake_callback=None, clock=time.time):
        self.repo_root = Path(repo_root).resolve()
        self.docs = self.repo_root / "docs"
        self.state_root = Path(state_root)
        self.reports_root = Path(reports_root)
        self.native_plan = native_plan or (lambda: None)
        self.native_action = native_action or (lambda _action, _plan_id: None)
        self.native_control_available = native_plan is not None and native_action is not None
        self.quota_reader = quota_reader or (lambda: None)
        self.guard_reader = guard_reader or (lambda: {"development_busy": True, "model_ok": False})
        self.wake_callback = wake_callback or (lambda: None)
        self.clock = clock

    def _manifest_rows(self):
        main_path = self.docs / MAIN_MANIFEST
        if not self._committed_bytes(main_path):
            raise ValueError("registered main manifest is not the committed immutable source")
        main = json.loads(main_path.read_text(encoding="utf-8"))
        _canonical_sha(main)
        rows = [("main", main_path, main, self.state_root / "main-batch-coordinator",
                 self.reports_root / "main-batches-20261120")]
        cot = []
        for path in self.docs.glob("cot-main-batch-*.json"):
            if not self._committed_bytes(path):
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            digest = _canonical_sha(data)
            seq = int(data.get("sequence", 0))
            if path.name != f"cot-main-batch-{seq:03d}-{digest[:12]}.json":
                raise ValueError("COT registration filename mismatch")
            namespace = data.get("coordinator_namespace")
            expected = (f"cot-main-{seq:03d}-"
                        f"{(data.get('source_bindings') or {}).get('eligibility_manifest_sha256', '')[:12]}")
            if namespace != expected or data.get("manifest_id") != expected:
                raise ValueError("COT namespace mismatch")
            cot.append((seq, path, data, namespace))
        cot.sort(key=lambda x: x[0])
        if cot:
            scripts_dir = str(self.repo_root / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import run_registered_cot_batches as cot_scheduler
            superseded = cot_scheduler.validate_supersession(
                [(seq, path, data) for seq, path, data, _namespace in cot])
        else:
            superseded = set()
        for seq, path, data, namespace in cot:
            if namespace in superseded:
                continue
            rows.append((namespace, path, data,
                         self.state_root / f"{namespace}-coordinator",
                         self.reports_root / f"{namespace}-reports"))
        return rows

    def _committed_bytes(self, path):
        if path.is_symlink() or not path.is_file():
            return False
        try:
            rel = path.resolve().relative_to(self.repo_root).as_posix()
        except ValueError:
            return False
        result = subprocess.run(["git", "cat-file", "blob", f"HEAD:{rel}"], cwd=self.repo_root,
                                capture_output=True)
        return result.returncode == 0 and result.stdout == path.read_bytes()

    @staticmethod
    def _read(path, default):
        try:
            if path.is_symlink():
                raise ValueError("state file is a symlink")
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default

    def _native_control_dir(self, plan_id):
        digest = hashlib.sha256(str(plan_id).encode("utf-8")).hexdigest()[:24]
        return self.state_root / "native-plan-controls" / digest

    def _native_plan_snapshot(self):
        if self.native_control_available:
            return self.native_plan()
        path = self.state_root / "inbox" / "轉換計劃.json"
        if path.is_symlink():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        plan = data.get("active")
        if not isinstance(plan, dict):
            history = data.get("history") or []
            plan = history[0] if history and isinstance(history[0], dict) else None
        if not plan:
            return None
        items = plan.get("items") or []
        counts = {}
        for item in items:
            state = (item or {}).get("status", "unknown")
            counts[state] = counts.get(state, 0) + 1
        return {"id": plan.get("id"), "state": plan.get("state"),
                "created": plan.get("created"), "finished": plan.get("finished"),
                "total": len(items), "items": items, "counts": counts,
                "quota": plan.get("quota"), "settings": plan.get("settings"),
                "note": plan.get("note") or ""}

    def listing(self):
        batches = []
        registered_plan_ids = set()
        for namespace, manifest_path, manifest, state_dir, reports_dir in self._manifest_rows():
            cp = self._read(state_dir / "checkpoint.json", {})
            active = cp.get("active_batch") or {}
            if active.get("plan_id"):
                registered_plan_ids.add(active["plan_id"])
            control = self._read(state_dir / "control.json", {"session_generation": 0})
            paused = (state_dir / "PAUSE").exists()
            cancel_requested = (state_dir / "CANCEL").exists()
            completed = cp.get("completed") or {}
            total_keys = sum(len(b.get("keys") or []) for b in manifest.get("batches") or [])
            completed_items = 0
            for batch in manifest.get("batches") or []:
                report = self._read(reports_dir / f"batch-{int(batch['number']):02d}.json", {})
                if report and report.get("manifest_sha256") == manifest.get("manifest_sha256"):
                    completed_items += len(report.get("screen") or {})
            active_plan = self._native_plan_snapshot() if active.get("plan_id") else None
            cancelled_batches = cp.get("cancelled_batches") or {}
            for batch in manifest.get("batches") or []:
                number = int(batch["number"])
                control_dir = state_dir / "cohorts" / f"batch-{number:03d}"
                report = self._read(reports_dir / f"batch-{number:02d}.json", {})
                screen = report.get("screen") or {}
                r2_candidates = {key for key, outcome in screen.items()
                    if isinstance(outcome, dict) and outcome.get("category") == "first_round_pass"
                    and outcome.get("first_round_passed") is True}
                r2_tracking = report.get("second_round_tracking") or {}
                r2 = bool(r2_candidates)
                r2_states = {}
                for key, item in r2_tracking.items():
                    state_name = (item or {}).get("state", "unknown")
                    r2_states[state_name] = r2_states.get(state_name, 0) + 1
                r2_terminal = (not r2_candidates or all(
                    key in r2_tracking and (r2_tracking[key] or {}).get("retry_allowed") is False
                    for key in r2_candidates))
                r2_cancelled = bool(r2_candidates) and all(
                    key in r2_tracking and (r2_tracking[key] or {}).get("state") == "cancelled_by_operator"
                    for key in r2_candidates)
                round_name = "second" if r2 else "first"
                round_dir = control_dir / ("second-round" if r2 else "first-round")
                done = str(number) in completed
                is_active = active.get("number") == number
                control = self._read(round_dir / "control.json", {"session_generation": 0})
                cohort_paused = (round_dir / "PAUSE").exists()
                cancel_requested = (round_dir / "CANCEL").exists()
                if str(number) in cancelled_batches or (round_name == "second" and r2_cancelled):
                    state = "cancelled"
                elif cancel_requested:
                    state = "cancelling"
                elif cp.get("halted", {}).get("batch") == number:
                    state = "halted"
                elif (cohort_paused or paused) and is_active:
                    state = "paused"
                elif is_active:
                    state = (active_plan or {}).get("state") or active.get("state") or "running"
                elif done and round_name == "second" and not r2_terminal:
                    state = "second_round_tracking"
                elif done:
                    state = "completed"
                elif cohort_paused:
                    state = "paused"
                else:
                    state = "queued"
                number_done = (len(batch.get("keys") or []) if done else
                               len((report.get("screen") or {})) if report else 0)
                if is_active:
                    plan_counts = (active_plan or {}).get("counts") or {}
                    if isinstance(plan_counts, dict):
                        number_done = (int(plan_counts["completed"]) if "completed" in plan_counts else sum(
                            int(plan_counts.get(k, 0) or 0) for k in ("done", "skipped", "failed", "cancelled", "waiting")))
                control_revision = int(control.get("session_generation", 0))
                identity = {"id": f"{namespace}:{number:03d}", "manifest": manifest["manifest_sha256"],
                            "batch": number, "plan": active.get("plan_id") if is_active else None,
                            "state": state, "round": round_name, "revision": control_revision}
                row_id = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()[:20]
                batch_count = len(manifest.get("batches") or [])
                batches.append({"id": identity["id"], "kind": "main" if namespace == "main" else "cot",
                    "namespace": namespace, "manifest_sha256": manifest["manifest_sha256"],
                    "manifest_path": str(manifest_path), "batch_number": number,
                    "batch_count": batch_count, "state": state, "phase": active.get("phase", "first_round") if is_active else
                    "second_round" if r2 else "first_round",
                    "round": round_name,
                    "completed": number_done, "total": len(batch.get("keys") or []),
                    "namespace_completed": completed_items, "namespace_total": total_keys,
                    "dispatch_terminal": done or str(number) in cancelled_batches,
                    "second_round": {"eligible": len(r2_candidates), "tracked": len(r2_tracking),
                                     "terminal": r2_terminal, "state_counts": r2_states,
                                     "state": ("not_applicable" if not r2_candidates else
                                               "cancelled" if r2_cancelled else
                                               "complete" if r2_terminal else "tracking")},
                    "updated_at": cp.get("updated_at") or active.get("started_at"),
                    "error_summary": (cp.get("halted") or {}).get("reason") if state == "halted" else None,
                    "active": ({"plan_id": active.get("plan_id"), "state": (active_plan or {}).get("state"),
                                "completed": (active_plan or {}).get("counts")} if is_active else None),
                    "native_plan": ({"id": active.get("plan_id"), "state": (active_plan or {}).get("state")}
                                    if is_active else {"id": None, "state": None}),
                    "control": {"pause_requested": cohort_paused or (paused and is_active),
                                "cancel_requested": cancel_requested,
                                "terminal": state in ("completed", "cancelled", "halted"),
                                "resume_allowed": (cohort_paused or (paused and is_active)) and not cancel_requested,
                                "available": self.native_control_available or not (is_active and active.get("plan_id"))},
                    "session_generation": control_revision, "row_id": row_id,
                    "report_paths": ([str(reports_dir / f"batch-{number:02d}.json"),
                                      str(reports_dir / f"batch-{number:02d}.md")] if report else [])})
        native = self._native_plan_snapshot()
        if (isinstance(native, dict) and native.get("id")
                and native.get("state") in ("running", "paused")
                and native["id"] not in registered_plan_ids):
            plan_id = native["id"]
            native_dir = self._native_control_dir(plan_id)
            control = self._read(native_dir / "control.json", {"session_generation": 0})
            cancel_requested = (native_dir / "CANCEL").exists()
            plan_counts = native.get("counts") or {}
            total = int(native.get("total", sum(int(x or 0) for x in plan_counts.values())))
            completed_count = sum(int(v or 0) for k, v in plan_counts.items()
                                  if k not in ("pending", "running"))
            state = "cancelling" if cancel_requested else native["state"]
            identity = {"id": f"native:{plan_id}", "plan": plan_id, "state": state,
                        "revision": int(control.get("session_generation", 0))}
            row_id = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()[:20]
            batches.append({"id": identity["id"], "kind": "native", "namespace": "native",
                "manifest_sha256": None, "manifest_path": None, "batch_number": 0,
                "batch_count": 1, "state": state, "phase": "generation", "round": "native",
                "completed": completed_count, "total": total, "namespace_completed": completed_count,
                "namespace_total": total, "updated_at": native.get("updated_at") or native.get("created"),
                "error_summary": native.get("last_error"),
                "active": {"plan_id": plan_id, "state": native["state"], "completed": plan_counts},
                "native_plan": {"id": plan_id, "state": native["state"]},
                "control": {"pause_requested": (native_dir / "PAUSE").exists(),
                    "cancel_requested": cancel_requested, "terminal": False,
                    "resume_allowed": (native_dir / "PAUSE").exists() and not cancel_requested,
                    "available": self.native_control_available},
                "session_generation": identity["revision"], "row_id": row_id,
                "report_paths": []})
        return {"batches": batches}

    def detail(self, batch_id):
        row = next((r for r in self.listing()["batches"] if r["id"] == batch_id), None)
        if row is None:
            raise ValueError("unknown batch id")
        return row

    def control(self, batch_id, action, body):
        if batch_id.startswith("native:"):
            return self._control_native(batch_id, action, body)
        import fcntl
        initial = self.detail(batch_id)
        state_dir = self.state_root / ("main-batch-coordinator" if initial["namespace"] == "main"
                                      else f"{initial['namespace']}-coordinator")
        cohort_dir = state_dir / "cohorts" / f"batch-{initial['batch_number']:03d}"
        round_dir = cohort_dir / ("second-round" if initial["round"] == "second" else "first-round")
        round_dir.mkdir(parents=True, exist_ok=True)
        with (round_dir / "control.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = self.detail(batch_id)
            if row["native_plan"]["id"] and not self.native_control_available:
                raise RuntimeError("目前已連結執行中的原生計畫；請在控制台啟動後操作")
            expected = (body.get("session_generation") == row["session_generation"]
                        and body.get("row_id") == row["row_id"]
                        and body.get("manifest_sha256") == row["manifest_sha256"]
                        and int(body.get("batch_number", -1)) == row["batch_number"]
                        and body.get("round", row["round"]) == row["round"])
            if row["native_plan"]["id"]:
                expected = expected and body.get("plan_id") == row["native_plan"]["id"]
            if not expected or row["round"] != initial["round"]:
                raise ValueError("stale batch action; refresh status and retry")
            namespace = row["namespace"]
            state_dir = self.state_root / ("main-batch-coordinator" if namespace == "main"
                                          else f"{namespace}-coordinator")
            control_path = round_dir / "control.json"
            control = self._read(control_path, {"session_generation": 0})
            control["session_generation"] = int(control.get("session_generation", 0)) + 1
            control.update({"last_action": action, "batch_number": row["batch_number"],
                            "manifest_sha256": row["manifest_sha256"], "requested_at": time.time()})
            if action == "pause":
                if row["control"]["terminal"]:
                    raise ValueError("terminal batch cannot be paused")
                (round_dir / "PAUSE").write_text("console pause requested\n", encoding="utf-8")
                if row["round"] == "first" and row["native_plan"]["id"] and row["native_plan"].get("state") == "running":
                    self.native_action("pause", row["native_plan"]["id"])
            elif action == "resume":
                if row["control"]["terminal"] or row["control"]["cancel_requested"]:
                    raise ValueError("terminal/cancelled batch cannot be resumed")
                if (state_dir / "PAUSE").exists():
                    raise RuntimeError("legacy namespace pause is still active; clear it through its existing owner first")
                if self.native_control_available:
                    guards = self.guard_reader()
                    if row["round"] == "first":
                        quota = self.quota_reader()
                        if not quota or float(quota.get("remaining_percent", -1)) < 25:
                            raise RuntimeError("quota is unknown or below the reserved 25 percent")
                        if not guards.get("model_ok"):
                            raise RuntimeError("model guard blocks resume")
                    if guards.get("development_busy"):
                        raise RuntimeError("development or model guard blocks resume")
                (round_dir / "PAUSE").unlink(missing_ok=True)
                if row["round"] == "first" and row["native_plan"]["id"] and row["native_plan"].get("state") == "paused":
                    try:
                        self.native_action("resume", row["native_plan"]["id"])
                    except Exception:
                        (round_dir / "PAUSE").write_text("resume failed; remain paused\n", encoding="utf-8")
                        raise
            elif action == "cancel":
                if row["control"]["terminal"]:
                    return {"ok": True, "message": "batch is already terminal", "batch": row}
                (round_dir / "CANCEL").write_text("console cancel requested; finish current item safely\n", encoding="utf-8")
                if row["round"] == "first" and row["native_plan"]["id"] and row["native_plan"].get("state") == "running":
                    self.native_action("pause", row["native_plan"]["id"])
            else:
                raise ValueError("unsupported batch action")
            tmp = control_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(control, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, control_path)
            self.wake_callback()
            updated = self.detail(batch_id)
            return {"ok": True, "message": f"{action} request recorded", "batch": updated}

    def _control_native(self, batch_id, action, body):
        import fcntl
        if not self.native_control_available:
            raise RuntimeError("原生收件計畫目前僅供離線檢視；啟動控制台後才能操作")
        plan_id = batch_id.removeprefix("native:")
        native_dir = self._native_control_dir(plan_id)
        native_dir.mkdir(parents=True, exist_ok=True)
        with (native_dir / "control.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = self.detail(batch_id)
            expected = (body.get("plan_id") == plan_id
                        and body.get("row_id") == row["row_id"]
                        and body.get("session_generation") == row["session_generation"]
                        and body.get("round", "native") == "native")
            if not expected:
                raise ValueError("stale native plan action; refresh status and retry")
            control_path = native_dir / "control.json"
            control = self._read(control_path, {"session_generation": 0})
            control["session_generation"] = int(control.get("session_generation", 0)) + 1
            control.update({"plan_id": plan_id, "last_action": action, "requested_at": time.time()})
            plan = self._native_plan_snapshot()
            if not plan or plan.get("id") != plan_id or plan.get("state") not in ("running", "paused"):
                raise ValueError("native plan is no longer active")
            if action == "pause":
                (native_dir / "PAUSE").write_text("console pause requested\n", encoding="utf-8")
                if plan.get("state") == "running":
                    self.native_action("pause", plan_id)
            elif action == "resume":
                if (native_dir / "CANCEL").exists():
                    raise ValueError("cancelled native plan cannot be resumed")
                quota = self.quota_reader()
                guards = self.guard_reader()
                if not quota or float(quota.get("remaining_percent", -1)) < 25:
                    raise RuntimeError("quota is unknown or below the reserved 25 percent")
                if not guards.get("model_ok") or guards.get("development_busy"):
                    raise RuntimeError("quota/model/development guard blocks resume")
                (native_dir / "PAUSE").unlink(missing_ok=True)
                if plan.get("state") == "paused":
                    self.native_action("resume", plan_id)
            elif action == "cancel":
                (native_dir / "CANCEL").write_text(
                    "console cancel requested; current generation item will finish safely\n", encoding="utf-8")
                if plan.get("state") == "running":
                    self.native_action("pause", plan_id)
                counts = plan.get("counts") or {}
                if plan.get("state") == "paused" and int(counts.get("running", 0) or 0) == 0:
                    self.native_action("cancel", plan_id)
            else:
                raise ValueError("unsupported native plan action")
            tmp = control_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(control, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, control_path)
            self.wake_callback()
            try:
                updated = self.detail(batch_id)
            except ValueError:
                updated = {**row, "state": "cancelled", "control": {**row["control"],
                    "cancel_requested": True, "terminal": True}}
            return {"ok": True, "message": f"{action} request recorded", "batch": updated}

    def reconcile_native_cancel(self):
        """Cancel pending work only after the active item has left the running state."""
        plan = self._native_plan_snapshot()
        if not isinstance(plan, dict) or plan.get("state") != "paused" or not plan.get("id"):
            return None
        native_dir = self._native_control_dir(plan["id"])
        if not (native_dir / "CANCEL").exists():
            return None
        if int(((plan.get("counts") or {}).get("running", 0)) or 0) != 0:
            return {"state": "draining", "plan_id": plan["id"]}
        self.native_action("cancel", plan["id"])
        return {"state": "cancelled", "plan_id": plan["id"]}


def _native_items_in_flight(plan, other_work) -> int:
    """計劃裡真正還在生成隊列（排隊或運行）的條目數。

    計劃把「額度用盡、等重新排上」也標成 running，但它已不在生成隊列裡；計算它會讓
    停機前的排空永遠等不到（2026-11-23：主批 002 暫停後控制台無法安全重啟）。
    生成隊列裡的任務本身已在 other_work 裡逐條列出，這裡只再數仍在隊列中的計劃條目。"""
    items = (plan or {}).get("items")
    if not isinstance(items, list):
        return int(((plan or {}).get("counts") or {}).get("running", 0) or 0)
    in_queue = {row.get("code") for row in other_work or [] if row.get("kind") == "generation"}
    return sum(1 for it in items if isinstance(it, dict) and it.get("status") == "running"
               and it.get("code") in in_queue)


class ConsoleBatchScheduler:
    """Joinable in-process scheduler for main/COT ticks and one-shot R2 tracking."""

    def __init__(self, manager: BatchOperations, admission_gate, *, repo_root: Path,
                 interval_seconds=60, tracker_interval_seconds=60, coordinator=None, tracker=None,
                 active_work=None):
        self.manager = manager
        self.admission_gate = admission_gate
        self.repo_root = Path(repo_root).resolve()
        self.interval_seconds = max(1, int(interval_seconds))
        self.tracker_interval_seconds = max(5, int(tracker_interval_seconds))
        scripts_dir = str(self.repo_root / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        if coordinator is None:
            import main_batch_coordinator as coordinator
        if tracker is None:
            import track_main_batch_second_round as tracker
        self.coordinator = coordinator
        self.tracker = tracker
        self.active_work = active_work or (lambda: [])
        self._stop = threading.Event()
        self._wake_event = threading.Event()
        self._thread = None
        self._owner_lock = None
        self._tracker_at = 0.0
        self._lock = threading.RLock()
        self._last_tick = None
        self._last_error = None
        self._last_result = None
        self._quiesce_path = self.manager.state_root / "main-batch-coordinator" / "console-quiesce.json"

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            lock_path = self.manager.state_root / "main-batch-coordinator" / "console-owner.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            import fcntl
            lock = lock_path.open("a+")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                raise RuntimeError("another console batch scheduler owns the lifecycle") from None
            self._owner_lock = lock
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="console-batch-scheduler", daemon=False)
            self._thread.start()
            return True

    def stop(self, timeout=180):
        self._stop.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0, timeout))
            if thread.is_alive():
                raise RuntimeError("console batch scheduler is draining an active safe-point operation")
        self._thread = None
        if self._owner_lock is not None:
            try:
                import fcntl
                fcntl.flock(self._owner_lock, fcntl.LOCK_UN)
            finally:
                self._owner_lock.close()
                self._owner_lock = None

    def status(self):
        with self._lock:
            return {"running": bool(self._thread and self._thread.is_alive()),
                    "last_tick": self._last_tick, "last_result": self._last_result,
                    "last_error": self._last_error}

    def wake(self):
        self._wake_event.set()

    def _run(self):
        while not self._stop.is_set():
            self._wake_event.clear()
            try:
                result = self.tick_once()
                with self._lock:
                    self._last_tick = time.time()
                    self._last_result = result
                    self._last_error = None
            except Exception as exc:  # persistent service retries transient read/API errors
                with self._lock:
                    self._last_tick = time.time()
                    self._last_error = f"{type(exc).__name__}: {exc}"[:500]
            self._wake_event.wait(self.interval_seconds)

    def _next_namespace(self):
        rows = [row for row in self.manager.listing()["batches"] if row.get("kind") != "native"]
        by_namespace = {}
        for row in rows:
            by_namespace.setdefault(row["namespace"], []).append(row)
        main_rows = by_namespace.get("main", [])
        if main_rows and not all(row.get("dispatch_terminal", row["state"] in ("completed", "cancelled", "halted"))
                                 for row in main_rows):
            return next(row for row in main_rows if not row.get(
                "dispatch_terminal", row["state"] in ("completed", "cancelled", "halted")))
        for namespace in sorted((name for name in by_namespace if name != "main"),
                                key=lambda name: int(name.split("-")[2])):
            items = by_namespace[namespace]
            if not all(row.get("dispatch_terminal", row["state"] in ("completed", "cancelled", "halted"))
                       for row in items):
                return next(row for row in items if not row.get(
                    "dispatch_terminal", row["state"] in ("completed", "cancelled", "halted")))
        return None

    def tick_once(self):
        row = self._next_namespace()
        result = {"batch": None, "coordinator": {"state": "no_pending_batches"}}
        if row is not None:
            result["batch"] = row["id"]
            with self.admission_gate.work_lease(f"batch-tick:{row['id']}"):
                result["coordinator"] = self.coordinator.managed_tick(
                    row["namespace"], row["manifest_path"],
                    expected_sha256=row["manifest_sha256"], poll_seconds=self.interval_seconds)
        reconcile_native = getattr(self.manager, "reconcile_native_cancel", None)
        native_cancel = reconcile_native() if reconcile_native else None
        if native_cancel is not None:
            result["native_cancel"] = native_cancel
        now_mono = time.monotonic()
        if now_mono - self._tracker_at >= self.tracker_interval_seconds:
            result["trackers"] = self._track_rounds()
            self._tracker_at = now_mono
        return result

    def quiesce(self, request):
        """Pause plan intake after admission drains; let running items finish."""
        token = request.get("token")
        if not isinstance(token, str) or len(token) < 16:
            raise ValueError("invalid quiesce token")
        existing = self.manager._read(self._quiesce_path, {})
        if existing and existing.get("token") != token and not existing.get("released_at"):
            raise RuntimeError("another service stop owns the recorded quiesce")
        plan = self.manager.native_plan()
        owned_pause = False
        plan_id = plan.get("id") if isinstance(plan, dict) else None
        if plan and plan.get("state") == "running":
            self.manager.native_action("pause", plan_id)
            owned_pause = True
        record = {"schema": "fx-console-batch-quiesce-v1", "token": token,
                  "requested_at": time.time(), "plan_id": plan_id,
                  "paused_by_quiesce": owned_pause, "prior_state": (plan or {}).get("state")}
        self._write_quiesce(record)
        deadline = time.monotonic() + max(0.0, float(request.get("timeout_seconds", 30)))
        while True:
            plan = self.manager.native_plan()
            plan_running = bool(plan and plan.get("state") == "running")
            other_work = list(self.active_work() or [])
            active_count = _native_items_in_flight(plan, other_work)
            if not plan_running and active_count == 0 and not other_work:
                record["drained_at"] = time.time()
                self._write_quiesce(record)
                return {"drained": True, "plan_id": plan_id,
                        "paused_by_quiesce": owned_pause, "active": []}
            if time.monotonic() >= deadline:
                record["last_active"] = {"plan_running": plan_running,
                    "native_items_running": active_count, "other_work": other_work}
                self._write_quiesce(record)
                raise RuntimeError("active native items/jobs are still draining; no work was terminated")
            time.sleep(0.2)

    def release_quiesce(self, request):
        token = request.get("token")
        record = self.manager._read(self._quiesce_path, {})
        if not record or record.get("token") != token:
            raise RuntimeError("quiesce token does not own the saved batch pause")
        resumed = False
        if record.get("paused_by_quiesce") and record.get("plan_id"):
            plan = self.manager.native_plan()
            state_dir = self.manager.state_root / "main-batch-coordinator"
            global_pause = (state_dir / "PAUSE").exists()
            if (plan and plan.get("id") == record["plan_id"] and plan.get("state") == "paused"
                    and not global_pause):
                quota = self.manager.quota_reader()
                guards = self.manager.guard_reader()
                if (quota and float(quota.get("remaining_percent", -1)) >= 25
                        and guards.get("model_ok") is True and not guards.get("development_busy")):
                    self.manager.native_action("resume", record["plan_id"])
                    resumed = True
        record["released_at"] = time.time()
        record["release_resumed_plan"] = resumed
        self._write_quiesce(record)
        return {"released": True, "resumed_owned_plan": resumed,
                "plan_id": record.get("plan_id")}

    def _write_quiesce(self, record):
        self._quiesce_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._quiesce_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._quiesce_path)

    def _track_rounds(self):
        tracked = []
        rows = self.manager._manifest_rows()
        for namespace, manifest_path, manifest, state_dir, reports_dir in rows:
            if not list(reports_dir.glob("batch-*.json")):
                continue
            import fcntl
            state_dir.mkdir(parents=True, exist_ok=True)
            lock = (state_dir / "second-round-tracker.lock").open("a+")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                tracked.append({"namespace": namespace, "state": "owned_elsewhere"})
                continue
            try:
                # Configure the shared legacy modules in this one scheduler
                # thread; run_tracker(follow=False) is one bounded iteration.
                self.coordinator.configure_namespace(namespace, manifest_path if namespace != "main" else None)
                self.tracker.REPORTS = reports_dir
                self.tracker.STATE_DIR = state_dir
                self.tracker.PAUSE_FILE = state_dir / "PAUSE"
                self.tracker.LOCK_FILE = state_dir / "second-round-tracker.lock"
                with self.admission_gate.work_lease(f"second-round:{namespace}"):
                    self.tracker.run_tracker(reports_dir=reports_dir, follow=False)
                tracked.append({"namespace": namespace, "state": "checked"})
            except Exception as exc:
                tracked.append({"namespace": namespace, "state": "error",
                                "error": f"{type(exc).__name__}: {exc}"[:400]})
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
        return tracked
