"""Persistent queue for version-bound strategy screening."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import signal
import traceback
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from ..screen.worker_failure import worker_failure_kind
from .api import ApiError, CODE_RE, _record_state, _sheet_info
from .worker_slots import WorkerSlots

ACTIVE = {"queued", "running"}
STATES = ("queued", "running", "done", "skipped", "error", "interrupted", "cancelled")
MAX_BATCH = 50
MAX_ACTIVE = 200
RECENT = 100
KEEP_FINISHED = 200
PROGRESS_SAVE_INTERVAL = 1.0
MAX_DIAGNOSTIC_BYTES = 256 * 1024
_DIAGNOSTIC_TRUNCATION = b"\n...[diagnostic truncated; head and tail retained]...\n"
# 控制台停止前排空期間不開始新的篩選；任務保持排隊，維護結束後自動開始。
WAITING_FOR_ADMISSION = "控制台維護中，暫不開始新的篩選；維護結束後自動開始"


def _looks_like_traceback(value):
    return isinstance(value, str) and ("Traceback (most recent call last):" in value or "\n  File \"" in value)


def _needs_diagnostic_migration(value):
    return isinstance(value, str) and (_looks_like_traceback(value) or "\n" in value or len(value) > 300)


class _BoundedBytes:
    """Retain a bounded head and tail while consuming an arbitrarily long stream."""
    def __init__(self, limit=MAX_DIAGNOSTIC_BYTES):
        self.limit = limit
        self.half = max(0, (limit - len(_DIAGNOSTIC_TRUNCATION)) // 2)
        self.full = bytearray()
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0
        self.overflowed = False

    def add(self, value: bytes):
        self.total += len(value)
        if not self.overflowed:
            self.full.extend(value)
            if len(self.full) > self.limit:
                overflow = bytes(self.full)
                self.head.extend(overflow[:self.half])
                self.tail.extend(overflow[-self.half:])
                self.full.clear()
                self.overflowed = True
            return
        if self.overflowed:
            self.tail.extend(value)
            if len(self.tail) > self.half:
                del self.tail[:-self.half]

    def value(self) -> bytes:
        if self.total <= self.limit:
            return bytes(self.full)
        head = bytes(self.head).decode("utf-8", errors="ignore").encode("utf-8")
        tail = bytes(self.tail).decode("utf-8", errors="ignore").encode("utf-8")
        return head + _DIAGNOSTIC_TRUNCATION + tail


def _redact(value):
    from .optimize_remote import _diagnostic_text
    # Redaction can expand short secrets; use ample room before taking any bounded slice.
    size = len(value.encode("utf-8", errors="replace"))
    return _diagnostic_text(value, max(1, size * 20 + 1024))


def _failure_message(detail, readable=None):
    raw = "" if hasattr(detail, "read") else str(detail or "")
    source = raw or str(readable or "")
    exception_line = next((line.strip() for line in reversed(source.splitlines())
                          if line.strip() and not line.lstrip().startswith(("File ", "at ", "^", "raise "))), "")
    text = " ".join(_redact(raw + " " + str(readable or "")).split())
    def summary(value):
        value = " ".join(str(value or "").split())
        return _redact(value)[:280]
    low = exception_line.lower()
    if "timeout" in low or "timed out" in low or "逾時" in exception_line or "超時" in exception_line:
        return "篩選執行逾時，請確認工作站狀態後重試"
    if "memoryerror" in low or "out of memory" in low or "記憶體不足" in exception_line:
        return "篩選執行時記憶體不足，請確認工作站資源後重試"
    if readable and not _looks_like_traceback(readable):
        line = " ".join(str(readable).split())
        if line and len(line) < 300:
            return summary(line)
    if _looks_like_traceback(raw) or _looks_like_traceback(str(readable or "")):
        trace = raw if _looks_like_traceback(raw) else str(readable)
        last = next((line.strip() for line in reversed(trace.splitlines())
                     if line.strip() and not re.match(r"\s*(File |at |\^+|raise )", line)), "")
        if last and len(last) < 180:
            return summary(f"篩選失敗：{last}")
        return "篩選失敗，請查看診斷檔"
    return summary(text) if text and len(text) < 300 else "篩選失敗，請查看診斷檔"


class _ScreenOutput(str):
    """Bounded in-memory tail backed by a spooled diagnostic excerpt."""
    def __new__(cls, tail, spool):
        value = super().__new__(cls, tail)
        value.spool = spool
        return value

    def diagnostic_text(self):
        self.spool.flush()
        self.spool.seek(0)
        return self.spool

    def close(self):
        self.spool.close()


class _ScreenFailure(RuntimeError):
    def __init__(self, output):
        super().__init__(str(output))
        self.detail = output.diagnostic_text() if isinstance(output, _ScreenOutput) else str(output)
FINGERPRINT = ("sheet_sha256", "code_sha256")
PROGRESS_PREFIX = "@screen-progress "
# Emitted by fx.screen.remote in the CLI child; kept as literals so the queue does not import pandas.
TIMING_PREFIX = "@screen-timing "
ADMISSION_PREFIX = "@screen-admission "
PREGATE_SKIPPED_PREFIX = "SCREEN_PREGATE_SKIPPED "
STRUCTURED_PREFIX = "@screen-"
MAX_ADMISSION_REQUEUES = 3
PROBE_INTERVAL = 10.0
MAX_GATE_TIMINGS = 20
_TIMING_KEY = re.compile(r"remote_[a-z_]{1,30}")
_GATE_LABEL = re.compile(r"門 [0-9][0-9–-]*")
_GIB = 1024 ** 3


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _bytes(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _gib(value):
    return f"{value / _GIB:.1f} GiB"


def admissible(host) -> bool:
    """A worker without an ``admission`` report is treated as admissible (older workers)."""
    admission = host.get("admission")
    return not isinstance(admission, dict) or admission.get("ok") is not False


def admission_text(admission) -> str | None:
    if not isinstance(admission, dict) or type(admission.get("ok")) is not bool:
        return None
    physical, commit = admission.get("physical_available_bytes"), admission.get("commit_available_bytes")
    need_physical, need_commit = admission.get("required_physical_bytes"), admission.get("required_commit_bytes")
    if admission["ok"]:
        figures = (([f"可用實體記憶體 {_gib(physical)}"] if _bytes(physical) else [])
                   + ([f"可提交 {_gib(commit)}"] if _bytes(commit) else []))
        return "記憶體餘量足夠" + ("：" + "，".join(figures) if figures else "")
    physical_text = (f"可用實體記憶體 {_gib(physical)}，需要 {_gib(need_physical)}"
                     if _bytes(physical) and _bytes(need_physical) else None)
    commit_text = (f"可提交 {_gib(commit)}，需要 {_gib(need_commit)}"
                   if _bytes(commit) and _bytes(need_commit) else None)
    raw = admission.get("reason")
    reason = raw.lower() if isinstance(raw, str) else ""
    if "commit" in reason and commit_text:
        figures = [commit_text]
    elif "physical" in reason and physical_text:
        figures = [physical_text]
    else:
        figures = [text for text, short in (
            (physical_text, physical_text and physical < need_physical),
            (commit_text, commit_text and commit < need_commit)) if short]
    if figures:
        return "記憶體餘量不足：" + "；".join(figures)
    if physical is None and commit is None:
        return "記憶體餘量不足（無法取得記憶體指標）"
    return "記憶體餘量不足" + (f"（{raw[:200]}）" if isinstance(raw, str) and raw else "")


TUNING_SLOTS = 1  # 每個執行位置同時只跑一批調優（算力池 optimize 上限），調優期間不接篩選


def with_tuning(workers, tune_summary) -> list:
    """把調優批次（執行中、排隊、暫停）掛到各工作站卡片上；口徑同篩選那行：進行數／上限與每批進度。"""
    active = (tune_summary or {}).get("active") or []
    rows = []
    for worker in workers:
        if worker.get("id") == "auto":
            rows.append(worker)
            continue
        batches = [{"id": b.get("id"), "code": b.get("strategy"), "version": b.get("version"),
                    "state": b.get("status"), "done": b.get("cases_done"), "total": b.get("cases_total"),
                    "message": b.get("message") or None}
                   for b in active if (b.get("worker") or "local") == worker.get("id")]
        running = sum(b["state"] == "running" for b in batches)
        rows.append({**worker, "tuning": {"active": running, "slots": TUNING_SLOTS,
                                          "queued": sum(b["state"] == "queued" for b in batches),
                                          "batches": batches}})
    return rows


def _low_memory(host):
    return f"工作站 {host['id']} 已連線但{admission_text(host['admission'])}"


class _Requeue(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def strategy_snapshot(strategies_dir: Path, code: str, *,
                      validation_log: Path, rules=None, list_only=False,
                      tune_reason=None) -> tuple[str, dict, dict | None, list[str]]:
    """Read the freeze and record without importing or executing strategy code."""
    from ..screen.core import RECORD_NAME, read_record, validation_pending_path, validation_use_count
    from ..screen.legacy_review import effective_metadata, last_disposition, legacy_formal_screen_blocker
    from ..screen.v2_lineage import LineageError, frozen_metadata
    from ..screen.v2_rules import a_validation_gate, snapshot_for_submission
    from ..stratgen.freeze import freeze_status, read_freeze

    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        raise ApiError(400, "策略代號格式不對")
    d = strategies_dir / code
    if d.is_symlink():
        raise ApiError(400, "策略目錄不能是符號鏈結")
    if not d.is_dir():
        raise ApiError(404, "找不到這個策略")
    if any((d / n).is_symlink() for n in ("規則單.md", "strategy.py", "凍結.json", RECORD_NAME)):
        raise ApiError(400, "策略篩選文件不能是符號鏈結")
    try:
        fz = freeze_status(d)
        record = read_record(d)
        sheet = _sheet_info(d)
        name = sheet["name"] or code
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        raise ApiError(409, "策略凍結資料無法讀取") from None
    record = record if isinstance(record, dict) else None
    reasons = []
    if not (d / "規則單.md").is_file():
        reasons.append("沒有規則單")
    if not (d / "strategy.py").is_file():
        reasons.append("還沒有 strategy.py")
    if fz["status"] != "frozen":
        reasons.append(fz["label"])
    elif type(fz.get("version")) is not int or fz["version"] < 1:
        reasons.append("凍結版本須為正整數")
    if fz.get("deps_changed"):
        reasons.append("凍結後系統代碼改過，請先 verify 確認成交一致")
    if not reasons and fz.get("version"):
        from ..screen.tune_gate import untuned_b_reason
        if (why := (tune_reason or untuned_b_reason)(d, fz["version"])):
            reasons.append(why)
    rules = rules if rules is not None else snapshot_for_submission().as_dict()
    has_record = _record_state(record, fz) == "current"
    if has_record:
        reasons.append("目前凍結版本已有篩選記錄")
    # Ruling 2026-12-06: an archived old-system verdict of the same freeze is history only and
    # no longer refuses new two-round screening (the archive itself is never deleted).
    if fz["status"] == "frozen" and rules["mode"] == "v2":
        document = read_freeze(d)
        current = document.get("current") if isinstance(document, dict) else None
        legacy = isinstance(current, dict) and "screen_v2" not in current
        receipt = last_disposition(d, current) if legacy else None
        fz["legacy_disposition"] = receipt.get("status") if receipt else None
        fz["legacy_screen"] = legacy and fz["legacy_disposition"] != "qualified"
        if not has_record:
            try:
                # Catalog polls use the last recorded decision. Job submission and execution
                # independently recheck all evidence against the current freeze.
                if list_only:
                    meta = (receipt if legacy and fz["legacy_disposition"] == "qualified"
                            else frozen_metadata(code, current, check_sources=True))
                else:
                    meta = effective_metadata(d, current, check_sources=True)
            except LineageError as exc:
                fz["legacy_screen"] = legacy
                reasons.append(str(exc))
            else:
                fz["screen_classification"] = meta["classification"]
                fz["local_screen"] = meta["classification"] == "A" and sheet.get("timeframe") == "M1"
                uses_validation = meta["classification"] == "B" or a_validation_gate(rules["config"]) is not None
                if not reasons and uses_validation and validation_use_count(
                        validation_log, code, fz["sheet_sha256"], fz["code_sha256"]):
                    reasons.append("此凍結版本已使用驗證段，請核對既有結果。")
    elif fz["status"] == "frozen" and not has_record:
        current = (read_freeze(d) or {}).get("current")
        receipt = last_disposition(d, current)
        if receipt:
            fz["legacy_disposition"] = receipt["status"]
        if why := legacy_formal_screen_blocker(d, current, list_only=list_only):
            reasons.append(why)
    if not reasons and validation_pending_path(
            validation_log, code, fz["sheet_sha256"], fz["code_sha256"]).is_file():
        reasons.append("上一次工作站驗證已開始，結果未確認，請先確認工作站狀態")
    return name, fz, record, reasons


def _batch_screen_timeframe(directory, member, frozen):
    """Apply the registered batch's source and current-verification checks before early admission."""
    from ..screen.legacy_review import effective_metadata
    from ..stratgen.freeze import read_freeze, read_verify

    if not member or not member.get("ready") or not member.get("family") or not member.get("fingerprint"):
        return None
    if "review_freeze" in member:
        from ..screen.batch_state import valid_digest
        expected = member["review_freeze"]
        if (not valid_digest(member.get("batch")) or not isinstance(expected, dict)
                or type(expected.get("version")) is not int or not all(valid_digest(expected.get(k)) for k in FINGERPRINT)
                or any(expected.get(k) != frozen.get(k) for k in ("version", *FINGERPRINT))):
            return None
    if any((directory / name).is_symlink() for name in ("流程狀態.json", "校驗記錄.json")):
        return None
    try:
        origin = json.loads((directory / "流程狀態.json").read_text(encoding="utf-8"))["origin"]
        verify = read_verify(directory) or {}
        current = (read_freeze(directory) or {})["current"]
        meta = effective_metadata(directory, current)
        if (origin.get("plan") != member["plan"] or origin.get("key") != member["key"]
                or origin.get("fingerprint") != member["fingerprint"] or origin.get("family_id") != member["family"]
                or meta.get("family_id") != member["family"] or meta.get("classification") not in ("A", "B")
                or current.get("version") != frozen["version"] or verify.get("passed") is not True
                or any(verify.get(k) != frozen[k] or current.get(k) != frozen[k] for k in FINGERPRINT)):
            return None
        timeframe = _sheet_info(directory)["timeframe"]
        return timeframe if timeframe in ("M1", "M5", "M15", "H1", "H4", "D1") else None
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None


