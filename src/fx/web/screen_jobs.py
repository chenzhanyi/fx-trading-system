"""Persistent queue for version-bound strategy screening."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .api import ApiError, CODE_RE, _record_state, _sheet_info
from .worker_slots import WorkerSlots

ACTIVE = {"queued", "running"}
STATES = ("queued", "running", "done", "error", "interrupted")
MAX_BATCH = 50
MAX_ACTIVE = 200
RECENT = 100
FINGERPRINT = ("sheet_sha256", "code_sha256")
PROGRESS_PREFIX = "@screen-progress "


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def strategy_snapshot(strategies_dir: Path, code: str, *,
                      validation_log: Path) -> tuple[str, dict, dict | None, list[str]]:
    """Read the freeze and record without importing or executing strategy code."""
    from ..screen.core import RECORD_NAME, read_record, validation_pending_path
    from ..stratgen.freeze import freeze_status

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
        name = _sheet_info(d)["name"] or code
    except (OSError, ValueError, AttributeError):
        raise ApiError(409, "策略凍結資料無法讀取") from None
    record = record if isinstance(record, dict) else None
    reasons = []
    if not (d / "規則單.md").is_file():
        reasons.append("沒有規則單")
    if not (d / "strategy.py").is_file():
        reasons.append("還沒有 strategy.py")
    if fz["status"] != "frozen":
        reasons.append(fz["label"])
    if fz.get("deps_changed"):
        reasons.append("凍結後系統代碼改過，請先 verify 確認成交一致")
    if _record_state(record, fz) == "current":
        reasons.append("目前凍結版本已有篩選記錄")
    elif not reasons and validation_pending_path(
            validation_log, code, fz["sheet_sha256"], fz["code_sha256"]).is_file():
        reasons.append("上一次工作站驗證已開始，結果未確認，請先確認工作站狀態")
    return name, fz, record, reasons


def _run_screen(argv, env, cwd, *, on_start, on_progress):
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True)
    on_start(proc)
    tail = []
    assert proc.stdout is not None
    with proc.stdout:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                if not line.startswith(PROGRESS_PREFIX):
                    tail.append(line)
                    del tail[:-30]
                on_progress(line[-1000:])
    return proc.wait(), "\n".join(tail)


class ScreenJobManager:
    def __init__(self, strategies_dir: Path, data_dir: Path, *, state_dir: Path | None = None,
                 worker_inventory=None, dispatch_inventory=None, worker_slots=None, runner=_run_screen, python=sys.executable,
                 cwd: Path | None = None):
        self.strategies_dir, self.data_dir = Path(strategies_dir), Path(data_dir)
        self.state_path = Path(state_dir) / "jobs.json" if state_dir is not None else None
        self.worker_inventory = worker_inventory or list
        self.dispatch_inventory = dispatch_inventory or self.worker_inventory
        self.worker_slots = worker_slots if worker_slots is not None else WorkerSlots()
        self.runner, self.python = runner, python
        self.cwd = Path(cwd) if cwd else Path(__file__).resolve().parents[3]
        self._condition = threading.Condition()
        self._jobs: dict[str, dict] = {}
        self._latest: dict[str, list[str]] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._stopping = False
        self._state_lock = None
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
                interrupted = False
                for job in payload["jobs"]:
                    if (not CODE_RE.fullmatch(job["code"]) or not re.fullmatch(r"[0-9a-f]{12}", job["id"])
                            or job["state"] not in STATES or job["id"] in self._jobs
                            or any(not re.fullmatch(r"[0-9a-f]{64}", job[k]) for k in FINGERPRINT)):
                        raise ValueError("篩選任務格式錯誤")
                    if job["state"] == "running":
                        self._interrupt(job)
                        interrupted = True
                    self._remember(job)
                if interrupted:
                    self._save()
        except BaseException:
            stream.close()
            raise
        self._state_lock = stream

    def _save(self):
        path = self.state_path
        if path is None:
            return
        fd, temp_path = tempfile.mkstemp(prefix=".jobs-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"schema": 1, "jobs": list(self._jobs.values())}, stream, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, path)
        finally:
            Path(temp_path).unlink(missing_ok=True)

    def _remember(self, job):
        jid = job["id"]
        self._jobs[jid] = job
        self._latest.setdefault(job["code"], []).append(jid)

    @staticmethod
    def _view(job):
        return {k: v.copy() if isinstance(v, dict) else v for k, v in job.items() if k not in FINGERPRINT}

    @staticmethod
    def _change(job, **fields):
        job.update(updated=_now(), **fields)

    def _finish(self, job, state, message, progress):
        self._change(job, state=state, message=message, progress=progress, progress_detail=None, finished=_now())

    def _interrupt(self, job):
        self._finish(job, "interrupted", "平台停止時篩選已中斷，請查看篩選記錄", "篩選已中斷")

    def _active_for(self, code):
        return any(self._jobs[jid]["state"] in ACTIVE for jid in self._latest.get(code, ()))

    def _inventory(self, *, live=False):
        try:
            return (self.dispatch_inventory if live else self.worker_inventory)()
        except (OSError, ValueError):
            return []

    def workers(self):
        hosts = self._inventory()
        owners = self.worker_slots.owners()
        candidates, _ = self._worker_options("auto", hosts)
        rows = [{"id": "auto", "label": "自動選擇", "state": "auto", "enabled": True, "occupancy": None,
                 "available": any(wid not in owners for wid, _ in candidates)},
                {"id": "local", "label": "本機", "state": "busy" if "local" in owners else "local",
                 "enabled": True, "available": "local" not in owners, "occupancy": owners.get("local")}]
        for host in hosts:
            worker = host["id"]
            if worker in ("auto", "local"):
                continue
            enabled = host.get("enabled", True)
            state = "busy" if worker in owners and enabled else host["state"]
            rows.append({"id": worker, "label": host.get("hostname") or worker, "state": state,
                         "enabled": enabled, "available": enabled and state == "ready",
                         "occupancy": owners.get(worker)})
        return rows

    def submit(self, code: str, version: int, worker="auto") -> dict:
        jobs, rejected = self._submit([{"code": code, "version": version}], worker)
        if rejected:
            item = rejected[0]
            raise ApiError(item["http_status"], item["reason"])
        return jobs[0]

    def submit_batch(self, items: list, worker="auto") -> dict:
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
            raise ApiError(400, f"每批請提交 1–{MAX_BATCH} 條策略")
        jobs, rejected = self._submit(items, worker)
        return {"jobs": jobs, "rejected": [
            {k: v for k, v in item.items() if k != "http_status"} for item in rejected
        ]}

    def _submit(self, items, worker):
        from ..screen.core import validation_log_path

        if not isinstance(worker, str):
            raise ApiError(400, "請選擇自動、本機或一台已登記的工作站")
        if worker not in ("auto", "local"):
            entry = next((host for host in self._inventory() if host["id"] == worker), None)
            if entry is None or not entry.get("enabled", True):
                raise ApiError(400, "請選擇已啟用的工作站")
        accepted, rejected = [], []
        validation_log = validation_log_path()
        with self._condition:
            if self._stopping:
                raise ApiError(503, "平台正在停止，暫時不能提交篩選")
            active_count = sum(job["state"] in ACTIVE for job in self._jobs.values())
            accepted_codes = set()
            for index, item in enumerate(items):
                code = item.get("code") if isinstance(item, dict) else None
                version = item.get("version") if isinstance(item, dict) else None
                status = "rejected"
                try:
                    if not isinstance(item, dict) or set(item) != {"code", "version"}:
                        raise ApiError(400, "請提供策略代號和當前凍結版本")
                    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                        raise ApiError(400, "凍結版本須為正整數")
                    name, fz, record, reasons = strategy_snapshot(self.strategies_dir, code, validation_log=validation_log)
                    if version != fz.get("version"):
                        raise ApiError(409, "策略凍結版本已改變，請刷新後重試")
                    if code in accepted_codes or self._active_for(code):
                        status = "skipped"
                        raise ApiError(409, "這條策略已有篩選任務在排隊或運行")
                    if reasons:
                        if _record_state(record, fz) == "current":
                            status = "skipped"
                        raise ApiError(409, "；".join(reasons))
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
                       "progress_detail": None, "worker_requested": worker, "worker": None, "worker_label": None,
                       "created": now, "updated": now, "started": None, "finished": None,
                       **{k: fz[k] for k in FINGERPRINT}}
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
                self._condition.notify_all()
            return [self._view(job) for job in accepted], rejected

    def get(self, code: str, version: int | None = None) -> dict | None:
        with self._condition:
            jobs = (self._jobs[jid] for jid in reversed(self._latest.get(code, ())))
            job = next((job for job in jobs if version is None or job["version"] == version), None)
            return self._view(job) if job else None

    def active_for(self, code: str) -> bool:
        with self._condition:
            return self._active_for(code)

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
        enabled = [h for h in hosts if h.get("enabled", True) and h["id"] not in ("auto", "local")]
        ready = [(h["id"], h.get("hostname") or h["id"]) for h in enabled if h["state"] == "ready"]
        if requested == "auto":
            if ready:
                return ready, "等待已就緒的工作站空出運算位置"
            if any(h["state"] == "checking" for h in enabled):
                return [], "正在檢查已登記的工作站"
            if any(h["state"] == "paused" for h in enabled):
                return [], "等待 Windows 工作站恢復接收研究任務"
            return [("local", "本機")], "沒有已就緒的工作站，等待本機空出運算位置"
        candidates = [(wid, label) for wid, label in ready if wid == requested]
        if any(h["id"] == requested and h["state"] == "paused" for h in enabled):
            return [], f"工作站 {requested} 暫停接收研究任務"
        waiting = f"等待工作站 {requested} 空出運算位置" if candidates else f"等待工作站 {requested} 就緒"
        return candidates, waiting

    def _dispatch_jobs(self, hosts, *, include_remote=True):
        waiting_changed = False
        for job in self._jobs.values():
            if job["state"] != "queued" or (not include_remote and job["worker_requested"] != "local"):
                continue
            candidates, waiting = self._worker_options(job["worker_requested"], hosts)
            for wid, label in candidates:
                if not self.worker_slots.acquire(wid, "screen"):
                    continue
                previous = job.copy()
                description = f"{label}，目前沒有可用工作站" if wid == "local" and job["worker_requested"] == "auto" else label
                self._change(job, state="running", message=f"篩選正在運行（{description}）",
                             started=_now(), progress="檢查凍結版本", worker=wid, worker_label=label)
                thread = threading.Thread(target=self._run_job, args=(job,), daemon=True, name=f"screen-{job['id']}")
                try:
                    self._save()
                    self._workers[job["id"]] = thread
                    thread.start()
                except (OSError, RuntimeError):
                    self._workers.pop(job["id"], None)
                    job.update(previous)
                    self.worker_slots.release(wid, "screen")
                    raise
                break
            else:
                if job["message"] == waiting:
                    continue
                self._change(job, message=waiting, progress=waiting)
                waiting_changed = True
        if waiting_changed:
            self._save()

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
                hosts = self._inventory(live=True) if needs_worker else []
                with self._condition:
                    if self._stopping:
                        return
                    self._dispatch_jobs(hosts, include_remote=needs_worker)
                    if any(job["state"] == "queued" for job in self._jobs.values()):
                        self._condition.wait(timeout=2)
        except (OSError, RuntimeError) as exc:
            # Stop dispatching if a state transition cannot be made durable.
            print(f"篩選佇列無法啟動任務：{exc}", file=sys.stderr)
            with self._condition:
                self._stopping = True

    def _run_job(self, job):
        try:
            self._execute(job)
        except OSError as exc:
            print(f"無法保存篩選結果：{exc}", file=sys.stderr)
            with self._condition:
                self._stopping = True
        finally:
            with self._condition:
                self._procs.pop(job["id"], None)
                self._workers.pop(job["id"], None)
                self.worker_slots.release(job["worker"], "screen")
                self._condition.notify_all()

    def _execute(self, job):
        from ..screen.core import validation_log_path

        code, jid = job["code"], job["id"]
        try:
            validation_log = validation_log_path()
            _, fz, record, reasons = strategy_snapshot(self.strategies_dir, code, validation_log=validation_log)
            if job["version"] != fz.get("version") or any(job[k] != fz[k] for k in FINGERPRINT):
                raise ApiError(409, "排隊後凍結版本或策略文件已改變，請刷新後重新提交")
            if reasons and _record_state(record, fz) != "current":
                raise ApiError(409, "；".join(reasons))
            if _record_state(record, fz) != "current":
                with self._condition:
                    if self._stopping:
                        return
                env = {**os.environ, "FX_STRATEGIES_DIR": str(self.strategies_dir), "FX_DATA_DIR": str(self.data_dir),
                       "FX_SCREEN_EXPECTED_VERSION": str(job["version"]),
                       "FX_SCREEN_EXPECTED_SHEET_SHA256": job["sheet_sha256"],
                       "FX_SCREEN_EXPECTED_CODE_SHA256": job["code_sha256"],
                       "FX_SCREEN_WORKER": job["worker"], "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
                rc, output = self.runner([self.python, "-m", "fx", "screen", code], env, str(self.cwd),
                                         on_start=lambda proc: self._start_proc(jid, proc),
                                         on_progress=lambda value: self._progress(jid, value))
                if rc != 0:
                    raise RuntimeError((output or f"篩選失敗（返回碼 {rc}）")[-3000:])
                _, fz, record, _ = strategy_snapshot(self.strategies_dir, code, validation_log=validation_log)
                if (job["version"] != fz.get("version") or any(job[k] != fz[k] for k in FINGERPRINT)
                        or _record_state(record, fz) != "current"):
                    raise RuntimeError("篩選命令已結束，但沒有產生請求版本的篩選記錄")
        except Exception as exc:
            result = ("error", str(exc) or type(exc).__name__, "發生錯誤")
        else:
            result = ("done", "策略篩選已完成", "完成")
        with self._condition:
            if job["state"] == "running":
                self._finish(job, *result)
                self._save()

    def _progress(self, jid, value):
        value = str(value)
        with self._condition:
            job = self._jobs.get(jid)
            if self._stopping or not job or job["state"] != "running":
                return
            if value.startswith(PROGRESS_PREFIX):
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
                self._change(job, progress=value[-1000:], progress_detail=None)
            elif job["progress_detail"] is None and not job["progress"].startswith("門 "):
                self._change(job, progress=value[-1000:])
            else:
                return
            try:
                self._save()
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
                        self._interrupt(job)
                        changed = True
                self._condition.notify_all()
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
