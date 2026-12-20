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
import datetime
import contextlib
from pathlib import Path

from .._atomic import exclusive_file_lock, replacement_path

MAIN_MANIFEST = "main-batch-manifest-2026-11-20.json"
CONTROL_MAX_AGE_SECONDS = 24 * 60 * 60
FOREIGN_LEDGER_WRITE = "四本保護賬本被非影子服務改動"
FIRST_ROUND_HOLD = "派工/來源完整性尚未核實"
_CHECKPOINT_WRITER = threading.local()


@contextlib.contextmanager
def checkpoint_lock(path):
    """Short namespace lock. An operator edit calls save_checkpoint while already holding it."""
    key = (os.getpid(), path)
    previous = getattr(_CHECKPOINT_WRITER, "key", None)
    if previous == key:
        yield
        return
    with exclusive_file_lock(path.with_suffix(".lock")):
        _CHECKPOINT_WRITER.key = key
        try:
            yield
        finally:
            _CHECKPOINT_WRITER.key = previous


def write_checkpoint_file(path, value):
    """Publish the caller's locked checkpoint, including the trailing newline used by the CLI."""
    with replacement_path(path) as tmp:
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())


@contextlib.contextmanager
def batch_control_lock(repo_root, *, wait=True):
    """Serialize control decisions across the console and coordinator processes."""
    import fcntl
    fd = os.open(str(repo_root), os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("批次控制忙碌，請稍後再覆核") from None
        yield
    finally:
        os.close(fd)


def legacy_stop_keys(report):
    """Select original held legacy freezes; other stop reasons retain their own disposition."""
    keys = []
    items = report.get("items")
    screen = report.get("screen")
    if not isinstance(items, list) or not isinstance(screen, dict):
        return keys
    for item in items:
        if not isinstance(item, dict) or item.get("status") != "done":
            continue
        row = screen.get(item.get("key"))
        freeze = item.get("freeze_evidence")
        if (isinstance(row, dict) and row.get("state") == "held"
                and row.get("category") in ("source_integrity_mismatch", "classification_missing", "legacy_review_pending")
                and row.get("code") == item.get("code") and isinstance(freeze, dict)
                and freeze.get("screen_v2") is None):
            keys.append(item["key"])
    return keys


def operator_manages_batch_quota(directory, batch_sha256):
    """An operator decision applies only to this immutable first-round cohort."""
    marker = Path(directory) / "manual-quota.json"
    try:
        decision = json.loads(marker.read_bytes())
    except (OSError, ValueError):
        return False
    return bool(batch_sha256 and isinstance(decision, dict)
                and decision.get("batch_sha256") == batch_sha256
                and decision.get("policy") == "operator_managed")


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
        return BatchOperations._read_checked(path, default)[0]

    @staticmethod
    def _read_checked(path, default):
        try:
            if path.is_symlink():
                raise ValueError("state file is a symlink")
            return json.loads(path.read_text(encoding="utf-8")), False
        except FileNotFoundError:
            return default, False
        except (OSError, ValueError, UnicodeError):
            return default, True

    @classmethod
    def _batch_allows_idle_screen(cls, directory, checkpoint, active):
        number, digest = active.get("number"), active.get("batch_sha256")
        if checkpoint.get("halted") or type(number) is not int or not re.fullmatch("[0-9a-f]{64}", digest or ""):
            return False
        controls = directory / "cohorts" / f"batch-{number:03d}" / "first-round"
        if any((p / flag).exists() for p in (directory, controls) for flag in ("PAUSE", "CANCEL")):
            return False
        docs = directory.parent.parent / "docs"
        namespace = directory.name.removesuffix("-coordinator")
        manifest_digest = checkpoint.get("manifest_sha256")
        if not isinstance(manifest_digest, str):
            return False
        if namespace == "main-batch":
            path = docs / MAIN_MANIFEST
        elif re.fullmatch(r"cot-main-\d{3}-[0-9a-f]{12}", namespace):
            seq = namespace.split("-")[2]
            path = docs / f"cot-main-batch-{seq}-{manifest_digest[:12]}.json"
        else:
            return False
        manifest = cls._read(path, {})
        if (not manifest or _canonical_sha(manifest) != manifest_digest
                or (namespace != "main-batch" and manifest.get("coordinator_namespace") != namespace)):
            return False
        batch = next((b for b in manifest.get("batches", []) if b.get("number") == number), {})
        return (batch.get("sha256") == digest and active.get("keys") == batch.get("keys")
                and active.get("origin_family_ids") == batch.get("family_ids")
                and active.get("fingerprints") == {k: v["fingerprint"] for k, v in batch.get("idea_snapshots", {}).items()})

    @classmethod
    def active_screen_batches(cls, state_root: Path):
        for path in state_root.glob("*-coordinator/checkpoint.json"):
            cp, fault = cls._read_checked(path, {})
            if fault or not isinstance(cp, dict):
                raise ValueError("無法核對批次的篩選範圍")
            active = cp.get("active_batch") or {}
            if not isinstance(active, dict):
                raise ValueError("無法核對批次的篩選範圍")
            if active:
                yield path.parent, cp, active

    @classmethod
    def _halted_screen_members(cls, state_root):
        # At a terminal first-round stop the coordinator has already cleared active_batch.
        # A later ordinary screen of an original held version must still be scored with its batch.
        directory = state_root / "main-batch-coordinator"
        cp, fault = cls._read_checked(directory / "checkpoint.json", {})
        if fault or not isinstance(cp, dict):
            raise ValueError("無法核對主批停點")
        halt = cp.get("halted")
        if not isinstance(halt, dict) or halt.get("reason") != FIRST_ROUND_HOLD:
            return {}
        number = halt.get("batch")
        if type(number) is not int or number != cp.get("next_batch") or cp.get("active_batch"):
            raise ValueError("原批次停點與當前批次不符")
        path = state_root.parent / "reports/main-batches-20261120" / f"batch-{number:02d}.json"
        manifest = cls._read(state_root.parent / "docs" / MAIN_MANIFEST, {})
        report = cls._read(path, {})
        if (Path(halt.get("report") or "") != path or not manifest or not report
                or _canonical_sha(manifest) != cp.get("manifest_sha256")
                or report.get("manifest_sha256") != cp["manifest_sha256"]):
            raise ValueError("無法核對原批次停點所屬清單")
        batch = next((b for b in manifest["batches"] if b.get("number") == number), {})
        if (not batch or batch.get("sha256") != report.get("batch_sha256")
                or report.get("batch") != number or report.get("keys") != batch.get("keys")):
            raise ValueError("無法核對原批次停點的鍵集")
        controls = directory / "cohorts" / f"batch-{number:03d}" / "first-round"
        ready = not any((p / marker).exists() for p in (directory, controls) for marker in ("CANCEL", "PAUSE"))
        held = set(legacy_stop_keys(report))
        members = {}
        for item in report.get("items", []):
            key = item["key"]
            if key not in held:
                continue
            code = item["code"]
            if not isinstance(code, str) or not re.fullmatch("[a-z][a-z0-9_]{0,47}", code):
                raise ValueError("停點項目的策略代號不符")
            if key not in batch["family_ids"] or key not in batch["idea_snapshots"]:
                raise ValueError("停點項目不屬於登記批次")
            identity = {k: item["freeze_evidence"].get(k) for k in ("version", "sheet_sha256", "code_sha256")}
            current = (cls._read(state_root.parent / "strategies" / code / "凍結.json", {}) or {}).get("current") or {}
            if not all(value and current.get(k) == value for k, value in identity.items()):
                continue
            members[code] = {"batch": batch["sha256"], "plan": report.get("plan_id"), "key": key,
                             "family": batch["family_ids"][key], "fingerprint": batch["idea_snapshots"][key]["fingerprint"],
                             "ready": ready, "review_freeze": identity,
                             **({"paused": True} if any((p / "PAUSE").exists() for p in (directory, controls)) else {})}
        return members

    @classmethod
    def _halted_report_codes(cls, state_root):
        """Best-effort codes of a halted main batch whose stop could not be verified."""
        cp = cls._read(state_root / "main-batch-coordinator" / "checkpoint.json", {})
        halt = cp.get("halted") if isinstance(cp, dict) else None
        if not isinstance(halt, dict) or type(halt.get("batch")) is not int:
            return set()
        path = state_root.parent / "reports/main-batches-20261120" / f"batch-{halt['batch']:02d}.json"
        report = cls._read(path, {})
        items = report.get("items") if isinstance(report, dict) else None
        return {item["code"] for item in items or [] if isinstance(item, dict) and isinstance(item.get("code"), str)}

    @classmethod
    def screen_members(cls, state_root: Path) -> dict:
        """Bind native plan items to the registered batch that will adjudicate their results.

        A batch whose checkpoint, stop report or plan binding cannot be verified only
        reserves its own (or, when unknown, all plan-generated) codes as unconfirmed
        members; it does not halt screening for unrelated strategies.
        """
        from ..screen import batch_state
        archived = batch_state.archived_cancelled_members(state_root)
        members = {code: {"cancelled_versions": versions, "archived": True}
                   for code, versions in archived.items()}
        unverified, reserved = [], set()
        try:
            halted = cls._halted_screen_members(state_root)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            halted = {}
            unverified.append(f"main-halt: {exc}")
            try:
                reserved |= cls._halted_report_codes(state_root)
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                pass
        for code, member in halted.items():
            members[code] = {**members.get(code, {}), **member}
            members[code].pop("archived", None)
        plans, keys, ambiguous = {}, set(), set()
        for path in sorted(state_root.glob("*-coordinator/checkpoint.json")):
            cp, fault = cls._read_checked(path, {})
            active = cp.get("active_batch") if isinstance(cp, dict) and not fault else None
            if fault or not isinstance(cp, dict) or not isinstance(active or {}, dict):
                unverified.append(f"{path.parent.name}: checkpoint unreadable")
                continue
            if not active:
                continue
            keys.update(active.get("keys") or [])
            plan_id = active.get("plan_id")
            if not plan_id:
                continue
            if plan_id in plans or plan_id in ambiguous:
                # Two batches claim one plan: neither may adjudicate its items.
                plans.pop(plan_id, None)
                ambiguous.add(plan_id)
                continue
            directory = path.parent
            try:
                cancelled = batch_state.cancellation_requested(state_root, active.get("batch_sha256"))
                number = active.get("number")
                paused = (directory / "PAUSE").exists() or (type(number) is int and
                    (directory / "cohorts" / f"batch-{number:03d}" / "first-round" / "PAUSE").exists())
                plans[plan_id] = active, cls._batch_allows_idle_screen(directory, cp, active), cancelled, paused
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                unverified.append(f"{directory.name}: {exc}")
                ambiguous.add(plan_id)
        if not plans and not keys and not unverified and not ambiguous:
            return members
        book, fault = cls._read_checked(state_root / "inbox" / "轉換計劃.json", {})
        if fault or not isinstance(book, dict):
            raise ValueError("無法核對批次的策略清單")
        for plan in [*(book.get("history") or []), book.get("active")]:
            if not plan:
                continue
            owner = plans.get(plan.get("id"))
            for item in plan.get("items", []):
                code, key = item.get("code"), item.get("key")
                if not code:
                    continue
                # Unconfirmed ownership reserves the code: a batch whose state could not be
                # verified keeps its own items (or, unknowable, every generated item) waiting.
                if owner is None and not (key in keys or plan.get("id") in ambiguous or unverified):
                    continue
                members.setdefault(code, None)
                if owner is None:
                    continue
                active, can_start, cancelled, paused = owner
                members[code] = {"batch": active.get("batch_sha256"), "plan": plan["id"], "key": key,
                    "family": (active.get("origin_family_ids") or {}).get(key),
                    "fingerprint": (active.get("fingerprints") or {}).get(key),
                    **({"cancelled": True} if cancelled or plan.get("state") == "cancelled" else {}),
                    **({"paused": True} if paused else {}),
                    "ready": not cancelled and can_start and item.get("status") == "done"
                             and plan.get("state") in ("running", "done", "failed", "waiting", "skipped")}
        for code in reserved:
            if code not in halted:
                members.setdefault(code, None)
        return members

    @classmethod
    def pending_screen_codes(cls, state_root: Path) -> set[str]:
        return set(cls.screen_members(state_root))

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

    def _native_terminal_snapshot(self, plan_id):
        path = self.state_root / "inbox" / "轉換計劃.json"
        data, fault = self._read_checked(path, {})
        if fault or not isinstance(data, dict) or not isinstance(data.get("history"), list):
            return None
        return next((item for item in data["history"]
                     if isinstance(item, dict) and item.get("id") == plan_id
                     and item.get("state") == "cancelled"), None)

    def listing(self):
        batches = []
        registered_plan_ids = set()
        try:
            native_snapshot = self._native_plan_snapshot()
        except Exception:
            native_snapshot = None
        if not isinstance(native_snapshot, dict):
            native_snapshot = None
        sampled_now = self.clock()
        report_cache = {}
        for namespace, manifest_path, manifest, state_dir, reports_dir in self._manifest_rows():
            cp, cp_fault = self._read_checked(state_dir / "checkpoint.json", {})
            if not isinstance(cp, dict):
                cp, cp_fault = {}, True
            if cp.get("manifest_sha256") not in (None, manifest["manifest_sha256"]):
                cp_fault = True
            active = cp.get("active_batch")
            if active is None:
                active = {}
            elif not isinstance(active, dict):
                active, cp_fault = {}, True
            if active.get("plan_id"):
                registered_plan_ids.add(active["plan_id"])
            control, control_fault = self._read_checked(state_dir / "control.json", {"session_generation": 0})
            if not isinstance(control, dict):
                control, control_fault = {"session_generation": 0}, True
            if not isinstance(control.get("receipts", {}), dict): control_fault = True
            paused = (state_dir / "PAUSE").exists()
            cancel_requested = (state_dir / "CANCEL").exists()
            completed = cp.get("completed") or {}
            if not isinstance(completed, dict):
                completed, cp_fault = {}, True
            total_keys = sum(len(b.get("keys") or []) for b in manifest.get("batches") or [])
            completed_items = 0
            for batch in manifest.get("batches") or []:
                report_path = reports_dir / f"batch-{int(batch['number']):02d}.json"
                if str(report_path) not in report_cache:
                    report_cache[str(report_path)] = self._read_checked(report_path, {})
                report, _report_fault = report_cache[str(report_path)]
                screen = report.get("screen", {}) if isinstance(report, dict) else None
                if isinstance(screen, dict) and report.get("manifest_sha256") == manifest.get("manifest_sha256"):
                    completed_items += len(screen)
            active_plan = native_snapshot if active.get("plan_id") and native_snapshot and native_snapshot.get("id") == active.get("plan_id") else None
            cancelled_batches = cp.get("cancelled_batches", {})
            if not isinstance(cancelled_batches, (dict, list)):
                cancelled_batches, cp_fault = {}, True
            for batch in manifest.get("batches") or []:
                number = int(batch["number"])
                control_dir = state_dir / "cohorts" / f"batch-{number:03d}"
                report_path = reports_dir / f"batch-{number:02d}.json"
                if str(report_path) not in report_cache:
                    report_cache[str(report_path)] = self._read_checked(report_path, {})
                report, report_fault = report_cache[str(report_path)]
                if not isinstance(report, dict):
                    report, report_fault = {}, True
                elif report and report.get("manifest_sha256") != manifest["manifest_sha256"]:
                    report_fault = True
                screen = report.get("screen", {})
                if not isinstance(screen, dict):
                    screen, report_fault = {}, True
                r2_candidates = {key for key, outcome in screen.items()
                    if isinstance(outcome, dict) and outcome.get("category") == "first_round_pass"
                    and outcome.get("first_round_passed") is True}
                r2_tracking = report.get("second_round_tracking", {})
                if not isinstance(r2_tracking, dict) or any(not isinstance(item, dict) for item in r2_tracking.values()):
                    r2_tracking, report_fault = {}, True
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
                control, round_control_fault = self._read_checked(round_dir / "control.json", {"session_generation": 0})
                if not isinstance(control, dict):
                    control, round_control_fault = {"session_generation": 0}, True
                if not isinstance(control.get("receipts", {}), dict) or not isinstance(control.get("session_generation", 0), int):
                    round_control_fault = True
                    control = {"session_generation": 0}
                cohort_paused = (round_dir / "PAUSE").exists()
                cancel_requested = (round_dir / "CANCEL").exists()
                halted = cp.get("halted") or {}
                if not isinstance(halted, dict): halted = {}
                if halted.get("batch") == number:
                    state = "halted"
                elif str(number) in cancelled_batches or (round_name == "second" and r2_cancelled):
                    state = "cancelled"
                elif done and not (round_name == "second" and not r2_terminal):
                    state = "completed"
                elif cancel_requested:
                    state = "cancelling"
                elif cohort_paused or (paused and is_active):
                    state = "paused"
                elif is_active:
                    state = (active_plan or {}).get("state") or active.get("state") or "running"
                elif done:
                    state = "second_round_tracking"
                else:
                    state = "queued"
                number_done = (len(batch.get("keys") or []) if done else
                               len(screen))
                if is_active:
                    plan_counts = (active_plan or {}).get("counts") or {}
                    if isinstance(plan_counts, dict):
                        number_done = (int(plan_counts["completed"]) if "completed" in plan_counts else sum(
                            int(plan_counts.get(k, 0) or 0) for k in ("done", "skipped", "failed", "cancelled", "waiting")))
                try: control_revision = int(control.get("session_generation", 0))
                except (ValueError, TypeError, OverflowError):
                    control_revision, round_control_fault = 0, True
                identity = {"id": f"{namespace}:{number:03d}", "manifest": manifest["manifest_sha256"],
                            "batch": number, "plan": active.get("plan_id") if is_active else None,
                            "state": state, "round": round_name, "revision": control_revision}
                row_id = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()[:20]
                batch_count = len(manifest.get("batches") or [])
                updated_at = ((report.get("second_round_tracking_updated_at") if round_name == "second" else None)
                              or cp.get("updated_at") or active.get("started_at")
                              or self._latest_plan_timestamp(active_plan, now=sampled_now)
                              or control.get("requested_at"))
                if updated_at is None and (cohort_paused or cancel_requested):
                    try: updated_at = max((round_dir / name).stat().st_mtime for name in ("PAUSE", "CANCEL") if (round_dir / name).exists())
                    except (OSError, ValueError): pass
                stale, age_seconds, freshness = self._freshness(updated_at, queued=(state == "queued" and not is_active), now=sampled_now)
                legacy_paused = paused and is_active
                phase = active.get("phase", "first_round") if is_active else "second_round" if r2 else "first_round"
                latest_receipt = self._latest_receipt(control)
                other_round_name = "first-round" if round_name == "second" else "second-round"
                other_control, other_control_fault = self._read_checked(control_dir / other_round_name / "control.json", {})
                if not isinstance(other_control, dict):
                    other_control, other_control_fault = {}, True
                other_receipt = self._latest_receipt(other_control)
                if latest_receipt is None and other_receipt and other_receipt.get("state") in ("pending", "partial"):
                    latest_receipt = other_receipt
                data_fault = cp_fault or control_fault or round_control_fault or other_control_fault or report_fault
                if data_fault:
                    stale, freshness = True, "fault"
                pending_receipt = bool(latest_receipt and latest_receipt.get("state") in ("pending", "partial")
                    and latest_receipt.get("round") == round_name
                    and latest_receipt.get("session_generation") == control_revision
                    and latest_receipt.get("plan_id") == (active.get("plan_id") if is_active else None))
                linked_available = ((self.native_control_available and active_plan is not None)
                                    if is_active and active.get("plan_id") else True)
                version_basis = {**identity, "phase": phase, "cohort_paused": cohort_paused,
                    "namespace_paused": paused, "cancel_requested": cancel_requested,
                    "native_state": (active_plan or {}).get("state"), "native_id": active.get("plan_id") if is_active else None,
                    "native_counts": (active_plan or {}).get("counts"),
                    "pause_reason": active.get("paused_reason") or (active_plan or {}).get("paused_reason"),
                    "source_updated_at": self._normalize_timestamp(updated_at, now=sampled_now),
                    "linked_available": linked_available, "stale": stale, "data_fault": data_fault,
                    "receipt": None if latest_receipt is None else {k: latest_receipt.get(k) for k in
                        ("request_id", "state", "completed_steps", "pending_steps", "failed_step")}}
                version = self._version(version_basis)
                terminal = state in ("completed", "cancelled", "halted")
                available_actions = self._available_actions(state, cancel_requested, stale, terminal, linked_available)
                if pending_receipt or data_fault:
                    available_actions = []
                if latest_receipt is not None:
                    latest_receipt["retry_eligible"] = bool(pending_receipt and not stale and not terminal and linked_available)
                batches.append({"id": identity["id"], "kind": "main" if namespace == "main" else "cot",
                    "namespace": namespace, "manifest_sha256": manifest["manifest_sha256"],
                    "manifest_path": str(manifest_path), "batch_number": number, "batch_sha256": batch.get("sha256"),
                    "batch_count": batch_count, "state": state, "phase": phase,
                    "round": round_name,
                    "completed": number_done, "total": len(batch.get("keys") or []),
                    "namespace_completed": completed_items, "namespace_total": total_keys,
                    "dispatch_terminal": done or str(number) in cancelled_batches,
                    "second_round": {"eligible": len(r2_candidates), "tracked": len(r2_tracking),
                                     "terminal": r2_terminal, "state_counts": r2_states,
                                     "state": ("not_applicable" if not r2_candidates else
                                               "cancelled" if r2_cancelled else
                                               "complete" if r2_terminal else "tracking")},
                    "updated_at": self._normalize_timestamp(updated_at), "version": version, "stale": stale,
                    "freshness": freshness, "age_seconds": age_seconds,
                    "freshness_threshold_seconds": CONTROL_MAX_AGE_SECONDS,
                    "available_actions": available_actions,
                    "ledger_review_available": namespace == "main" and state == "halted"
                        and halted.get("reason") == FOREIGN_LEDGER_WRITE and not cp_fault and not report_fault,
                    "first_round_review_available": namespace == "main" and state == "halted"
                        and halted.get("reason") == FIRST_ROUND_HOLD and not data_fault
                        and bool(legacy_stop_keys(report) or report.get("first_round_halt_review")),
                    "first_round_review_id": (completed.get(str(number), {}).get("first_round_halt_review") or {}).get("review_id")
                        if isinstance(completed.get(str(number)), dict) else None,
                    "control_reason": self._control_reason(state, stale, terminal, available_actions),
                    "error_summary": halted.get("reason") if state == "halted" else None,
                    "pause_reason": (halted.get("reason") if state == "halted" else
                                     active.get("paused_reason") or (active_plan or {}).get("paused_reason") or (active_plan or {}).get("pause_reason")
                                     or control.get("pause_reason") or control.get("reason")),
                    "active": ({"plan_id": active.get("plan_id"), "state": (active_plan or {}).get("state"),
                                "completed": (active_plan or {}).get("counts")} if is_active else None),
                    "native_plan": ({"id": active.get("plan_id"), "state": (active_plan or {}).get("state")}
                                    if is_active else {"id": None, "state": None}),
                    "control": {"pause_requested": cohort_paused or (paused and is_active),
                                "cancel_requested": cancel_requested,
                                "terminal": state in ("completed", "cancelled", "halted"),
                                "resume_allowed": (cohort_paused or (paused and is_active)) and not cancel_requested,
                                "available": linked_available},
                    "session_generation": control_revision, "row_id": row_id,
                    "control_receipt": latest_receipt,
                    "report_paths": ([str(reports_dir / f"batch-{number:02d}.json"),
                                      str(reports_dir / f"batch-{number:02d}.md")] if report else [])})
        native = native_snapshot
        if (isinstance(native, dict) and native.get("id")
                and native.get("state") in ("running", "paused")
                and native["id"] not in registered_plan_ids):
            plan_id = native["id"]
            native_dir = self._native_control_dir(plan_id)
            control, native_control_fault = self._read_checked(native_dir / "control.json", {"session_generation": 0})
            if (not isinstance(control, dict) or not isinstance(control.get("receipts", {}), dict)
                    or not isinstance(control.get("session_generation", 0), int)):
                control, native_control_fault = {"session_generation": 0}, True
            cancel_requested = (native_dir / "CANCEL").exists()
            pause_requested = (native_dir / "PAUSE").exists()
            plan_counts = native.get("counts") or {}
            total = int(native.get("total", sum(int(x or 0) for x in plan_counts.values())))
            completed_count = sum(int(v or 0) for k, v in plan_counts.items()
                                  if k not in ("pending", "running"))
            state = "cancelling" if cancel_requested else native["state"]
            identity = {"id": f"native:{plan_id}", "plan": plan_id, "state": state,
                        "revision": int(control.get("session_generation", 0))}
            row_id = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()[:20]
            timestamps = [native.get("updated_at"), native.get("created")]
            for item in native.get("items") or []:
                if isinstance(item, dict):
                    timestamps.extend(item.get(key) for key in ("started", "finished", "added", "created"))
            valid_timestamps = [(self._freshness(value, now=sampled_now)[1], value)
                                for value in timestamps if value not in (None, "")]
            valid_timestamps = [(age, value) for age, value in valid_timestamps if age is not None]
            updated_at = min(valid_timestamps, key=lambda pair: pair[0])[1] if valid_timestamps else None
            stale, age_seconds, freshness = self._freshness(updated_at, now=sampled_now)
            if native_control_fault:
                stale, freshness = True, "fault"
            terminal = False
            receipt = self._latest_receipt(control)
            available_actions = self._available_actions(state, cancel_requested, stale, terminal, self.native_control_available)
            pending_receipt = bool(receipt and receipt.get("state") in ("pending", "partial")
                and receipt.get("batch_id") == f"native:{plan_id}" and receipt.get("round") == "native"
                and receipt.get("plan_id") == plan_id and receipt.get("session_generation") == identity["revision"])
            if pending_receipt:
                available_actions = []
            if native_control_fault:
                available_actions = []
            if receipt is not None:
                receipt["retry_eligible"] = bool(pending_receipt and not stale and not terminal and self.native_control_available)
            native_version_basis = {**identity, "pause_requested": pause_requested,
                "cancel_requested": cancel_requested, "native_state": native.get("state"),
                "native_counts": native.get("counts"),
                "available": self.native_control_available,
                "receipt": None if receipt is None else {k: receipt.get(k) for k in
                    ("request_id", "state", "completed_steps", "pending_steps", "failed_step")}}
            batches.append({"id": identity["id"], "kind": "native", "namespace": "native",
                "manifest_sha256": None, "manifest_path": None, "batch_number": 0,
                "batch_count": 1, "state": state, "phase": "generation", "round": "native",
                "completed": completed_count, "total": total, "namespace_completed": completed_count,
                "namespace_total": total, "updated_at": self._normalize_timestamp(updated_at), "version": self._version(native_version_basis),
                "stale": stale, "freshness": freshness, "age_seconds": age_seconds,
                "freshness_threshold_seconds": CONTROL_MAX_AGE_SECONDS,
                "available_actions": available_actions,
                "control_reason": ("原生控制收條資料損壞，請重新整理" if native_control_fault else
                                   self._control_reason(state, stale, terminal, available_actions)),
                "error_summary": native.get("last_error"),
                "active": {"plan_id": plan_id, "state": native["state"], "completed": plan_counts},
                "native_plan": {"id": plan_id, "state": native["state"]},
                "control": {"pause_requested": pause_requested,
                    "cancel_requested": cancel_requested, "terminal": False,
                    "resume_allowed": (native_dir / "PAUSE").exists() and not cancel_requested,
                    "available": self.native_control_available},
                "session_generation": identity["revision"], "row_id": row_id,
                "control_receipt": receipt,
                "report_paths": []})
        return {"batches": batches}

    def _freshness(self, value, *, queued=False, now=None):
        if value in (None, ""):
            return (not queued, None, "unknown" if not queued else "fresh")
        try:
            if isinstance(value, bool):
                raise ValueError("boolean timestamp")
            if isinstance(value, (int, float)):
                stamp = float(value)
            else:
                parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.timezone.utc)
                stamp = parsed.timestamp()
            now = self.clock() if now is None else now
            if not (stamp == stamp and abs(stamp) != float("inf")):
                raise ValueError("invalid timestamp")
            stamp = min(stamp, now)
            age = max(0.0, now - stamp)
            return age > CONTROL_MAX_AGE_SECONDS, age, "stale" if age > CONTROL_MAX_AGE_SECONDS else "fresh"
        except (TypeError, ValueError, OverflowError):
            return True, None, "fault"

    @staticmethod
    def _normalize_timestamp(value, *, now=None):
        if isinstance(value, bool) or value in (None, ""):
            return None
        try:
            if isinstance(value, (int, float)):
                stamp = float(value)
                if not (stamp == stamp and abs(stamp) != float("inf")):
                    return None
                parsed = datetime.datetime.fromtimestamp(stamp, tz=datetime.timezone.utc)
            else:
                parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.timezone.utc)
                parsed = parsed.astimezone(datetime.timezone.utc)
            if now is not None and parsed.timestamp() > now:
                parsed = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
            return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def _latest_plan_timestamp(self, plan, *, now):
        if not isinstance(plan, dict):
            return None
        values = [plan.get(key) for key in ("updated_at", "created", "started", "finished")]
        for item in plan.get("items") or []:
            if isinstance(item, dict):
                values.extend(item.get(key) for key in ("started", "finished", "added", "created"))
        ages = [(self._freshness(value, now=now)[1], value) for value in values if value not in (None, "")]
        ages = [(age, value) for age, value in ages if age is not None]
        return min(ages, key=lambda pair: pair[0])[1] if ages else None

    @staticmethod
    def _version(identity):
        return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _available_actions(state, cancelled, stale, terminal, available):
        if stale or terminal or not available or cancelled:
            return []
        if state in ("queued", "running", "active", "second_round_tracking"):
            return ["pause", "cancel"]
        if state == "paused":
            return ["resume", "cancel"]
        return []

    @staticmethod
    def _control_reason(state, stale, terminal, actions):
        if stale: return "批次資料超過 24 小時或缺少有效時間，請重新整理"
        if terminal: return "批次已進入終態"
        if not actions: return "目前狀態不允許控制"
        return "可執行：" + "、".join(actions)

    @staticmethod
    def _latest_receipt(control):
        receipt = control.get("receipt") if isinstance(control, dict) else None
        return dict(receipt) if isinstance(receipt, dict) else None

    def detail(self, batch_id):
        row = next((r for r in self.listing()["batches"] if r["id"] == batch_id), None)
        if row is None:
            raise ValueError("批次目前不可用，請刷新後重新選擇 (unknown batch id)")
        return row

    def control(self, batch_id, action, body, admission_context_factory=None):
        with self._directory_lock():
            return self._control_locked(batch_id, action, body, admission_context_factory)

    def review_first_round(self, batch_id, review_id=None):
        row = self.detail(batch_id)
        if review_id is not None and (not isinstance(review_id, str) or not re.fullmatch("[0-9a-f]{64}", review_id)):
            raise ValueError("請先覆核這個批次的首輪停點。")
        if not row.get("first_round_review_available") and not (
                row.get("first_round_review_id") and row["first_round_review_id"] == review_id):
            raise ValueError("這個批次的首輪停點已變更，請重新整理。")
        # The live scheduler changes coordinator namespace globals; keep its lock and paths isolated.
        args = [sys.executable, str(self.repo_root / "scripts/main_batch_coordinator.py"),
                "--first-round-review", str(row["batch_number"])]
        if review_id is not None:
            args += ["--review-id", review_id]
        try:
            process = subprocess.run(args, cwd=self.repo_root, capture_output=True, text=True, timeout=180)
            result = json.loads(process.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("無法取得這次覆核結果，請重新整理後再試。") from exc
        if result.get("state") not in ("ready", "blocked", "reconciled", "already_reconciled"):
            raise ValueError(result.get("reason") or "首輪停點無法核實")
        return result

    def review_ledgers(self, batch_id, review_id=None):
        batch = self.detail(batch_id)
        if not batch.get("ledger_review_available"):
            raise ValueError("批次狀態已變更，請重新整理。")
        # The scheduler shares mutable namespace paths in-process. Run this main-only
        # review in its own process under the same durable coordinator lock.
        args = [sys.executable, str(self.repo_root / "scripts/main_batch_coordinator.py"),
                "--reconcile-halt", "--review-batch", str(batch["batch_number"])]
        if review_id is not None:
            if not isinstance(review_id, str) or not re.fullmatch("[0-9a-f]{64}", review_id):
                raise ValueError("請先覆核這個批次的帳本。")
            args.extend(["--apply", "--review-id", review_id, "--manual-ruling", "操作者在系統管理面板確認本批次的帳本重建與已封存退回項目"])
        try:
            process = subprocess.run(args, cwd=self.repo_root, capture_output=True, text=True, timeout=120)
            result = json.loads(process.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("無法取得本次覆核結果，請刷新批次狀態。") from exc
        if result.get("state") not in ("rebuilt_dry_run", "reconciled"):
            reason = result.get("reason") or "、".join(result.get("problems") or []) or "批次狀態已變更。"
            raise ValueError(reason)
        if result.get("applied"):
            self.wake_callback()
        return {key: result[key] for key in ("batch", "state", "review_id", "pipelines", "released_keys", "archive", "archive_reason")}

    def _atomic_control_write(self, path, data):
        tmp = path.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)

    def _directory_lock(self):
        return batch_control_lock(self.repo_root)

    def _control_locked(self, batch_id, action, body, admission_context_factory=None):
        if action not in ("pause", "resume", "cancel"):
            raise ValueError("unsupported batch action")
        if (not isinstance(body, dict) or not isinstance(body.get("version"), str)
                or not isinstance(body.get("request_id"), str) or not body.get("request_id")):
            raise ValueError("缺少 version 或 request_id")
        request_id = str(body["request_id"])
        if len(request_id) > 160:
            raise ValueError("invalid request_id")
        snapshot = self.listing()
        initial = next((row for row in snapshot["batches"] if row.get("id") == batch_id), None)
        native_saved = None
        native_read_fault = False
        if batch_id.startswith("native:"):
            native_dir = self._native_control_dir(batch_id.removeprefix("native:"))
            native_saved, native_read_fault = self._read_checked(native_dir / "control.json", {"receipts": {}})
            if native_read_fault or not isinstance(native_saved, dict) or not isinstance(native_saved.get("receipts", {}), dict):
                raise ValueError("原生控制收條資料損壞")
            prior_native = (native_saved.get("receipts") or {}).get(request_id)
            if prior_native is not None:
                if (not isinstance(prior_native, dict) or prior_native.get("request_id") != request_id
                        or prior_native.get("batch_id") != batch_id
                        or prior_native.get("plan_id") != batch_id.removeprefix("native:")
                        or prior_native.get("round") != "native"
                        or prior_native.get("action") != action
                        or prior_native.get("requested_version") != body["version"]):
                    raise ValueError("request_id 已用於不同批次身分、版本或動作，request_id conflict")
                for field in ("session_generation", "row_id", "manifest_sha256", "batch_number", "round", "plan_id"):
                    if body.get(field) is not None and body[field] != prior_native.get(field):
                        raise ValueError("request identity mismatch")
                if prior_native.get("state") == "complete":
                    return {"ok": True, "message": "request already completed", "receipt": self._receipt_response(prior_native), "batch": None}
        # A durable archived status can authorize bookkeeping only when the plan
        # is no longer in the active listing.
        if initial is None and batch_id.startswith("native:") and prior_native is not None:
            pending = prior_native.get("pending_steps")
            completed = prior_native.get("completed_steps")
            generation = native_saved.get("session_generation", 0)
            prior_generation = prior_native.get("session_generation")
            target = prior_native.get("generation_target")
            if (action == "cancel" and prior_native.get("state") in ("pending", "partial")
                    and pending in (["save_generation"], ["native_pause", "save_generation"],
                                    ["native_cancel", "save_generation"])
                    and isinstance(completed, list) and "control_marker" in completed
                    and isinstance(generation, int) and not isinstance(generation, bool)
                    and isinstance(prior_generation, int) and not isinstance(prior_generation, bool)
                    and isinstance(target, int) and not isinstance(target, bool)
                    and generation == prior_generation and target == generation + 1):
                latest_plan = self._native_terminal_snapshot(batch_id.removeprefix("native:"))
                if (isinstance(latest_plan, dict)
                        and latest_plan.get("id") == batch_id.removeprefix("native:")
                        and latest_plan.get("state") == "cancelled"):
                    external_cancel = dict(prior_native)
                    external_steps = [step for step in pending if step.startswith("native_")]
                    external_cancel["completed_steps"] = list(completed)
                    for step in external_steps:
                        if step not in external_cancel["completed_steps"]:
                            external_cancel["completed_steps"].append(step)
                    external_cancel["pending_steps"] = [step for step in pending if step not in external_steps]
                    external_cancel["failed_step"] = None
                    external_cancel["state"] = "partial"
                    external_cancel["externally_completed_steps"] = [
                        *external_cancel.get("externally_completed_steps", []),
                        *external_steps]
                    native_saved["receipts"][request_id] = external_cancel
                    native_saved["receipt"] = external_cancel
                    with (admission_context_factory() if admission_context_factory else contextlib.nullcontext()):
                        return self._apply_control_steps(batch_id, action, native_dir / "control.json",
                                                         native_saved, external_cancel, row=None)
        if initial is None:
            raise ValueError("批次目前不可用，請刷新後重新選擇 (unknown batch id)")
        if not batch_id.startswith("native:") and initial.get("freshness") == "fault":
            raise ValueError("批次控制資料故障，請修復後重新整理")
        if batch_id.startswith("native:"):
            plan_id = batch_id.removeprefix("native:")
            control_dir = self._native_control_dir(plan_id)
        else:
            state_dir = self.state_root / ("main-batch-coordinator" if initial["namespace"] == "main"
                                          else f"{initial['namespace']}-coordinator")
            cohort_dir = state_dir / "cohorts" / f"batch-{initial['batch_number']:03d}"
            control_dir = cohort_dir / ("second-round" if initial["round"] == "second" else "first-round")
            other_round_dir = cohort_dir / ("first-round" if initial["round"] == "second" else "second-round")
            other_control_path = other_round_dir / "control.json"
        control_path = control_dir / "control.json"
        saved, read_fault = ((native_saved, native_read_fault) if batch_id.startswith("native:")
                             else self._read_checked(control_path, {"receipts": {}}))
        if read_fault or not isinstance(saved, dict) or not isinstance(saved.get("receipts", {}), dict):
            raise ValueError("控制收條資料損壞，批次已停用控制")
        saved_receipt = (saved.get("receipts") or {}).get(request_id)
        other_saved = self._read(other_control_path, {"receipts": {}}) if not batch_id.startswith("native:") else {}
        if not isinstance(other_saved, dict):
            raise ValueError("另一輪控制收條資料損壞，批次已停用控制")
        if not isinstance(other_saved.get("receipts", {}), dict):
            raise ValueError("另一輪控制收條資料損壞，批次已停用控制")
        other_receipt = (other_saved.get("receipts") or {}).get(request_id)
        if other_receipt:
            if other_receipt.get("requested_version") != body["version"] or other_receipt.get("action") != action:
                raise ValueError("request_id 已用於不同版本或動作，request_id conflict")
            if other_receipt.get("state") == "complete":
                return {"ok": True, "message": "此 request_id 已完成", "receipt": self._receipt_response(other_receipt), "batch": initial}
            raise ValueError("此部分控制已移至另一批次輪次，不能續做 (stale)")
        if saved_receipt and (saved_receipt.get("requested_version") != body["version"] or saved_receipt.get("action") != action):
            raise ValueError("request_id 已用於不同版本或動作，request_id conflict")
        retry_candidate = bool(saved_receipt and saved_receipt.get("state") in ("pending", "partial"))
        if saved_receipt and saved_receipt.get("state") == "complete":
            return {"ok": True, "message": "request already completed", "receipt": self._receipt_response(saved_receipt), "batch": initial}
        pending_other = next((r for rid, r in (saved.get("receipts") or {}).items()
            if rid != request_id and r.get("state") in ("pending", "partial")
            and r.get("batch_id") == initial["id"] and r.get("round") == initial["round"]
            and r.get("plan_id") == initial["native_plan"].get("id")
            and r.get("session_generation") == initial["session_generation"]), None)
        if pending_other:
            raise ValueError("有未完成的控制收條，請使用原 request_id/version 續做")
        if not initial["control"]["available"]:
            raise RuntimeError("批次目前唯讀或原生計畫無法核實；請在控制台啟動後操作")
        if initial["stale"]:
            raise ValueError("批次資料已過期，請重新整理後再選擇動作 (stale batch action)")
        if retry_candidate:
            latest = initial.get("control_receipt") or {}
            if latest.get("request_id") != request_id or latest.get("retry_eligible") is not True:
                raise ValueError("此控制收條目前不可續做；請刷新後重新選擇 (retry ineligible)")
            current_plan_id = (initial.get("native_plan") or {}).get("id")
            for field, current in (("batch_id", batch_id),
                                   ("manifest_sha256", initial.get("manifest_sha256")),
                                   ("batch_number", initial.get("batch_number")),
                                   ("round", initial.get("round")),
                                   ("plan_id", current_plan_id),
                                   ("session_generation", initial.get("session_generation"))):
                if saved_receipt.get(field) != current:
                    raise ValueError("部分控制已過期或批次輪次／原生計畫／版本世代已改變，請重新整理")
        if action == "resume" and (initial["control"].get("terminal") or initial["control"].get("cancel_requested")):
            raise ValueError("批次已進入終態或正在取消，無法續跑 (terminal/cancelled)")
        if initial["control"].get("terminal"):
            raise ValueError("批次已進入終態，無法執行控制操作")
        version_error = "批次狀態已變更，請刷新後重新選擇 (stale batch action)"
        if not retry_candidate and body["version"] != initial["version"]:
            raise ValueError(version_error)
        if not retry_candidate and action not in initial["available_actions"]:
            raise ValueError(f"目前批次不可執行 {action}；{initial['control_reason']}")
        if action == "resume" and not retry_candidate and not batch_id.startswith("native:"):
            state_dir = self.state_root / ("main-batch-coordinator" if initial["namespace"] == "main"
                                          else f"{initial['namespace']}-coordinator")
            if (state_dir / "PAUSE").exists():
                raise RuntimeError("legacy namespace pause is still active; clear it through its existing owner first")
        if action == "resume" and not retry_candidate and self.native_control_available and not batch_id.startswith("native:"):
            guards = self.guard_reader()
            if initial["round"] == "first":
                manual_quota = operator_manages_batch_quota(control_dir, initial.get("batch_sha256"))
                quota = None if manual_quota else self.quota_reader()
                if not manual_quota and (not quota or float(quota.get("remaining_percent", -1)) < 25):
                    raise RuntimeError("quota is unknown or below the reserved 25 percent")
                if not guards.get("model_ok"):
                    raise RuntimeError("model guard blocks resume")
            if guards.get("development_busy"):
                raise RuntimeError("development or model guard blocks resume")
        identity = saved_receipt if retry_candidate else {**initial, "plan_id": initial["native_plan"].get("id")}
        for field in ("session_generation", "row_id", "manifest_sha256", "batch_number", "round", "plan_id"):
            if body.get(field) is not None and body[field] != identity.get(field):
                raise ValueError(version_error)
        if retry_candidate:
            actual_state = (initial.get("native_plan") or {}).get("state")
            already_done = {"native_pause": actual_state == "paused",
                            "native_resume": actual_state == "running"}
            pending_steps = list(saved_receipt.get("pending_steps") or [])
            externally_done = [step for step in pending_steps if already_done.get(step)]
            if externally_done:
                saved_receipt["pending_steps"] = [step for step in pending_steps if step not in externally_done]
                saved_receipt["completed_steps"] = [*saved_receipt.get("completed_steps", []), *externally_done]
                saved_receipt["externally_completed_steps"] = [
                    *saved_receipt.get("externally_completed_steps", []), *externally_done]
        needs_native_resume = (batch_id.startswith("native:") and not retry_candidate) or (
            retry_candidate and "native_resume" in (saved_receipt.get("pending_steps") or []))
        if action == "resume" and self.native_control_available and needs_native_resume:
            manual_quota = operator_manages_batch_quota(control_dir, initial.get("batch_sha256"))
            quota, guards = None if manual_quota else self.quota_reader(), self.guard_reader()
            if not manual_quota and (not quota or float(quota.get("remaining_percent", -1)) < 25):
                raise RuntimeError("quota is unknown or below the reserved 25 percent")
            if not guards.get("model_ok") or guards.get("development_busy"):
                raise RuntimeError("quota/model/development guard blocks resume")
        with (admission_context_factory() if admission_context_factory is not None else contextlib.nullcontext()):
            # All decisions use this one snapshot under the process-shared directory flock.
            row = initial
            control = saved if isinstance(saved, dict) else {"session_generation": 0, "receipts": {}}
            prior = saved_receipt
            retry = retry_candidate
            plan_id = row["native_plan"].get("id")
            if not retry:
                steps = ["control_marker"]
                if plan_id and row["round"] in ("first", "native") and self.native_control_available:
                    if action == "pause" and row["native_plan"].get("state") == "running": steps.append("native_pause")
                    if action == "resume" and row["native_plan"].get("state") == "paused": steps = ["native_resume", "control_marker"]
                    if action == "cancel" and row["native_plan"].get("state") == "running": steps.append("native_pause")
                    if (action == "cancel" and row["round"] == "native" and row["native_plan"].get("state") == "paused"
                            and int(((row["active"] or {}).get("completed") or {}).get("running", 0) or 0) == 0):
                        steps.append("native_cancel")
                steps.append("save_generation")
                prior = {"request_id": request_id, "requested_version": body["version"],
                         "action": action, "state": "pending", "completed_steps": [],
                         "failed_step": None, "pending_steps": steps,
                         "batch_id": batch_id, "round": row["round"], "plan_id": plan_id,
                         "row_id": row["row_id"], "session_generation": row["session_generation"],
                         "manifest_sha256": row.get("manifest_sha256"), "batch_number": row["batch_number"],
                         "generation_target": int(control.get("session_generation", 0)) + 1,
                         "retry_eligible": True, "requested_at": self.clock()}
                control.setdefault("receipts", {})[request_id] = prior
                control["receipt"] = prior
                control_dir.mkdir(parents=True, exist_ok=True)
                self._atomic_control_write(control_path, control)
            return self._apply_control_steps(batch_id, action, control_path, control, prior, row=row)

    def _apply_control_steps(self, batch_id, action, control_path, control, prior, *, row):
        """Continue the persisted control receipt from its first pending step."""
        request_id = prior["request_id"]
        control_dir = control_path.parent
        marker = control_dir / ("CANCEL" if action == "cancel" else "PAUSE")
        try:
            for step in list(prior["pending_steps"]):
                prior["failed_step"] = step
                control["receipts"][request_id] = prior
                control["receipt"] = prior
                self._atomic_control_write(control_path, control)
                if step == "save_generation":
                    finished = {**prior, "state": "complete", "failed_step": None, "error": None,
                                "completed_steps": [*prior["completed_steps"], step], "pending_steps": [],
                                "retry_eligible": False, "completed_at": self.clock()}
                    committed = {**control, "session_generation": prior["generation_target"],
                                 "last_action": action, "requested_at": prior["requested_at"],
                                 "batch_number": prior["batch_number"], "manifest_sha256": prior.get("manifest_sha256"),
                                 "receipts": {**control["receipts"], request_id: finished}, "receipt": finished}
                    self._atomic_control_write(control_path, committed)
                    prior = finished
                    break
                if step == "control_marker":
                    if action in ("pause", "cancel"):
                        from ..screen import batch_state
                        digest = (row or {}).get("batch_sha256")
                        registered_cancel = (action == "cancel" and (row or {}).get("round") == "first"
                                             and batch_state.valid_digest(digest))
                        lock = batch_state.batch_lock(self.state_root, digest) if registered_cancel else contextlib.nullcontext()
                        with lock:
                            if not marker.exists():
                                with marker.open("w", encoding="utf-8") as marker_file:
                                    marker_file.write(f"console {action} requested\n")
                                    marker_file.flush()
                                    os.fsync(marker_file.fileno())
                            if registered_cancel:
                                batch_state.remember_cancellation(self.state_root, digest, {})
                    else:
                        if not batch_id.startswith("native:") and row is not None:
                            state_dir = self.state_root / ("main-batch-coordinator" if row["namespace"] == "main" else f"{row['namespace']}-coordinator")
                            if (state_dir / "PAUSE").exists():
                                raise RuntimeError("legacy namespace pause is still active; clear it through its existing owner first")
                        marker.unlink(missing_ok=True)
                elif step == "native_pause":
                    self.native_action("pause", prior["plan_id"])
                elif step == "native_resume":
                    self.native_action("resume", prior["plan_id"])
                elif step == "native_cancel":
                    self.native_action("cancel", prior["plan_id"])
                prior["completed_steps"].append(step)
                prior["pending_steps"].remove(step)
                prior["failed_step"] = None
                self._atomic_control_write(control_path, control)
        except Exception as exc:
            prior["state"] = "partial"
            prior["error"] = str(exc)
            prior["retry_eligible"] = True
            with contextlib.suppress(OSError):
                self._atomic_control_write(control_path, control)
        if prior["state"] == "complete":
            self.wake_callback()
        try:
            updated = self.detail(batch_id) if row is not None else None
        except ValueError:
            updated = row
        receipt = self._receipt_response(prior)
        action_label = {"pause": "暫停", "resume": "續跑", "cancel": "取消"}[action]
        message = (f"{action_label}控制已完成" if prior["state"] == "complete" else
                   f"{action_label}控制部分完成；請使用相同 request_id/version 續做")
        return {"ok": prior["state"] == "complete", "message": message,
                "receipt": receipt, "batch": updated}

    @staticmethod
    def _receipt_response(receipt):
        fields = ("request_id", "completed_steps", "externally_completed_steps",
                  "failed_step", "pending_steps", "state", "error", "retry_eligible")
        result = {key: receipt.get(key) for key in fields}
        result["externally_completed_steps"] = result["externally_completed_steps"] or []
        if result["retry_eligible"] is None:
            result["retry_eligible"] = False
        return result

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
                 active_work=None, plan_for_resume=None):
        self.manager = manager
        self._resume_plan = plan_for_resume or (lambda: (True, self.manager.native_plan()))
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

    def notify_owner(self):
        """Coalesce a manual control into a wake-up even across a service restart."""
        path = self._quiesce_path.with_name("wake")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def wake(self):
        self._wake_event.set()

    def _run(self):
        while not self._stop.is_set():
            self._wake_event.clear()
            marker = self._quiesce_path.with_name("wake")
            try:
                marker.unlink(missing_ok=True)
                result = self.tick_once()
                with self._lock:
                    self._last_tick = time.time()
                    self._last_result = result
                    self._last_error = None
            except Exception as exc:  # persistent service retries transient read/API errors
                with self._lock:
                    self._last_tick = time.time()
                    self._last_error = f"{type(exc).__name__}: {exc}"[:500]
            for _ in range(self.interval_seconds):
                if self._stop.is_set() or self._wake_event.wait(1) or marker.exists():
                    break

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
        result = {"batch": None, "coordinator": {"state": "no_pending_batches"}}
        try:
            settled = self.settle_quiesce_resume()
        except Exception as exc:  # retried on the next tick
            settled = {"state": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
        if settled is not None:
            result["quiesce_resume"] = settled
        row = self._next_namespace()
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
        plan_id = plan.get("id") if isinstance(plan, dict) else None
        # A second maintenance window may start before the service has returned.
        owned_pause = False
        if existing.get("resume_pending") and existing.get("paused_by_quiesce") and existing.get("plan_id"):
            same_pause = plan_id == existing["plan_id"] and plan.get("state") == "paused"
            if same_pause or (not plan and not self._resume_plan()[0]):
                owned_pause = True
                plan_id = existing["plan_id"]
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
            available, plan = self._resume_plan()
            if not available:
                record["resume_pending"] = {"reason": "generation_service_offline", "since": time.time()}
            elif plan and plan.get("id") == record["plan_id"] and plan.get("state") == "paused":
                reason = self._quiesce_resume_block(record["plan_id"])
                if reason is None:
                    self.manager.native_action("resume", record["plan_id"])
                    resumed = True
                else:
                    # A stop/restart must never leave its own pause behind forever: keep a
                    # recoverable reason that the coordinator (batch plans) or the next
                    # scheduler tick (ad-hoc plans) resumes once the guard clears.
                    record["resume_pending"] = {"reason": reason, "since": time.time()}
        record["released_at"] = time.time()
        record["release_resumed_plan"] = resumed
        self._write_quiesce(record)
        if record.get("resume_pending"):
            try:
                self.settle_quiesce_resume()
            except Exception:  # the next tick retries; release itself already succeeded
                pass
        return {"released": True, "resumed_owned_plan": resumed,
                "plan_id": record.get("plan_id"),
                "resume_pending": (record.get("resume_pending") or {}).get("reason")}

    def _quiesce_batch_owner(self, plan_id):
        """Return (state_dir, checkpoint_path, batch_number, batch_sha256) for a batch-owned plan."""
        for path in sorted(self.manager.state_root.glob("*-coordinator/checkpoint.json")):
            cp = self.manager._read(path, {})
            active = (cp or {}).get("active_batch") if isinstance(cp, dict) else None
            if isinstance(active, dict) and plan_id and active.get("plan_id") == plan_id:
                return path.parent, path, active.get("number"), active.get("batch_sha256")
        return None

    def _quiesce_resume_block(self, plan_id):
        """Same guards as the coordinator, including the operator-managed quota exception."""
        owner = self._quiesce_batch_owner(plan_id)
        state_dir = owner[0] if owner else self.manager.state_root / "main-batch-coordinator"
        controls = None
        if owner and type(owner[2]) is int:
            controls = state_dir / "cohorts" / f"batch-{owner[2]:03d}" / "first-round"
        if (self.manager.state_root / "main-batch-coordinator" / "PAUSE").exists() or (state_dir / "PAUSE").exists() \
                or (controls is not None and (controls / "PAUSE").exists()):
            return "manual_pause"
        guards = self.manager.guard_reader() or {}
        if guards.get("development_busy"):
            return "development_work"
        if guards.get("model_ok") is not True:
            return "model_policy_changed"
        manual_quota = bool(controls is not None and operator_manages_batch_quota(controls, owner[3]))
        if not manual_quota:
            quota = self.manager.quota_reader()
            if not quota or float(quota.get("remaining_percent", -1)) < 25:
                return "quota_unknown_or_below_25_percent_reserve"
        return None

    def settle_quiesce_resume(self):
        """Hand a pause left by a released quiesce back to its owner, or resume it when guards clear."""
        record = self.manager._read(self._quiesce_path, {})
        pending = (record or {}).get("resume_pending")
        if not pending or not record.get("released_at"):
            return None
        plan_id = record.get("plan_id")
        available, plan = self._resume_plan()
        if not available:
            return {"state": "resume_pending", "reason": "generation_service_offline"}
        outcome = None
        if not plan or plan.get("id") != plan_id or plan.get("state") != "paused":
            outcome = "plan_no_longer_paused"
        else:
            owner = self._quiesce_batch_owner(plan_id)
            reason = self._quiesce_resume_block(plan_id)
            if reason is None:
                self.manager.native_action("resume", plan_id)
                outcome = "resumed"
            elif owner is not None:
                outcome = self._hand_pause_to_coordinator(owner, plan_id, reason)
                if outcome is None:
                    return {"state": "waiting_namespace_lock", "reason": reason}
            else:
                if reason != pending.get("reason"):
                    record["resume_pending"] = {**pending, "reason": reason}
                    self._write_quiesce(record)
                return {"state": "resume_pending", "reason": reason}
        record.pop("resume_pending", None)
        record["resume_settled"] = {"outcome": outcome, "at": time.time()}
        self._write_quiesce(record)
        return {"state": outcome}

    def _hand_pause_to_coordinator(self, owner, plan_id, reason):
        import fcntl
        state_dir, path = owner[0], owner[1]
        with (state_dir / "coordinator.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
            with checkpoint_lock(path):
                cp = self.manager._read(path, {})
                active = (cp or {}).get("active_batch") if isinstance(cp, dict) else None
                if not isinstance(active, dict) or active.get("plan_id") != plan_id:
                    return "plan_no_longer_owned"
                if active.get("paused_reason") is None:
                    # The coordinator auto-resumes only pauses it recognises as its own.
                    active["paused_reason"] = reason
                    active["pause_owner"] = "operator" if reason == "manual_pause" else "coordinator"
                    active["paused_by_quiesce_release"] = time.time()
                    write_checkpoint_file(path, cp)
            return "handed_to_coordinator"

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