def _run_screen(argv, env, cwd, *, on_start, on_progress, owner_fd=None):
    from ..genflow import worker_process
    worker_process.bind_owner(owner_fd)
    proc = worker_process.launch(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, encoding="utf-8", errors="replace", bufsize=1)
    on_start(proc)
    spool = tempfile.SpooledTemporaryFile(max_size=MAX_DIAGNOSTIC_BYTES, mode="w+t", encoding="utf-8")
    diagnostic = _BoundedBytes()
    tail = []
    assert proc.stdout is not None
    with proc.stdout:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                if not line.startswith(STRUCTURED_PREFIX) and not line.startswith(PREGATE_SKIPPED_PREFIX):
                    safe_line = _redact(line)
                    diagnostic.add((safe_line + "\n").encode("utf-8", errors="replace"))
                    tail.append(safe_line[-1000:])
                    del tail[:-30]
                on_progress(line[-1000:])
    spool.flush()
    spool.write(diagnostic.value().decode("utf-8", errors="replace"))
    spool.flush()
    return proc.wait(), _ScreenOutput("\n".join(tail)[-12000:], spool)


class ScreenJobManager:
    def __init__(self, strategies_dir: Path, data_dir: Path, *, state_dir: Path | None = None,
                 worker_inventory=None, dispatch_inventory=None, worker_slots=None, runner=_run_screen, python=sys.executable,
                 cwd: Path | None = None, probe_interval: float | None = None, auto_enabled: bool = False,
                 admission=None, owner_fd=None):
        self.strategies_dir, self.data_dir = Path(strategies_dir), Path(data_dir)
        # Console admission gate (operations.admission.AdmissionGate): a queued job only starts
        # under a work lease; a closed gate leaves it queued until the gate is released.
        self.admission = admission
        self.owner_fd = owner_fd
        self.state_path = Path(state_dir) / "jobs.json" if state_dir is not None else None
        self.worker_inventory = worker_inventory or list
        self.dispatch_inventory = dispatch_inventory or self.worker_inventory
        # Only a separate live inventory (an SSH probe of every host) is throttled; the cached
        # inventory is cheap and keeps the previous 2-second dispatch cadence.
        self.probe_interval = (probe_interval if probe_interval is not None
                               else PROBE_INTERVAL if dispatch_inventory is not None else 0.0)
        self._hosts: list | None = None
        self._last_probe: float | None = None
        self._clock: dict[str, tuple[str, float]] = {}
        self._runinfo: dict[str, dict] = {}
        self.worker_slots = worker_slots if worker_slots is not None else WorkerSlots()
        self.runner, self.python = runner, python
        self.cwd = Path(cwd) if cwd else Path(__file__).resolve().parents[3]
        self._condition = threading.Condition()
        self._jobs: dict[str, dict] = {}
        self._latest: dict[str, list[str]] = {}
        self._pruned_versions: dict[str, int] = {}
        self.auto_enabled = auto_enabled
        self._procs: dict[str, subprocess.Popen] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._stopping = False
        self._state_lock = None
        self._hostnames: dict[str, str] = {}
        self._last_save = float("-inf")
        self._progress_dirty = False
        self._progress_timer: threading.Timer | None = None
        if self.state_path is not None:
            self._load()
        self._worker = threading.Thread(target=self._work, daemon=True, name="screen-jobs")
        self._worker.start()

    def _load(self):
        import fcntl

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.state_path.with_suffix(".lock").open("a")
        try:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("這個篩選佇列已由另一個平台開啟") from None
            if self.state_path.exists():
                payload = json.loads(self.state_path.read_text(encoding="utf-8"))
                if payload.get("schema") != 1 or not isinstance(payload.get("jobs"), list):
                    raise ValueError("篩選佇列檔案格式錯誤")
                if "auto_enabled" in payload:
                    if type(payload["auto_enabled"]) is not bool:
                        raise ValueError("自動派單開關格式錯誤")
                    self.auto_enabled = payload["auto_enabled"]
                pruned = payload.get("pruned_versions", {})
                if not isinstance(pruned, dict) or any(not CODE_RE.fullmatch(c) or type(v) is not int or v < 1
                                                       for c, v in pruned.items()):
                    raise ValueError("篩選歷史版本格式錯誤")
                self._pruned_versions = pruned
                interrupted = False
                migrated = False
                for job in payload["jobs"]:
                    if (not CODE_RE.fullmatch(job["code"]) or not re.fullmatch(r"[0-9a-f]{12}", job["id"])
                            or job["state"] not in STATES or job["id"] in self._jobs
                            or any(not re.fullmatch(r"[0-9a-f]{64}", job[k]) for k in FINGERPRINT)):
                        raise ValueError("篩選任務格式錯誤")
                    job.setdefault("timings", {})
                    job.setdefault("timings_by_gate", [])
                    job.setdefault("admission_requeues", 0)
                    if "rules_submission" not in job:
                        # Work already queued before snapshot support is permanently legacy.
                        from ..screen.core import legacy_submission_snapshot
                        job["rules_submission"] = legacy_submission_snapshot()
                        job["snapshot_migrated_from_legacy"] = True
                        migrated = True
                    else:
                        from ..screen.core import ScreenRefused, validate_submission_snapshot
                        try:
                            validate_submission_snapshot(job["rules_submission"])
                        except ScreenRefused:
                            if job["state"] in ACTIVE:
                                self._finish(job, "error", "排隊規則快照無效，沒有執行篩選", "發生錯誤")
                                migrated = True
                            else:
                                # Finished jobs remain viewable; they are never re-executed.
                                job.pop("rules_submission", None)
                    job.setdefault("request_id", job["id"])
                    if job["state"] == "error" and _needs_diagnostic_migration(job.get("message", "")):
                        try:
                            if not job.get("diagnostic"):
                                job["diagnostic"] = self._save_diagnostic(job, job["message"])
                            job["message"] = _failure_message(job["message"])
                            migrated = True
                        except OSError:
                            pass
                    if job["state"] == "running":
                        if self.owner_fd is None:
                            self._interrupt(job)
                        else:
                            self._restore_running(job)
                        interrupted = True
                    if job["state"] == "queued":
                        self._clock_start(job, "queue")
                    self._remember(job)
                if interrupted or migrated or self._prune():
                    self._save()
        except BaseException:
            stream.close()
            raise
        self._state_lock = stream

    def _restore_running(self, job):
        from ..screen.core import read_record
        try:
            record = read_record(self.strategies_dir / job["code"])
        except (OSError, ValueError, KeyError, TypeError):
            self._finish(job, "error", "上次篩選記錄無法核對，請先查看既有結果", "等待核對")
            return
        if isinstance(record, dict) and all(record.get(k) == job[k] for k in ("version", *FINGERPRINT)):
            self._finish(job, "done", "已核對並接回原凍結版本的篩選記錄", "完成")
            return
        job["interruptions"] = job.get("interruptions", 0) + 1
        if not job.get("supervised") or job["interruptions"] >= 3:
            job["automatic_retry_held"] = True
            reason = ("舊平台工作是否停止仍待核對" if not job.get("supervised") else "同一步已連續中斷三次")
            self._finish(job, "interrupted", reason + "，請先核對篩選收據", "等待核對")
            return
        self._change(job, state="queued", worker=None, worker_label=None, started=None, finished=None,
                     progress_detail=None, progress="等待續跑", message="上次工作已停止，重新核對原凍結版本與驗證段紀錄")

    def _snapshot(self, code, **options):
        if self.owner_fd is not None:
            from ..screen.tune_gate import untuned_b_reason
            from ..stratgen.freeze import read_freeze
            read_reason = options.get("tune_reason") or untuned_b_reason

            def require_tuning(directory, version):
                reason = read_reason(directory, version)
                if reason:
                    return reason
                current = (read_freeze(directory) or {}).get("current") or {}
                if (current.get("screen_v2") or {}).get("classification") != "B":
                    return "此凍結版本缺少可核對的正式調參紀錄，請先完成調參"
                return None

            options["tune_reason"] = require_tuning
        return strategy_snapshot(self.strategies_dir, code, **options)

    def _prune(self) -> bool:
        """Keep recent history and the receipts that an open batch still needs for adjudication."""
        finished = [job for job in self._jobs.values() if job["state"] not in ACTIVE]
        if len(finished) <= KEEP_FINISHED:
            return False
        finished.sort(key=lambda job: job.get("finished") or job.get("updated") or job.get("created") or "")
        expired = finished[:len(finished) - KEEP_FINISHED]
        tagged = {job["batch_sha256"] for job in expired if job.get("batch_sha256")}
        if tagged:
            from ..operations.batches import BatchOperations
            try:
                active = {batch.get("batch_sha256") for _, _, batch in
                          BatchOperations.active_screen_batches(self.strategies_dir.parent / ".cache")}
            except (OSError, ValueError):
                active = tagged  # Keep evidence until the checkpoint can be read again.
            expired = [job for job in expired if not job.get("batch_sha256") or job["batch_sha256"] not in active]
        for job in expired:
            jid = job["id"]
            code, version = job["code"], job.get("version")
            if type(version) is int and version >= 1:
                self._pruned_versions[code] = max(self._pruned_versions.get(code, 0), version)
            self._delete_diagnostic(job)
            self._jobs.pop(jid, None)
            ids = self._latest.get(job["code"], [])
            if jid in ids:
                ids.remove(jid)
            if not ids:
                self._latest.pop(job["code"], None)
            self._clock.pop(jid, None)
        return bool(expired)

    def _save(self):
        path = self.state_path
        if path is None:
            return
        self._prune()
        fd, temp_path = tempfile.mkstemp(prefix=".jobs-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"schema": 1, "jobs": list(self._jobs.values()), "pruned_versions": self._pruned_versions,
                           "auto_enabled": self.auto_enabled},
                          stream, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, path)
        finally:
            Path(temp_path).unlink(missing_ok=True)
        # Every save writes all jobs, so pending progress is now durable too.
        self._last_save = time.monotonic()
        self._progress_dirty = False

    def _save_progress(self):
        """Persist a progress-only change at most once per PROGRESS_SAVE_INTERVAL (caller holds the lock).

        State transitions call ``_save`` directly and are never delayed; a crash can lose at
        most the last interval of progress text.
        """
        due = self._last_save + PROGRESS_SAVE_INTERVAL - time.monotonic()
        if due <= 0:
            self._save()
            return
        self._progress_dirty = True
        if self._progress_timer is None and self.state_path is not None:
            timer = threading.Timer(due, self._flush_progress)
            timer.daemon = True
            self._progress_timer = timer
            timer.start()

    def _flush_progress(self):
        with self._condition:
            self._progress_timer = None
            if not self._progress_dirty or self._stopping:
                return
            try:
                self._save()
            except OSError as exc:
                print(f"無法保存篩選進度：{exc}", file=sys.stderr)

    def _remember(self, job):
        jid = job["id"]
        self._jobs[jid] = job
        self._latest.setdefault(job["code"], []).append(jid)

    def _view(self, job):
        value = {k: copy.deepcopy(v) if isinstance(v, (dict, list)) else v
                 for k, v in job.items() if k not in FINGERPRINT and k != "failure_kind"}
        if job.get("state") == "error" and _needs_diagnostic_migration(job.get("message", "")):
            value["message"] = _failure_message(job["message"])
            if not job.get("diagnostic"):
                value["message"] = "篩選失敗，診斷檔無法寫入"
        if kind := worker_failure_kind(self.cwd, job):
            value["failure_kind"] = kind
        return value

    def _delete_diagnostic(self, job):
        expected = f".cache/screen-diagnostics/{job.get('id', '')}.txt"
        if job.get("diagnostic") != expected or not re.fullmatch(r"[0-9a-f]{12}", str(job.get("id", ""))):
            return
        cache = self.cwd / ".cache"
        directory = cache / "screen-diagnostics"
        if cache.is_symlink() or directory.is_symlink():
            return
        try:
            root = self.cwd.resolve()
            if cache.resolve() != root / ".cache" or directory.resolve() != root / ".cache" / "screen-diagnostics":
                return
            (directory / f"{job['id']}.txt").unlink(missing_ok=True)
        except OSError:
            pass

    def _save_diagnostic(self, job, detail):
        directory = self.cwd / ".cache" / "screen-diagnostics"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        path = directory / f"{job['id']}.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            source = detail.diagnostic_text() if isinstance(detail, _ScreenOutput) else detail
            bounded = _BoundedBytes()
            chunks = source if hasattr(source, "read") else [str(source)]
            for chunk in chunks:
                safe = _redact(chunk)
                bounded.add(safe.encode("utf-8", errors="replace"))
            content = bounded.value()
            content = content.decode("utf-8", errors="ignore").encode("utf-8")
            stream.buffer.write(content)
        try:
            return path.relative_to(self.cwd).as_posix()
        except ValueError:
            return str(path)

    def _clock_start(self, job, phase):
        self._clock[job["id"]] = (phase, time.monotonic())

    def _clock_stop(self, job):
        entry = self._clock.pop(job["id"], None)
        if entry is None:
            return
        phase, started = entry
        elapsed = time.monotonic() - started
        timings = job.setdefault("timings", {})
        if phase == "queue":
            timings["queue_wait"] = round(timings.get("queue_wait", 0.0) + elapsed, 3)
        timings["total"] = round(timings.get("total", 0.0) + elapsed, 3)
        named = sum(value for key, value in timings.items() if key not in ("total", "other"))
        timings["other"] = round(max(0.0, timings["total"] - named), 3)

    def _record_phases(self, job, phases):
        info = self._runinfo.get(job["id"])
        timings = job.setdefault("timings", {})
        gates = job.setdefault("timings_by_gate", [])
        gate = (info or {}).get("gate") or "門 ?"
        if not gates or gates[-1]["gate"] != gate:
            if len(gates) >= MAX_GATE_TIMINGS:
                return self._accumulate(timings, phases)
            gates.append({"gate": gate, "phases": {}})
        self._accumulate(gates[-1]["phases"], phases)
        self._accumulate(timings, phases)

    @staticmethod
    def _accumulate(target, phases):
        for key, value in phases.items():
            target[key] = round(target.get(key, 0.0) + value, 3)

    @staticmethod
    def _change(job, **fields):
        job.update(updated=_now(), **fields)

    def _finish(self, job, state, message, progress):
        self._clock_stop(job)
        self._change(job, state=state, message=message, progress=progress, progress_detail=None, finished=_now())

    def _interrupt(self, job):
        self._finish(job, "interrupted", "平台停止時篩選已中斷，請查看篩選記錄", "篩選已中斷")

    def _active_for(self, code):
        return any(self._jobs[jid]["state"] in ACTIVE for jid in self._latest.get(code, ()))

    def _inventory(self, *, live=False):
        try:
            hosts = (self.dispatch_inventory if live else self.worker_inventory)()
        except (OSError, ValueError):
            return []
        return self._with_hostnames(hosts)

    def _with_hostnames(self, hosts):
        """Keep the last reported machine name for each workstation.

        A busy workstation's probe can come back without the worker's own reply (the slot
        is in use, or the probe times out). The probe row then has no ``hostname`` or falls
        back to the SSH address (``host``), e.g. ``127.0.0.1`` for a tunnelled machine.
        """
        rows = []
        for host in hosts:
            name, wid = host.get("hostname"), host.get("id")
            if isinstance(name, str) and name and name != host.get("host"):
                self._hostnames[wid] = name
            elif wid in self._hostnames:
                host = {**host, "hostname": self._hostnames[wid]}
            rows.append(host)
        return rows

    def workers(self):
        hosts = self._inventory()
        candidates, _ = self._worker_options("auto", hosts)
        candidate_ids = {wid for wid, _ in candidates}
        rows = []
        local = {"id": "local", "hostname": "本機", "state": "local"}
        for host in [local, *(h for h in hosts if h["id"] not in ("auto", "local"))]:
            worker = host["id"]
            capacity = self.worker_slots.screen_capacity(worker, probe=None if worker == "local" else host)
            enabled = host.get("enabled", True) and host.get("research_enabled", True)
            state = host["state"] if host.get("research_enabled", True) else "shadow_only"
            ready = worker == "local" or state == "ready"
            free = capacity["free_slots"] if enabled and ready and admissible(host) else 0
            owner = capacity["owner"] if enabled else None
            blocked = capacity["blocked"] if enabled else None
            if (blocked or {}).get("reason") not in ("memory", "shadow"):
                blocked = None
            if owner and ready and not free:
                state = "busy"
            admission = host.get("admission") if isinstance(host.get("admission"), dict) else None
            rows.append({"id": worker, "label": host.get("hostname") or worker, "state": state,
                         "enabled": enabled, "available": free > 0, "free_slots": free,
                         "screen_slots": capacity["screen_slots"], "active_screens": capacity["active_screens"],
                         "occupancy": owner or (blocked or {}).get("reason"), "blocked": blocked,
                         "admission": copy.deepcopy(admission),
                         "admission_text": admission_text(admission)})
        auto = {"id": "auto", "label": "自動選擇", "state": "auto", "enabled": True, "occupancy": None,
                "available": any(row["available"] and row["id"] in candidate_ids for row in rows)}
        return [auto, *rows]

    def submit(self, code: str, version: int, worker="auto", *, retry_of=None) -> dict:
        jobs, rejected = self._submit([{"code": code, "version": version}], worker, retry_of=retry_of)
        if rejected:
            item = rejected[0]
            raise ApiError(item["http_status"], item["reason"])
        return jobs[0]

    def submit_batch(self, items: list, worker="auto", *, only_new=False) -> dict:
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
            raise ApiError(400, f"每批請提交 1–{MAX_BATCH} 條策略")
        jobs, rejected = self._submit(items, worker, only_new=only_new)
        return {"jobs": jobs, "rejected": [
            {k: v for k, v in item.items() if k != "http_status"} for item in rejected
        ]}

    def set_auto_enabled(self, enabled: bool):
        with self._condition:
            if self.auto_enabled == enabled:
                return
            previous = self.auto_enabled
            self.auto_enabled = enabled
            try:
                self._save()
            except OSError:
                self.auto_enabled = previous
                raise ApiError(503, "無法儲存自動派單設定，請檢查平台儲存空間") from None

    def _idle_slots(self, hosts):
        """Leave capacity for previously queued jobs before considering new work."""
        candidates, _ = self._worker_options("auto", hosts)
        stations = {"local", *(wid for wid, _ in candidates)}
        probes = {host["id"]: host for host in hosts}
        idle = {wid: free for wid in stations
                if (free := self.worker_slots.available_slots(wid, "screen", probe=probes.get(wid)))}
        occupied = set(self.worker_slots.owners())
        for job in self._jobs.values():
            if not idle:
                break
            if job["state"] != "queued":
                continue
            choices, _, a9_workers = self._dispatch_options(job, hosts)
            slot = next((wid for wid, _ in choices if wid in idle), None)
            if slot is None and any(wid in a9_workers and wid not in occupied for wid, _ in choices):
                slot = "local"
            if slot in idle:
                self._take_idle_slot(idle, slot)
                occupied.add(slot)
        return idle

    @staticmethod
    def _take_idle_slot(idle, wid):
        idle[wid] -= 1
        if idle[wid] == 0:
            del idle[wid]

    def _auto_attempt(self, code, frozen, record, submission):
        """Return (eligible, original job ID). An operational failure gets one automatic retry."""
        if self._active_for(code):
            return False, None
        version = frozen["version"]
        ids = self._latest.get(code, ())
        last = self._jobs[ids[-1]] if ids else {}
        if (record and type(record.get("version")) is not int) or (last and type(last.get("version")) is not int):
            return False, None
        previous = self._last_version(code, record)
        if version > previous:
            return True, None
        if version < previous or last.get("version") != version or last.get("retry_of") or last.get("automatic_retry_held"):
            return False, None
        if last.get("state") not in ("error", "interrupted"):
            return False, None
        message = str(last.get("message") or "").lower()
        temporary = last.get("state") == "interrupted" or any(word in message for word in (
            "逾時", "超時", "記憶體不足", "通訊", "連線中斷", "connection", "timeout", "timed out", "指定本機派工"))
        if not temporary:
            return False, None
        recovery = self.recovery(code, frozen, record, [], submission)
        return (True, last["id"]) if recovery and recovery["kind"] == "retry" else (False, None)

    def batch_retry_pending(self, code, frozen, record, reasons, submission):
        """Tell the batch observer when idle dispatch still owns a safe retry."""
        from ..operations.batches import BatchOperations

        with self._condition:
            if not self.auto_enabled or reasons or not self._auto_attempt(code, frozen, record, submission)[1]:
                return False
        member = BatchOperations.screen_members(self.strategies_dir.parent / ".cache").get(code)
        return bool(_batch_screen_timeframe(self.strategies_dir / code, member, frozen))

    def submit_available(self, directories, hosts, *, batch_members=None):
        """Fill currently idle research slots. Normal submission and live worker admission stay authoritative."""
        from ..screen.core import submission_snapshot, validation_log_path
        from ..screen.tune_gate import list_tune_reason_reader

        with self._condition:
            if not self.auto_enabled or self._stopping or not self._idle_slots(hosts):
                return []
        submission = submission_snapshot()
        log = validation_log_path()
        candidates = []
        tune_reason = list_tune_reason_reader()
        batch_members = batch_members or {}
        for directory in directories:
            member = batch_members.get(directory.name)
            if directory.name in batch_members and not (member and (member.get("ready") or member.get("archived"))):
                continue
            try:
                _, frozen, record, reasons = self._snapshot(directory.name,
                    validation_log=log, rules=submission["rules"], tune_reason=tune_reason)
            except (ApiError, OSError, ValueError):
                continue
            if not reasons and type(frozen.get("version")) is int and frozen["version"] > 0:
                from ..screen.batch_state import member_cancelled
                if member_cancelled(member, frozen):
                    continue
                if member and not member.get("archived"):
                    timeframe = _batch_screen_timeframe(directory, member, frozen)
                    if timeframe is None or submission["rules"]["mode"] != "v2":
                        continue
                    frozen["local_screen"] = timeframe == "M1"
                candidates.append((directory.name, frozen, record))
        with self._condition:
            if not self.auto_enabled or self._stopping:
                return []
            idle = self._idle_slots(hosts)
            planned = []
            for code, frozen, record in candidates:
                allowed, retry_of = self._auto_attempt(code, frozen, record, submission)
                if allowed:
                    planned.append((retry_of, code, frozen))
            accepted = []
            # Fresh work first, then give restricted strategies first choice of the local or trusted slot.
            planned.sort(key=lambda row: (row[0] is not None, not row[2].get("local_screen"),
                                           row[2].get("screen_classification") != "A"))
            for retry_of, code, frozen in planned:
                if not idle:
                    break
                version = frozen["version"]
                job = {"code": code, "version": version, "worker_requested": "local" if frozen.get("local_screen") else "auto",
                       "rules_submission": submission,
                       "auto_classification": frozen.get("screen_classification"),
                       **{key: frozen[key] for key in FINGERPRINT}}
                if (member := batch_members.get(code)) and not member.get("archived"):
                    job["batch_member"] = member
                choices, _, _ = self._dispatch_options(job, hosts)
                slot = next((wid for wid, _ in choices if wid in idle), "local" if "local" in idle else None)
                if slot is None:
                    continue
                jobs, _ = self._submit([{"code": code, "version": version}], "local" if slot == "local" else "auto",
                                       retry_of=retry_of, auto_snapshot=job)
                if jobs:
                    self._take_idle_slot(idle, slot)
                    accepted.extend(jobs)
            return accepted

    def _submit(self, items, worker, *, retry_of=None, auto_snapshot=None, only_new=False):
        from contextlib import ExitStack
        from ..operations.batches import BatchOperations
        from ..screen import batch_state
        from ..screen.core import submission_snapshot, validation_log_path

        if not isinstance(worker, str):
            raise ApiError(400, "請選擇自動、本機或一台已登記的工作站")
        if worker not in ("auto", "local"):
            entry = next((host for host in self._inventory() if host["id"] == worker), None)
            if entry is None or not entry.get("enabled", True):
                raise ApiError(400, "請選擇已啟用的工作站")
            if not entry.get("research_enabled", True):
                raise ApiError(400, "此工作站僅供影子行情運行，不接收研究回測或調優")
        accepted, replayed, rejected = [], [], []
        validation_log = validation_log_path()
        try:
            rules_submission = submission_snapshot()
        except (OSError, ValueError) as exc:
            raise ApiError(503, f"無法固定本次篩選規則：{exc}") from None
        with self._condition, ExitStack() as locks:
            if self._stopping:
                raise ApiError(503, "平台正在停止，暫時不能提交篩選")
            state_root = self.strategies_dir.parent / ".cache"
            members = BatchOperations.screen_members(state_root)
            digests = {member["batch"] for item in items if isinstance(item, dict) and isinstance(item.get("code"), str)
                       and (member := members.get(item["code"])) and batch_state.valid_digest(member.get("batch"))}
            for digest in sorted(digests):
                locks.enter_context(batch_state.batch_lock(state_root, digest))
            active_count = sum(job["state"] in ACTIVE for job in self._jobs.values())
            accepted_codes = set()
            for index, item in enumerate(items):
                code = item.get("code") if isinstance(item, dict) else None
                version = item.get("version") if isinstance(item, dict) else None
                status = "rejected"
                try:
                    if (not isinstance(item, dict) or set(item) not in
                            ({"code", "version"}, {"code", "version", *FINGERPRINT})):
                        raise ApiError(400, "請提供策略代號和當前凍結版本")
                    pinned = FINGERPRINT[0] in item
                    if pinned and not all(batch_state.valid_digest(item[k]) for k in FINGERPRINT):
                        raise ApiError(400, "請提供完整的規則單與實現指紋")
                    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                        raise ApiError(400, "凍結版本須為正整數")
                    name, fz, record, reasons = self._snapshot(
                        code, validation_log=validation_log, rules=rules_submission["rules"])
                    member = members.get(code)
                    if (batch_state.member_cancelled(member, fz) or
                            (member and batch_state.cancellation_requested(state_root, member.get("batch")))):
                        status = "cancelled"
                        raise ApiError(409, "批次已取消，此凍結版本不再派發首輪")
                    if version != fz.get("version"):
                        raise ApiError(409, "策略凍結版本已改變，請刷新後重試")
                    if pinned:
                        if any(item[k] != fz.get(k) for k in FINGERPRINT):
                            raise ApiError(409, "送篩目標的凍結指紋已變更")
                        if code in members and not (member and member.get("archived")) and not (
                                member and _batch_screen_timeframe(self.strategies_dir / code, member, fz)):
                            status = "deferred"
                            raise ApiError(409, "等待所屬批次恢復及核對來源")
                    if member and "review_freeze" in member:
                        latest = BatchOperations.screen_members(state_root).get(code)
                        if (latest != member or rules_submission["rules"]["mode"] != "v2"
                                or not _batch_screen_timeframe(self.strategies_dir / code, member, fz)):
                            raise ApiError(409, "待覆核批次的原版、來源或校驗證據無法核對，請在系統頁查看批次覆核")
                    if auto_snapshot is not None and (
                            any(fz.get(k) != auto_snapshot[k] for k in FINGERPRINT)
                            or fz.get("screen_classification") != auto_snapshot["auto_classification"]
                            or rules_submission["snapshot_sha256"] != auto_snapshot["rules_submission"]["snapshot_sha256"]):
                        raise ApiError(409, "凍結內容或篩選規則已改變，等待下次自動檢查")
                    if self.owner_fd is not None and auto_snapshot is None and retry_of is None and code not in accepted_codes:
                        prior = self.get(code, version, include_identity=True)
                        if (prior and all(prior.get(k) == fz[k] for k in FINGERPRINT)
                                and prior["state"] != "cancelled"):
                            replayed.append({**self._view(self._jobs[prior["id"]]), "deduplicated": True})
                            continue
                    if code in accepted_codes or self._active_for(code):
                        status = "skipped"
                        raise ApiError(409, "這條策略已有篩選任務在排隊或運行")
                    if only_new and self._last_version(code, record) >= version:
                        status = "skipped"
                        raise ApiError(409, "此凍結版本已有首輪篩選紀錄或派工收據")
                    if reasons:
                        if _record_state(record, fz) == "current":
                            status = "skipped"
                        raise ApiError(409, "；".join(reasons))
                    if (only_new and self.auto_enabled and code in members and rules_submission["rules"]["mode"] == "v2"
                            and _batch_screen_timeframe(self.strategies_dir / code, members[code], fz)):
                        status = "deferred"
                        raise ApiError(409, "等待空閒自動篩選派工")
                    if fz.get("local_screen") and worker not in ("auto", "local"):
                        raise ApiError(409, "A 類 M1 策略須在本機篩選，請選擇本機或自動。")
                    if auto_snapshot and (member := auto_snapshot.get("batch_member")):
                        from ..operations.batches import BatchOperations
                        latest = BatchOperations.screen_members(self.strategies_dir.parent / ".cache").get(code)
                        if latest != member or not _batch_screen_timeframe(self.strategies_dir / code, member, fz):
                            raise ApiError(409, "批次狀態或校驗記錄已改變，等待下次自動檢查")
                    if retry_of is not None:
                        recovery = self.recovery(code, fz, record, reasons, rules_submission)
                        if not recovery or recovery["kind"] != "retry" or recovery["job_id"] != retry_of:
                            raise ApiError(409, "這筆失敗已處理，或版本、規則已改變。請刷新後再操作。")
                    if active_count + len(accepted) >= MAX_ACTIVE:
                        raise ApiError(429, f"篩選佇列最多可容納 {MAX_ACTIVE} 個進行中的任務")
                except ApiError as error:
                    rejected.append({"index": index, "code": code if isinstance(code, str) else None,
                                     "version": version if isinstance(version, int) else None,
                                     "status": status, "http_status": error.status, "reason": error.message})
                    continue
                now = _now()
                job = {"id": uuid.uuid4().hex[:12], "code": code, "name": name, "version": version,
                       "state": "queued", "message": "已排入策略篩選", "progress": "等待啟動",
                       "progress_detail": None, "worker_requested": "local" if fz.get("local_screen") else worker,
                       "worker": None, "worker_label": None,
                       "created": now, "updated": now, "started": None, "finished": None,
                       "timings": {}, "timings_by_gate": [], "admission_requeues": 0,
                       "request_id": None, "rules_submission": copy.deepcopy(rules_submission),
                       **{k: fz[k] for k in FINGERPRINT}}
                job["request_id"] = job["id"]
                if member and member.get("batch"):
                    job["batch_sha256"] = member["batch"]
                    if "review_freeze" in member:
                        job["review_freeze"] = member["review_freeze"]
                if auto_snapshot is not None:
                    job["source"] = "automatic"
                    job["auto_classification"] = fz.get("screen_classification")
                    if auto_snapshot.get("batch_member"):
                        job["batch_sha256"] = auto_snapshot["batch_member"]["batch"]
                if retry_of is not None:
                    job["retry_of"] = retry_of
                accepted.append(job)
                accepted_codes.add(code)
            if accepted:
                for job in accepted:
                    self._remember(job)
                try:
                    self._save()
                except OSError:
                    for job in accepted:
                        self._latest[job["code"]].pop()
                        self._jobs.pop(job["id"])
                    raise ApiError(503, "無法寫入篩選佇列，請檢查平台儲存空間") from None
                for job in accepted:
                    self._clock_start(job, "queue")
                self._condition.notify_all()
            return [self._view(job) for job in accepted] + replayed, rejected

    def cancel(self, job_id: str) -> dict:
        """Cancel a queued job. Running jobs are refused: stopping a remote run is not a queue edit."""
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{12}", job_id):
            raise ApiError(404, "找不到這個篩選任務")
        with self._condition:
            job = self._jobs.get(job_id)
            if job is None:
                raise ApiError(404, "找不到這個篩選任務")
            if job["state"] == "running":
                raise ApiError(409, "篩選已在運行，不能取消；只能取消排隊中的任務")
            if job["state"] != "queued":
                raise ApiError(409, "這個篩選任務已結束，不需要取消")
            previous, clock = copy.deepcopy(job), self._clock.get(job_id)
            self._finish(job, "cancelled", "已取消排隊，沒有執行篩選", "已取消")
            try:
                self._save()
            except OSError:
                job.clear()
                job.update(previous)
                if clock is not None:
                    self._clock[job_id] = clock
                raise ApiError(503, "無法寫入篩選佇列，請檢查平台儲存空間") from None
            self._condition.notify_all()
            return self._view(job)

    def get(self, code: str, version: int | None = None, *, include_identity=False) -> dict | None:
        with self._condition:
            jobs = (self._jobs[jid] for jid in reversed(self._latest.get(code, ())))
            job = next((job for job in jobs if version is None or job["version"] == version), None)
            if not job:
                return None
            out = self._view(job)
            if include_identity:
                out.update({k: job.get(k) for k in FINGERPRINT})
            return out

    def active_for(self, code: str) -> bool:
        with self._condition:
            return self._active_for(code)

    def _last_version(self, code, record):
        versions = [self._pruned_versions.get(code), (record or {}).get("version")]
        versions.extend(self._jobs[jid].get("version") for jid in self._latest.get(code, ()))
        return max((v for v in versions if type(v) is int), default=0)

    def recovery(self, code, frozen, record, reasons, submission):
        """One recovery decision per strategy, using the latest attempt even outside recent history."""
        version = frozen.get("version")
        with self._condition:
            ids = self._latest.get(code)
            prior = self._jobs[ids[-1]] if ids else {}
            if type(version) is not int or version < 1 or self._active_for(code) or _record_state(record, frozen) == "current":
                return None
            previous = self._last_version(code, record)
            if not previous or previous > version or frozen.get("legacy_screen"):
                return None
            worker = "local" if frozen.get("local_screen") else "auto"
            if previous < version and not reasons:
                return {"kind": "new_version", "from_version": previous, "worker": worker}
            if prior.get("state") not in ("error", "interrupted"):
                return None
            result = {"kind": "review", "job_id": prior["id"], "from_version": previous}
            if self.owner_fd is not None:
                from .optimize_remote import pending_remote_reservations
                try:
                    outstanding = pending_remote_reservations()
                except (OSError, ValueError):
                    return {**result, "reason": "暫時無法核對工作站的執行紀錄。"}
                if any(key == prior["id"] or (key.startswith("remote:") and kind == "screen"
                       and worker_id == prior.get("worker")) for worker_id, kind, key in outstanding):
                    return {**result, "reason": "正在核對工作站是否已停止，確認後才可重試。"}
            if reasons:
                return {**result, "reason": "；".join(reasons)}
            if (frozen.get("legacy_disposition") == "qualified" and prior.get("version") == version
                    and all(prior.get(k) == frozen.get(k) for k in FINGERPRINT)
                    and "凍結版本沒有兩輪制家族、分類與來源證據" in (prior.get("message") or "")):
                return {**result, "kind": "retry", "worker": worker}
            if (prior.get("version") != version or any(prior.get(k) != frozen.get(k) for k in FINGERPRINT)
                    or (prior.get("rules_submission") or {}).get("snapshot_sha256") != submission["snapshot_sha256"]):
                return {**result, "reason": "凍結內容或篩選規則已變更，請核對策略版本。"}
            message = prior.get("message") or ""
            if message.startswith("拒絕篩選") and not (worker == "local" and "指定本機派工" in message):
                return {**result, "reason": message}
            return {**result, "kind": "retry", "worker": worker}

    def listing(self):
        with self._condition:
            counts = dict.fromkeys(STATES, 0)
            active, recent = [], []
            for job in reversed(self._jobs.values()):
                state = job["state"]
                counts[state] += 1
                if state in ACTIVE:
                    active.append(self._view(job))
                else:
                    recent.append(job)
            active.reverse()
            active.sort(key=lambda job: job["state"] != "running")
            recent.sort(key=lambda job: job["finished"] or "", reverse=True)
            counts["total"] = sum(counts.values())
            if counts["skipped"] == 0:
                counts.pop("skipped")
            return {"jobs": active + [self._view(job) for job in recent[:RECENT]], "summary": counts}

    def _start_proc(self, jid, proc):
        with self._condition:
            if not self._stopping:
                self._procs[jid] = proc
                return
        self._terminate(proc)

    @staticmethod
    def _terminate(proc):
        grouped = False
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            grouped = True
        except (OSError, AttributeError):
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            if not grouped:
                try:
                    proc.kill()
                except OSError:
                    pass
        if grouped:
            # Multiprocessing workers can outlive the CLI process.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    @staticmethod
    def _worker_options(requested, hosts):
        if requested == "local":
            return [("local", "本機")], "等待本機空出運算位置"
        if (requested not in ("auto", "local") and any(
                h.get("id") == requested and h.get("enabled", True) and not h.get("research_enabled", True)
                for h in hosts)):
            return [], f"工作站 {requested} 僅供影子行情運行"
        enabled = [h for h in hosts if h.get("enabled", True) and h.get("research_enabled", True)
                   and h["id"] not in ("auto", "local")]
        connected = [h for h in enabled if h["state"] == "ready"]
        low_memory = [h for h in connected if not admissible(h)]
        ready = [(h["id"], h.get("hostname") or h["id"]) for h in connected if admissible(h)]
        if requested == "auto":
            if ready:
                return ready, "等待已就緒的工作站空出運算位置"
            if low_memory:
                # A connected workstation is only short of memory: wait for it rather than run locally.
                return [], "；".join(_low_memory(h) for h in low_memory)
            if any(h["state"] == "checking" for h in enabled):
                return [], "正在檢查已登記的工作站"
            if any(h["state"] == "paused" for h in enabled):
                return [], "等待 Windows 工作站恢復接收研究任務"
            return [("local", "本機")], "沒有已就緒的工作站，等待本機空出運算位置"
        candidates = [(wid, label) for wid, label in ready if wid == requested]
        if any(h["id"] == requested and h["state"] == "paused" for h in enabled):
            return [], f"工作站 {requested} 暫停接收研究任務"
        blocked = next((h for h in low_memory if h["id"] == requested), None)
        if blocked is not None:
            return [], _low_memory(blocked)
        waiting = f"等待工作站 {requested} 空出運算位置" if candidates else f"等待工作站 {requested} 就緒"
        return candidates, waiting

    def _waiting_options(self, requested, hosts):
        candidates, waiting = self._worker_options(requested, hosts)
        # A workstation whose slot this console holds is busy, even when its probe could not
        # get the worker's reply and so does not report it as ready.
        if (requested not in ("auto", "local") and waiting == f"等待工作站 {requested} 就緒"
                and requested in self.worker_slots.owners()):
            waiting = f"等待工作站 {requested} 空出運算位置"
        return candidates, waiting

    def _a9_auto_workers(self, job):
        """Find registered cache-only workers for a verified A first round, preferring the home worker."""
        if job.get("worker_requested") != "auto":
            return ()
        try:
            from ..data import config as data_config
            from ..screen.core import validate_submission_snapshot, validation_log_path
            cfg = data_config.settings()
            if (cfg.get("screen_v2") or {}).get("remote_a9_enabled") is not True:
                return ()
            submission = validate_submission_snapshot(job.get("rules_submission"))
            if submission["rules"].get("mode") != "v2" or submission["rules"].get("enabled") is not True:
                return ()
            _name, frozen, _record, _reasons = strategy_snapshot(
                self.strategies_dir, job.get("code"), validation_log=validation_log_path(), rules=submission["rules"])
            if (frozen.get("status") != "frozen" or frozen.get("deps_changed")
                    or frozen.get("version") != job.get("version")
                    or frozen.get("sheet_sha256") != job.get("sheet_sha256")
                    or frozen.get("code_sha256") != job.get("code_sha256")):
                return ()
            freeze_path = self.strategies_dir / job["code"] / "凍結.json"
            if freeze_path.is_symlink():
                return ()
            frozen_json = json.loads(freeze_path.read_text(encoding="utf-8"))
            current = frozen_json.get("current") if isinstance(frozen_json, dict) else None
            from ..screen.legacy_review import effective_metadata
            metadata = effective_metadata(self.strategies_dir / job["code"], current, check_sources=True)
            timeframe = _sheet_info(self.strategies_dir / job["code"]).get("timeframe")
            def valid_evidence(value):
                refs = value.get("references") if isinstance(value, dict) else None
                return (isinstance(refs, list) and bool(refs) and all(
                    isinstance(ref, dict) and isinstance(ref.get("uri"), str) and ref["uri"].strip()
                    and isinstance(ref.get("sha256"), str)
                    and re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])
                    for ref in refs))

            if (not isinstance(metadata, dict) or metadata.get("classification") != "A"
                    or not isinstance(metadata.get("family_id"), str)
                    or not valid_evidence(metadata.get("source_evidence"))
                    or not valid_evidence(metadata.get("family_source_evidence"))
                    or metadata["source_evidence"].get("fixed_parameters") is not True
                    or metadata["source_evidence"].get("no_result_driven_edits") is not True
                    or timeframe in (None, "M1")):
                return ()
            home = ((cfg.get("shadow") or {}).get("home_network") or {}).get("worker_id")
            from ..shadow.hosts import load_hosts
            workers = (wid for wid, host in load_hosts(cfg).items()
                       if wid not in ("local", "auto") and host.enabled and host.research_enabled
                       and (host.screen_a_cache_only or (wid == home and host.market_cache_only)))
            return tuple(sorted(workers, key=lambda wid: wid != home))
        except Exception:
            # Queue routing is fail-closed. Any inability to recheck the snapshot
            # leaves the existing automatic path unchanged.
            return ()

    def _dispatch_options(self, job, hosts):
        a9_workers = self._a9_auto_workers(job)
        if a9_workers:
            hosts = sorted((host for host in hosts if host["id"] in a9_workers),
                           key=lambda host: a9_workers.index(host["id"]))
        elif job.get("auto_classification") == "A":
            return [("local", "本機")], "等待本機空出運算位置", ()
        candidates, waiting = self._waiting_options(job["worker_requested"], hosts)
        return candidates, waiting, a9_workers

    def admission_released(self):
        with self._condition:
            self._condition.notify_all()

    def _dispatch_jobs(self, hosts, *, include_remote=True):
        with ExitStack() as admitted:
            self._dispatch_admitted(hosts, include_remote, admitted)

    def _dispatch_admitted(self, hosts, include_remote, admitted):
        """Start queued jobs; the first start takes one bounded work lease for this pass."""
        waiting_changed = False
        probes = {host["id"]: host for host in hosts}
        lease = None if self.admission is not None else True   # None: not yet asked
        for job in self._jobs.values():
            if job["state"] != "queued" or (not include_remote and job["worker_requested"] != "local"):
                continue
            if lease is False:
                if job["message"] != WAITING_FOR_ADMISSION:
                    self._change(job, message=WAITING_FOR_ADMISSION, progress=WAITING_FOR_ADMISSION)
                    waiting_changed = True
                continue
            candidates, waiting, a9_workers = self._dispatch_options(job, hosts)
            a9_pool_refused = False
            for wid, label in candidates:
                if not self.worker_slots.acquire(wid, "screen", job_id=job["id"], probe=probes.get(wid)):
                    if wid in a9_workers and wid not in self.worker_slots.owners():
                        a9_pool_refused = True
                        if not any(candidate_id == "local" for candidate_id, _ in candidates):
                            candidates.append(("local", "本機（A 類工作站容量不足備援）"))
                    continue
                if lease is None:
                    try:
                        admitted.enter_context(self.admission.work_lease("screen-job-dispatch"))
                        lease = True
                    except RuntimeError:     # AdmissionClosed, or unreadable gate state (fails closed)
                        lease = False
                        self.worker_slots.release(wid, "screen", job_id=job["id"])
                        if job["message"] != WAITING_FOR_ADMISSION:
                            self._change(job, message=WAITING_FOR_ADMISSION, progress=WAITING_FOR_ADMISSION)
                            waiting_changed = True
                        break
                previous, clock = copy.deepcopy(job), self._clock.get(job["id"])
                description = (f"{label}，目前沒有可用工作站" if wid == "local"
                               and job["worker_requested"] == "auto" and not a9_pool_refused else label)
                self._change(job, state="running", message=f"篩選正在運行（{description}）",
                             started=_now(), progress="檢查凍結版本", worker=wid, worker_label=label)
                if self.owner_fd is not None:
                    job["supervised"] = True
                thread = threading.Thread(target=self._run_job, args=(job,), daemon=True, name=f"screen-{job['id']}")
                try:
                    self._save()
                    self._clock_stop(job)
                    self._clock_start(job, "run")
                    self._runinfo[job["id"]] = {"admission": None, "gate": None}
                    self._workers[job["id"]] = thread
                    thread.start()
                except (OSError, RuntimeError):
                    self._workers.pop(job["id"], None)
                    self._runinfo.pop(job["id"], None)
                    job.clear()
                    job.update(previous)
                    if clock is not None:
                        self._clock[job["id"]] = clock
                    self.worker_slots.release(wid, "screen", job_id=job["id"])
                    raise
                break
            else:
                if a9_pool_refused:
                    waiting = "A 類工作站容量不足，等待可用運算位置"
                if job["message"] == waiting:
                    continue
                self._change(job, message=waiting, progress=waiting)
                waiting_changed = True
        if waiting_changed:
            self._save()

    def _refresh_waiting(self, hosts):
        """Update remote jobs' waiting message from an inventory without dispatching them.

        Used when the live probe is skipped (every candidate slot owned, or the last probe is
        too recent); dispatch to a workstation still waits for a live probe.
        """
        changed = False
        for job in self._jobs.values():
            if job["state"] != "queued" or job["worker_requested"] == "local":
                continue
            _, waiting, _ = self._dispatch_options(job, hosts)
            if job["message"] != waiting:
                self._change(job, message=waiting, progress=waiting)
                changed = True
        if changed:
            self._save()

    def _probe_needed(self):
        """Whether a live inventory could change any queued job's dispatch (caller holds the lock)."""
        if self._hosts is None:
            return True
        # A dedicated dispatch probe does not update the pool's heartbeat cache. Keep its
        # result until a newer heartbeat arrives, including for a second submission on this host.
        latest = {host["id"]: host for host in self._hosts}
        for host in self._inventory():
            previous = latest.get(host["id"])
            if previous is None or (host.get("last_checked") or "") > (previous.get("last_checked") or ""):
                latest[host["id"]] = host
        hosts = list(latest.values())
        capacities = {}

        def capacity(wid):
            if wid not in capacities:
                capacities[wid] = self.worker_slots.screen_capacity(wid, probe=latest.get(wid))
            return capacities[wid]

        for job in self._jobs.values():
            if job["state"] != "queued" or job["worker_requested"] == "local":
                continue
            candidates, _, a9_workers = self._dispatch_options(job, hosts)
            if not candidates:
                return True
            for wid, _ in candidates:
                current = capacity(wid)
                if current["free_slots"]:
                    return True
                # Memory or worker admission can recover before the running job finishes.
                if wid != "local" and (current["blocked"] or {}).get("reason") in ("memory", "unavailable"):
                    return True
                if wid in a9_workers and current["owner"] is None and capacity("local")["free_slots"]:
                    return True
        return False

    def _work(self):
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._stopping or any(
                        job["state"] == "queued" for job in self._jobs.values()))
                    if self._stopping:
                        return
                    needs_worker = any(job["state"] == "queued" and job["worker_requested"] != "local"
                                       for job in self._jobs.values())
                    due = None
                    if needs_worker and self._probe_needed():
                        due = (0.0 if self._last_probe is None
                               else self._last_probe + self.probe_interval - time.monotonic())
                    if due is None or due > 0:
                        # No live probe now: every candidate slot is owned, or the last probe is
                        # too recent. Jobs pinned to this machine still dispatch immediately.
                        self._dispatch_jobs([], include_remote=False)
                        if due is None and needs_worker and self._hosts is not None:
                            # Probe skipped because every candidate slot is owned: refresh the
                            # waiting text from the inventory cached by the last live probe.
                            # (A merely throttled probe runs within PROBE_INTERVAL and updates it.)
                            self._refresh_waiting(self._hosts)
                        if any(job["state"] == "queued" for job in self._jobs.values()):
                            self._condition.wait(timeout=2 if due is None else min(2, due))
                        continue
                    self._last_probe = time.monotonic()
                hosts = self._inventory(live=True)
                with self._condition:
                    if self._stopping:
                        return
                    self._hosts = hosts
                    self._dispatch_jobs(hosts)
                    if any(job["state"] == "queued" for job in self._jobs.values()):
                        self._condition.wait(timeout=2)
        except (OSError, RuntimeError) as exc:
            # Stop dispatching if a state transition cannot be made durable.
            print(f"篩選佇列無法啟動任務：{exc}", file=sys.stderr)
            with self._condition:
                self._stopping = True

    def _run_job(self, job):
        wid, requeue = job["worker"], None
        try:
            requeue = self._execute(job)
        except OSError as exc:
            print(f"無法保存篩選結果：{exc}", file=sys.stderr)
            with self._condition:
                self._stopping = True
        finally:
            with self._condition:
                self._procs.pop(job["id"], None)
                self._workers.pop(job["id"], None)
                self._runinfo.pop(job["id"], None)
                self.worker_slots.release(wid, "screen", job_id=job["id"])
                # Requeue only after the slot is released, so the job cannot be dispatched
                # again while this thread still owns its worker slot.
                if requeue is not None and job["state"] == "running" and not self._stopping:
                    self._clock_stop(job)
                    count = job.get("admission_requeues", 0) + 1
                    self._change(job, state="queued", admission_requeues=count, worker=None, worker_label=None,
                                 started=None, progress_detail=None, progress="等待工作站記憶體餘量恢復",
                                 message=f"工作站 {wid} 未能開始篩選：{requeue}；"
                                         f"已重新排隊（第 {count}/{MAX_ADMISSION_REQUEUES} 次）")
                    self._clock_start(job, "queue")
                    try:
                        self._save()
                    except OSError as exc:
                        print(f"無法保存篩選佇列：{exc}", file=sys.stderr)
                        self._stopping = True
                self._condition.notify_all()

    def _execute(self, job):
        """Run one job; return a reason when it should go back to the queue, else None."""
        from ..screen.core import legacy_submission_snapshot, validation_log_path, validation_pending_path

        code, jid = job["code"], job["id"]
        job.setdefault("request_id", jid)
        if not isinstance(job.get("rules_submission"), dict):
            # Compatibility for in-process callers and jobs created by an older controller.
            job["rules_submission"] = legacy_submission_snapshot()
        output = None
        result = None
        try:
            from ..operations.batches import BatchOperations
            from ..screen import batch_state
            state_root = self.strategies_dir.parent / ".cache"
            member = BatchOperations.screen_members(state_root).get(code)
            digest = job.get("batch_sha256") or (member or {}).get("batch")
            if batch_state.member_cancelled(member, job) or batch_state.cancellation_requested(state_root, digest):
                with self._condition:
                    if job["state"] == "running":
                        self._finish(job, "cancelled", "批次已取消，此任務已停止", "批次已取消")
                        self._save()
                return None
            if digest:
                job["batch_sha256"] = digest
            validation_log = validation_log_path()
            _, fz, record, reasons = self._snapshot(
                code, validation_log=validation_log, rules=job["rules_submission"]["rules"])
            if job["version"] != fz.get("version") or any(job[k] != fz[k] for k in FINGERPRINT):
                raise ApiError(409, "排隊後凍結版本或策略文件已改變，請刷新後重新提交")
            if reasons and _record_state(record, fz) != "current":
                raise ApiError(409, "；".join(reasons))
            if _record_state(record, fz) != "current":
                if "review_freeze" in job or (member and "review_freeze" in member):
                    if (not member or member.get("batch") != digest or "review_freeze" not in member
                            or ("review_freeze" in job and job["review_freeze"] != member["review_freeze"])
                            or job["rules_submission"]["rules"]["mode"] != "v2"
                            or not _batch_screen_timeframe(self.strategies_dir / code, member, fz)):
                        raise ApiError(409, "排隊後待覆核批次的原版、來源或校驗狀態已改變，請刷新後重試")
                if job.get("source") == "automatic" and job.get("auto_classification") != fz.get("screen_classification"):
                    raise ApiError(409, "排隊後凍結策略的篩選分類已改變，請核對版本後再送篩")
                with self._condition:
                    if self._stopping:
                        return
                env = {**os.environ, "FX_STRATEGIES_DIR": str(self.strategies_dir), "FX_DATA_DIR": str(self.data_dir),
                       "FX_SCREEN_EXPECTED_VERSION": str(job["version"]),
                       "FX_SCREEN_EXPECTED_SHEET_SHA256": job["sheet_sha256"],
                       "FX_SCREEN_EXPECTED_CODE_SHA256": job["code_sha256"],
                       "FX_SCREEN_WORKER": job["worker"], "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
                if job.get("batch_sha256"):
                    env["FX_SCREEN_BATCH_SHA256"] = job["batch_sha256"]
                if self.owner_fd is not None:
                    env["FX_RESEARCH_SCREEN_JOB"] = jid
                snapshot_path, snapshot_file_sha256 = self._write_submission_snapshot(job)
                argv = [self.python, "-m", "fx", "screen",
                        "--_submission-snapshot-file", str(snapshot_path),
                        "--_submission-snapshot-file-sha256", snapshot_file_sha256,
                        "--_submission-request-id", str(job["request_id"]), code]
                rc, output = self.runner(argv, env, str(self.cwd),
                                         on_start=lambda proc: self._start_proc(jid, proc),
                                         on_progress=lambda value: self._progress(jid, value),
                                         **({"owner_fd": self.owner_fd} if self.runner is _run_screen else {}))
                if rc != 0:
                    with self._condition:
                        refused = (self._runinfo.get(jid) or {}).get("admission")
                    if refused and job["worker"] != "local":
                        raise _Requeue(refused)
                    raise _ScreenFailure(output or f"篩選失敗（返回碼 {rc}）")
                _, fz, record, _ = self._snapshot(
                    code, validation_log=validation_log, rules=job["rules_submission"]["rules"])
                pre_gate = (self._runinfo.get(jid) or {}).get("pregate_skipped")
                if pre_gate is not None:
                    if (job["version"] != fz.get("version") or any(job[k] != fz[k] for k in FINGERPRINT)
                            or pre_gate.get("request_id") != job.get("request_id") or pre_gate.get("code") != code
                            or pre_gate.get("version") != job.get("version")
                            or any(pre_gate.get(k) != job.get(k) for k in FINGERPRINT)):
                        raise RuntimeError("篩選預檢略過標記與排隊請求不符")
                    if _record_state(record, fz) == "current":
                        raise RuntimeError("篩選命令同時回報略過與已有篩選記錄")
                    result = ("skipped", "已跳過（觸發頻率不足）；沒有執行篩選。命令列可使用 --no-pregate 停用預檢。", "已略過")
                elif (job["version"] != fz.get("version") or any(job[k] != fz[k] for k in FINGERPRINT)
                      or _record_state(record, fz) != "current"):
                    raise RuntimeError("篩選命令已結束，但沒有產生請求版本的篩選記錄")
                else:
                    result = ("done", "策略篩選已完成", "完成")
        except _Requeue as refused:
            if isinstance(output, _ScreenOutput):
                output.close()
            try:
                marked = validation_pending_path(validation_log, code, job["sheet_sha256"],
                                                 job["code_sha256"]).is_file()
            except OSError:
                marked = True
            if marked:
                # The run reached the validation segment: never resend it automatically.
                result = ("error", f"工作站未能開始門 5 驗證段：{refused.reason}。驗證段保護記錄已建立，"
                                   "為免重複動用驗證段，沒有自動重新排隊；請先確認工作站狀態", "發生錯誤")
            elif job.get("admission_requeues", 0) >= MAX_ADMISSION_REQUEUES:
                result = ("error", f"工作站記憶體餘量不足，已自動重新排隊 {MAX_ADMISSION_REQUEUES} 次仍未能開始："
                                   f"{refused.reason}。請待工作站資源恢復後重新提交", "發生錯誤")
            else:
                return refused.reason
        except Exception as exc:
            detail = exc.detail if isinstance(exc, _ScreenFailure) else traceback.format_exc()
            result = self._error_result(job, detail, str(exc) or type(exc).__name__)
        else:
            if result is None:
                result = ("done", "策略篩選已完成", "完成")
        if isinstance(output, _ScreenOutput):
            output.close()
        with self._condition:
            if job["state"] == "running":
                diagnostic = result[3] if len(result) > 3 else None
                if diagnostic is not None:
                    job["diagnostic"] = diagnostic
                self._finish(job, *result[:3])
                self._save()
        return None

    def _write_submission_snapshot(self, job):
        """Publish the immutable job snapshot as a hash-checked subprocess input file."""
        cache = self.cwd / ".cache"
        if cache.is_symlink():
            raise OSError("篩選快照目錄不可信")
        directory = cache / "screen-job-snapshots"
        directory.mkdir(parents=True, exist_ok=True)
        if (directory.is_symlink() or directory.resolve() != self.cwd.resolve() / ".cache" / "screen-job-snapshots"):
            raise OSError("篩選快照目錄不可信")
        path = directory / f"{job['id']}.json"
        if path.is_symlink():
            raise OSError("篩選快照不能是符號鏈結")
        from ..screen.entry import encode_rules_snapshot
        body, digest = encode_rules_snapshot(job["rules_submission"])
        fd, temp = tempfile.mkstemp(prefix=f".{job['id']}.", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)
        return path, digest

    def _error_result(self, job, detail, readable=None):
        try:
            diagnostic = self._save_diagnostic(job, detail)
        except OSError:
            diagnostic = None
        message = _failure_message(detail, readable)
        if not diagnostic and message == "篩選失敗，請查看診斷檔":
            message = "篩選失敗，診斷檔無法寫入"
        return "error", message, "發生錯誤", diagnostic

    def _progress(self, jid, value):
        value = str(value)
        with self._condition:
            job = self._jobs.get(jid)
            if self._stopping or not job or job["state"] != "running":
                return
            if value.startswith(TIMING_PREFIX):
                try:
                    phases = json.loads(value[len(TIMING_PREFIX):])["phases"]
                    phases = {k: float(v) for k, v in phases.items()
                              if _TIMING_KEY.fullmatch(k) and type(v) in (int, float) and math.isfinite(v) and v >= 0}
                except (ValueError, TypeError, KeyError, AttributeError):
                    return
                if not phases:
                    return
                self._record_phases(job, phases)
            elif value.startswith(ADMISSION_PREFIX):
                try:
                    detail = json.loads(value[len(ADMISSION_PREFIX):])
                    reason = detail["reason"]
                    if detail["worker"] != job["worker"] or not isinstance(reason, str) or not reason:
                        return
                except (ValueError, TypeError, KeyError):
                    return
                if jid in self._runinfo:
                    self._runinfo[jid]["admission"] = reason[:300]
                return
            elif value.startswith(PREGATE_SKIPPED_PREFIX):
                try:
                    detail = json.loads(value[len(PREGATE_SKIPPED_PREFIX):])
                    if (not isinstance(detail, dict) or not isinstance(detail.get("request_id"), str)
                            or not isinstance(detail.get("code"), str)
                            or type(detail.get("version")) is not int
                            or not isinstance(detail.get("reason"), str)
                            or any(not re.fullmatch(r"[0-9a-f]{64}", detail.get(k, "")) for k in FINGERPRINT)):
                        return
                except (ValueError, TypeError):
                    return
                if jid in self._runinfo:
                    self._runinfo[jid]["pregate_skipped"] = detail
                return
            elif value.startswith(STRUCTURED_PREFIX) and not value.startswith(PROGRESS_PREFIX):
                return
            elif value.startswith(PROGRESS_PREFIX):
                try:
                    detail = json.loads(value[len(PROGRESS_PREFIX):])
                    completed, total = detail["completed"], detail["total"]
                    if (type(completed) is int and type(total) is int and 0 <= completed <= total and total > 0
                            and detail["worker"] == job["worker"]):
                        self._change(job, progress_detail={"completed": completed, "total": total,
                                                          "worker": job["worker"]})
                except (ValueError, TypeError, KeyError):
                    return
            elif value.startswith("門 "):
                gate = _GATE_LABEL.match(value)
                if gate and jid in self._runinfo:
                    self._runinfo[jid]["gate"] = gate.group()
                self._change(job, progress=value[-1000:], progress_detail=None)
            elif job["progress_detail"] is None and not job["progress"].startswith("門 "):
                self._change(job, progress=value[-1000:])
            else:
                return
            try:
                self._save_progress()
            except OSError as exc:
                # Progress is observational. Keep draining the child's output and attempt a
                # durable terminal transition when the child exits.
                print(f"無法保存篩選進度：{exc}", file=sys.stderr)

    def shutdown(self):
        workers, terminators = [], []
        deadline = time.monotonic() + 23
        try:
            with self._condition:
                self._stopping = True
                workers = list(self._workers.values())
                changed = False
                for job in self._jobs.values():
                    if job["state"] == "running":
                        if self.owner_fd is None:
                            self._interrupt(job)
                        else:
                            # Check the final receipt / validation log once recovery owns the flock.
                            self._change(job, state="queued", worker=None, worker_label=None, started=None,
                                         progress_detail=None, progress="等待續跑", message="服務停止，重新啟動後續跑")
                        changed = True
                self._condition.notify_all()
                if self._progress_timer is not None:
                    self._progress_timer.cancel()
                    self._progress_timer = None
                terminators = [threading.Thread(target=self._terminate, args=(proc,), daemon=True)
                               for proc in self._procs.values()]
                for thread in terminators:
                    thread.start()
                if changed:
                    self._save()
        finally:
            for thread in [*terminators, self._worker, *workers]:
                thread.join(timeout=max(0, deadline - time.monotonic()))
            with self._condition:
                if self._state_lock is not None:
                    self._state_lock.close()
                    self._state_lock = None
