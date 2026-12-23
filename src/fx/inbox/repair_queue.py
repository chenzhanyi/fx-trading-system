"""Low-priority, single-file Codex work. Never dispatch a generation plan from this queue."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from contextlib import nullcontext
from pathlib import Path

from .._atomic import replacement_path
from ..genflow.worker_process import bind_owner
from . import extract, packet, repair_codex, repair_document, repair_source
from .ingest import ReadError
from .plan import PlanError
from .repair_document import RepairRefused

INTERRUPTED = "整理中斷，原稿已保留。確認後可再試一次。"
QUEUED = "已排隊，生成服務可用時會依序整理。"
UNAVAILABLE = "讀不到原稿，請補回可讀的文件再掃描。"
_TERMINAL = {"done", "manual", "failed"}


def _check_status(value, allowed):
    if (not isinstance(value, dict) or value.get("state") not in allowed
            or not isinstance(value.get("message"), str)):
        raise ValueError


def targets(index: dict) -> dict:
    return {repair_source.source_id(f): f for f in index.get("files", ())
            if f.get("role") == "rep" and f.get("kind") == "packet"
            and (not f.get("complete") or not f.get("n_ideas"))}


def _target(index, key):
    rep = targets(index).get(key)
    if not rep or rep.get("repair_invalid"):
        raise RepairRefused(repair_source.CHANGED)
    return rep


def _issues(index, rep):
    issues = [s for i in index["ideas"] if i["path"] == rep["rel"] for s in i["missing"]]
    return list(dict.fromkeys(issues)) or ["原稿未解析到想法清單或正文"]


def _new_evidence(inbox, jobs):
    """An old empty selection may be reconsidered only with demonstrably new source evidence.

    This is a read-only eligibility check. Loading the queue never spends another call on a refusal.
    """
    declined = {key for key, job in jobs.items() if job["state"] == "manual"
                and job["message"] == repair_document.DECLINED and "evidence_version" not in job}
    if not declined:
        return set()
    eligible = set()
    for key, rep in targets(inbox._index or {}).items():
        if key not in declined or rep.get("repair_invalid"):
            continue
        try:
            _, blocks = repair_source.read_input(inbox.directory, rep)
            if repair_document.has_additional_evidence(blocks):
                eligible.add(key)
        except (ReadError, extract.ExtractError, OSError, ValueError, RecursionError):
            continue
    return eligible


class RepairQueue:
    def __init__(self, inbox, path: Path, gate=None):
        self.inbox, self.path, self.gate = inbox, path, gate
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.jobs = {}
        self._recheck = set()
        self.last = None
        self.revision = "0"
        self.unreadable = False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (data["version"] != 1 or not isinstance(data["jobs"], list)
                    or not re.fullmatch(r"[0-9a-f]{32}", data["revision"])):
                raise ValueError
            self.revision = data["revision"]
            self.last = data["last"]
            if self.last is not None:
                _check_status(self.last, _TERMINAL)
            for job in data["jobs"]:
                _check_status(job, _TERMINAL | {"queued", "running"})
                if not re.fullmatch(r"[0-9a-f]{64}", job["id"]) or job["id"] in self.jobs:
                    raise ValueError
                if job["state"] == "running":
                    # Never automatically bill another call after a crash with an unknown outcome.
                    self.last = {"state": "failed", "message": INTERRUPTED}
                    job.update(self.last)
                self.jobs[job["id"]] = job
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self.unreadable = True
            self.jobs.clear()
            self.last = None
            self.revision = "unavailable"
            return
        self._recheck = _new_evidence(inbox, self.jobs)
        if any(j["state"] == "queued" for j in self.jobs.values()):
            self._start()

    def _save(self):
        revision = uuid.uuid4().hex
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with replacement_path(self.path) as tmp, tmp.open("w", encoding="utf-8") as stream:
            json.dump({"version": 1, "revision": revision, "jobs": list(self.jobs.values()),
                       "last": self.last}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        self.revision = revision

    def snapshot(self):
        with self.lock:
            return {"revision": self.revision, "last": self.last,
                    "queued": sum(j["state"] == "queued" for j in self.jobs.values()),
                    "running": sum(j["state"] == "running" for j in self.jobs.values())}

    def _status(self, key):
        if key in self._recheck:
            return dict(id=key, state="available", message="已找到先前未送核的原文依據，可重新整理。")
        return self.jobs.get(key) or dict(id=key, state="available", message="")

    def states(self, index):
        by_path = {}
        with self.lock:
            for key, f in targets(index).items():
                if self.unreadable or f.get("repair_invalid"):
                    row = dict(id=key, state="unavailable", message="整理紀錄無法核對，請檢查原稿及整理紀錄。")
                else:
                    row = self._status(key)
                by_path[f["rel"]] = dict(row)
        return by_path

    def enqueue(self, ids):
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or not all(isinstance(k, str) for k in ids)):
            raise PlanError(400, "請選擇 1 至 100 份待核實原稿。")
        with self.lock:
            if self.stop.is_set() or self.unreadable:
                raise PlanError(503, "原稿整理服務暫不可用，請檢查整理紀錄。")
            valid = targets(self.inbox._index or {})
            if any(k not in valid or valid[k].get("repair_invalid") for k in ids):
                raise PlanError(409, repair_source.CHANGED)
            new = {k: dict(id=k, state="queued", message=QUEUED) for k in ids
                   if self._status(k)["state"] in ("available", "failed", "done")}
            if new:
                before = self.jobs
                self.jobs = {k: v for k, v in before.items() if k not in new and
                             (k in valid or v["state"] in ("running", "queued"))}
                self.jobs.update(new)
                try:
                    self._save()
                except OSError:
                    self.jobs = before
                    raise PlanError(503, "無法保存整理隊列，請檢查磁碟空間。") from None
                self._recheck.difference_update(new)
                self._start()
            return {"accepted": len(new), "skipped": len(ids) - len(new), "repairs": self.snapshot()}

    def _start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._worker, name="inbox-repair", daemon=True)
            self.thread.start()

    def cancel_waiting(self, revision):
        """Only the unstarted jobs visible to this operator. Never stop a generation plan."""
        with self.lock:
            if self.unreadable or self.stop.is_set():
                raise PlanError(503, "整理隊列暫時無法使用。")
            if revision != self.revision:
                raise PlanError(409, "整理進度已變更，請確認最新的等候清單。")
            previous = self.jobs
            self.jobs = {k: j for k, j in previous.items() if j["state"] != "queued"}
            try:
                self._save()
            except OSError:
                self.jobs = previous
                raise PlanError(503, "無法保存取消結果，請檢查磁碟空間。") from None
            return {"cancelled": len(previous) - len(self.jobs), "repairs": self.snapshot()}

    def shutdown(self, timeout=None):
        with self.lock:
            self.stop.set()
            worker = self.thread
        if worker:
            worker.join(timeout)
        return not worker or not worker.is_alive()

    def _worker(self):
        from ..operations.admission import AdmissionClosed

        flow = self.inbox.flow
        bind_owner(getattr(flow, "owner_fd", None))
        while not self.stop.is_set() and not flow._stopping:
            with self.lock:
                job = next((j for j in self.jobs.values() if j["state"] == "queued"), None)
                if job is None:
                    self.thread = None
                    return
            try:
                with flow.background_slot() as reserved:
                    if reserved:
                        with self.gate.work_lease("genflow:inbox-repair") if self.gate else nullcontext():
                            self._process(job)
                        continue
            except AdmissionClosed:
                pass
            except (OSError, RuntimeError):
                # If queue persistence fails, no further paid requests can safely be started.
                with self.lock:
                    self.unreadable = True
                    self.revision = uuid.uuid4().hex
                    self.jobs.clear()
                return
            self.stop.wait(0.5)

    def _process(self, job):
        with self.lock:
            if self.stop.is_set() or self.jobs.get(job["id"]) is not job:
                return
            job.update(state="running", message="正在核對並整理這份原稿。", evidence_version=2)
            self._save()
        stop_batch = False
        try:
            message = self._repair(job["id"])
            state = "done"
        except repair_document.InvalidReply as exc:
            state, message = "failed", str(exc)
        except RepairRefused as exc:
            state, message = "manual", str(exc)
        except (ReadError, extract.ExtractError, FileNotFoundError):
            state, message = "manual", UNAVAILABLE
        except repair_codex.RepairError as exc:
            state, message, stop_batch = "failed", str(exc), exc.stop_batch
        except Exception as exc:
            logging.getLogger(__name__).warning("原稿整理失敗，%s", type(exc).__name__)
            state, message = "failed", "這份原稿未完成整理，請稍後重試。"
        with self.lock:
            self.last = {"state": state, "message": message}
            job.update(self.last)
            if stop_batch:
                for queued in self.jobs.values():
                    if queued["state"] == "queued":
                        queued.update(state="failed", message=message)
            self._save()

    def _repair(self, key):
        inbox = self.inbox
        index = inbox._index or {}
        rep = _target(index, key)
        raw, blocks = repair_source.read_input(inbox.directory, rep)
        prompt = repair_document.build_prompt(blocks, _issues(index, rep))
        if self.stop.is_set() or inbox.flow._stopping:
            raise repair_codex.RepairError(INTERRUPTED)
        reply = repair_codex.run_codex(inbox.flow, prompt, self.stop)
        markdown = repair_document.apply_reply(blocks, reply)
        repair_source.reviewed_packet(blocks, markdown)
        revision = {"source": repair_source.digest(raw), "markdown": repair_source.digest(markdown),
                    "apply": json.loads(reply)["apply"]}
        with inbox._scanning:
            if self.stop.is_set() or inbox.flow._stopping:
                raise repair_codex.RepairError(INTERRUPTED)
            current = _target(inbox._index or {}, key)
            if repair_source.read_input(inbox.directory, current)[0] != raw:
                raise RepairRefused(repair_source.CHANGED)
            return inbox.install_revision(current, raw, markdown, revision)
