"""後端自己做的判定：lint（進程內，只解析不執行）、verify / sample（子進程，套沙盒）、freeze；以及按路徑 git 提交。

判定一律由這裡做，不採信代理自己說的「已通過」。
"""
from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from ..data.config import ROOT
from . import sandbox, worker_process

GIT_TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
_git_lock = threading.Lock()
PROC_OUTPUT_LIMIT = 32 * 1024 * 1024
PROC_TAIL_BYTES = 256 * 1024
PROGRESS_LIMIT = 2 * 1024 * 1024
PROC_LINE_LIMIT = 64 * 1024



def _evidence_sha(evidence) -> str:
    import hashlib as _h
    return _h.sha256(json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class ProcToolsError(RuntimeError):
    def __init__(self, outcome: str, message: str):
        super().__init__(message)
        self.outcome = outcome


def lint_summary(code_dir: Path) -> dict:
    from ..stratgen.lint import lint
    rep = lint(Path(code_dir))
    d = rep.as_dict()
    return {"ok": d["ok"], "errors": [f"{e['where']}：{e['message']}" if e["where"] else e["message"] for e in d["errors"]],
            "n_warnings": len(d["warnings"]),
            "warnings": [f"{e['where']}：{e['message']}" if e["where"] else e["message"] for e in d["warnings"]][:50],
            "open_questions": d["open_questions"], "question_levels": d["question_levels"],
            "has_code": d["has_code"], "version": d["version"]}


_PROGRESS_RE = re.compile(r"PROGRESS phase=verify stage=([a-z0-9_]+) event=(start|end)(?: elapsed_seconds=([0-9.]+))?")
STAGE_LABEL = {"lint": "格式檢查", "prepare": "準備數據", "parameter_checks": "參數檢查",
               "full_run_1": "第一次完整回測", "cut_points": "選截斷點", "full_run_2": "第二次完整回測（兼截斷基線）",
               "truncation": "截斷測試", "write_record": "寫校驗記錄"}


def verify_stage_timings(output: str, *, wall_seconds: float | None = None) -> dict:
    """從 verify 的 PROGRESS 行讀出：已完成各階段耗時（秒）、停在哪個階段、該階段大約已進行多久。"""
    done: dict[str, float] = {}
    running = None
    for m in _PROGRESS_RE.finditer(output or ""):
        stage, event, secs = m.groups()
        if event == "start":
            running = stage
        else:
            done[stage] = float(secs) if secs else 0.0
            if running == stage:
                running = None
    running_s = None
    if running is not None and wall_seconds is not None:
        running_s = max(0.0, wall_seconds - sum(done.values()))
    return {"completed": done, "running": running, "running_seconds": running_s}


def verify_stage_summary(stages: dict, *, outcome: str, limit_s: float | None = None) -> str:
    """逾時等非正常結束時放在最前面的一段：停在哪個階段、各已完成階段的耗時。"""
    what = {"timeout": "校驗逾時" + (f"（上限 {limit_s / 60:g} 分鐘，上限不變）" if limit_s else ""),
            "cancelled": "校驗已取消", "output_limit": "校驗輸出超過上限",
            "unexpected_child": "校驗子程序異常結束", "launch_error": "校驗子程序無法啟動"}.get(outcome, f"校驗未完成（{outcome}）")
    run = stages.get("running")
    lines = [what + "：" + (f"停在「{STAGE_LABEL.get(run, run)}」（{run}）階段" if run else "沒有讀到正在進行的階段")
             + (f"，該階段已進行約 {stages['running_seconds']:.0f} 秒" if run and stages.get("running_seconds") is not None else "")
             + "。"]
    done = stages.get("completed") or {}
    if done:
        lines.append("已完成階段耗時：" + "；".join(f"{STAGE_LABEL.get(k, k)}（{k}）{v:.1f} 秒" for k, v in done.items()) + "。")
    if outcome == "timeout" and limit_s:
        full = done.get("full_run_1")
        lines.append("校驗要在上限內跑完兩次完整回測和截斷測試（截斷測試要從頭重跑十來段部分歷史，"
                     "通常是一次完整回測耗時的 3 到 9 倍），所以一次完整回測宜在上限的十五分之一以內"
                     f"（約 {limit_s / 15 / 60:.0f} 分鐘）"
                     + (f"；這次第一次完整回測用了 {full:.0f} 秒，約為上限的 {full / limit_s:.0%}" if full is not None else "")
                     + "。")
    return "\n".join(lines)


class ProcTools:
    """默認實現：verify / sample 在子進程裡跑 `python -m fx strategy …`，外面套沙盒（只准寫這個策略的目錄）。"""

    def __init__(self, *, data_dir: Path | None = None, timeout_s: float = 1800,
                 verify_timeout_s: float = 3600, use_sandbox: bool = True,
                 output_limit_bytes: int = PROC_OUTPUT_LIMIT):
        self.data_dir = data_dir
        self.timeout_s = timeout_s
        self.verify_timeout_s = verify_timeout_s
        self.use_sandbox = use_sandbox
        self.output_limit_bytes = output_limit_bytes
        self._hooks_lock = threading.Lock()
        self._flow_hooks: dict = {}

    def set_flow_hooks(self, **hooks) -> None:
        """Connect runtime progress/cancellation without changing FakeTools' API."""
        with self._hooks_lock:
            self._flow_hooks = dict(hooks)

    def _hook(self, name: str, *args, default=None):
        with self._hooks_lock:
            callback = self._flow_hooks.get(name)
        if not callback:
            return default
        try:
            return callback(*args)
        except Exception:
            return default

    def _argv(self, code_dir: Path, args: list[str]) -> list[str]:
        return [sys.executable, "-P", "-m", "fx", "strategy", *args]

    def lint(self, code_dir: Path) -> dict:
        return lint_summary(code_dir)

    @staticmethod
    def _group_alive(p: subprocess.Popen) -> bool:
        try:
            os.killpg(p.pid, 0)
            return True
        except (ProcessLookupError, PermissionError, AttributeError):
            return False

    @staticmethod
    def _terminate_tree(p: subprocess.Popen, grace_s: float = 2.0) -> None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, AttributeError):
            if p.poll() is None:
                try:
                    p.terminate()
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            try:
                os.killpg(p.pid, 0)
            except (ProcessLookupError, PermissionError, AttributeError):
                break
            if p.poll() is None:
                try:
                    p.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(0.05)
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            if p.poll() is None:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
        p.wait()

    def _run(self, code_dir: Path, args: list[str], *, timeout_s: float | None = None) -> tuple[int, str, str]:
        code_dir = Path(code_dir).resolve()
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR") if os.environ.get(k)}
        env.update({"PATH": "/usr/bin:/bin", "FX_STRATEGIES_DIR": str(code_dir.parent), "PYTHONIOENCODING": "utf-8",
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
                    "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
                    "NUMEXPR_NUM_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1"})
        if self.data_dir:
            env["FX_DATA_DIR"] = str(self.data_dir)
        argv = self._argv(code_dir, args)
        prof = None
        p = None
        completed = False
        threads = []
        if self.use_sandbox:
            fd, prof = tempfile.mkstemp(suffix=".sb", prefix="fx-verify-")
            os.close(fd)
            Path(prof).write_text(sandbox.tool_profile(code_dir, with_data=True, data_dir=self.data_dir), encoding="utf-8")
            argv = sandbox.sandboxed_argv(Path(prof), argv)
        try:
            p = worker_process.launch(argv, cwd=str(code_dir), env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            log_path = self._hook("progress_path", code_dir.name)
            proc_registered_cancel = self._hook("on_start", code_dir.name, p, default=False)
            events: queue.Queue = queue.Queue(maxsize=128)
            sentinels = 0
            buffers = {"stdout": bytearray(), "stderr": bytearray()}
            drain_deadline = None

            def pump(name, pipe):
                try:
                    while True:
                        chunk = os.read(pipe.fileno(), 8192)
                        if not chunk:
                            break
                        events.put((name, chunk))
                finally:
                    events.put((name, None))

            def emit(name: str, raw: bytes, *, final: bool = False):
                buf = buffers[name]
                buf.extend(raw)
                while True:
                    ix = buf.find(b"\n")
                    if ix >= 0:
                        line = bytes(buf[:ix + 1])
                        del buf[:ix + 1]
                    elif len(buf) > PROC_LINE_LIMIT:
                        line = bytes(buf[:PROC_LINE_LIMIT])
                        del buf[:PROC_LINE_LIMIT]
                    elif final and buf:
                        line = bytes(buf)
                        buf.clear()
                    else:
                        break
                    text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    self._append_progress(log_path, name, text)
                    self._hook("on_progress", code_dir.name, text)

            for name, pipe in (("stdout", p.stdout), ("stderr", p.stderr)):
                t = threading.Thread(target=pump, args=(name, pipe), daemon=True)
                t.start()
                threads.append(t)

            captured = bytearray()
            tail = bytearray()
            total = 0
            limited = False
            timed_out = False
            unexpected_child = False
            cancelled = bool(proc_registered_cancel)
            terminate_reason = "cancelled" if cancelled else None
            deadline = time.monotonic() + (self.timeout_s if timeout_s is None else timeout_s)
            if cancelled:
                self._terminate_tree(p)
                drain_deadline = time.monotonic() + 3
            while sentinels < 2 or p.poll() is None:
                if sentinels < 2 and drain_deadline and time.monotonic() >= drain_deadline:
                    break
                if terminate_reason is None and p.poll() is not None and sentinels < 2 and self._group_alive(p):
                    unexpected_child = True
                    terminate_reason = "unexpected_child"
                    self._terminate_tree(p)
                    drain_deadline = time.monotonic() + 3
                if terminate_reason is None:
                    if self._hook("cancelled", code_dir.name, default=False):
                        cancelled = True
                        terminate_reason = "cancelled"
                        self._terminate_tree(p)
                        drain_deadline = time.monotonic() + 3
                    elif time.monotonic() >= deadline:
                        timed_out = True
                        terminate_reason = "timeout"
                        self._terminate_tree(p)
                        drain_deadline = time.monotonic() + 3
                try:
                    name, chunk = events.get(timeout=0.05)
                except queue.Empty:
                    continue
                if chunk is None:
                    sentinels += 1
                    emit(name, b"", final=True)
                    continue
                total += len(chunk)
                tail.extend(chunk)
                if len(tail) > PROC_TAIL_BYTES:
                    del tail[:len(tail) - PROC_TAIL_BYTES]
                if not limited:
                    if len(captured) + len(chunk) <= self.output_limit_bytes:
                        captured.extend(chunk)
                    else:
                        limited = True
                        terminate_reason = "output_limit"
                        self._terminate_tree(p)
                        drain_deadline = time.monotonic() + 3
                emit(name, chunk)
                if sentinels < 2 and drain_deadline and time.monotonic() >= drain_deadline:
                    break

            p.wait()
            for t in threads:
                t.join(timeout=1)
            if p.stdout:
                p.stdout.close()
            if p.stderr:
                p.stderr.close()
            completed = sentinels == 2
            unexpected_child = unexpected_child or self._group_alive(p)
            if cancelled:
                outcome, rc = "cancelled", -2
            elif timed_out:
                outcome, rc = "timeout", -1
            elif limited:
                outcome, rc = "output_limit", -3
            elif unexpected_child or not completed:
                outcome, rc = "unexpected_child", -4
            else:
                outcome, rc = "completed", p.returncode
            if outcome == "completed":
                output = captured.decode("utf-8", errors="replace")
            else:
                prefix = f"{outcome}：子程序已停止並回收；輸出尾段如下\n"
                output = prefix + tail.decode("utf-8", errors="replace")
            return rc, output, outcome
        except OSError as e:
            return -1, f"無法啟動校驗子程序：{e}", "launch_error"
        finally:
            if p is not None:
                self._terminate_tree(p, grace_s=0.25)
                try:
                    p.wait()
                except Exception:
                    pass
                for pipe in (p.stdout, p.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                self._hook("on_finish", code_dir.name, p)
            if prof:
                Path(prof).unlink(missing_ok=True)

    def _append_progress(self, path, stream: str, text: str) -> None:
        if not path:
            return
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = f"[{stream}] {text}\n".encode("utf-8", errors="replace")
        try:
            current = path.stat().st_size if path.exists() else 0
            if current >= PROGRESS_LIMIT:
                return
            if current + len(line) > PROGRESS_LIMIT:
                line = b"[progress capped at 2 MiB]\n"
                if current + len(line) > PROGRESS_LIMIT:
                    return
            with path.open("ab") as f:
                f.write(line)
        except OSError:
            return

    def verify(self, code_dir: Path, start: str, end: str) -> dict:
        started = time.monotonic()
        rc, out, outcome = self._run(code_dir, ["verify", Path(code_dir).name, "--start", start, "--end", end],
                                     timeout_s=self.verify_timeout_s)
        if outcome != "completed":
            stages = verify_stage_timings(out, wall_seconds=time.monotonic() - started)
            tail = "\n".join(out.strip().splitlines()[-25:])
            head = verify_stage_summary(stages, outcome=outcome, limit_s=self.verify_timeout_s)
            return {"passed": False, "n_trades": None, "zero_trades": False,
                    "text": head + "\n輸出尾段：\n" + tail, "checks": [], "outcome": outcome,
                    "stage_timings": stages}
        rec = None
        f = Path(code_dir) / "校驗記錄.json"
        if f.is_file():
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                rec = None
        fresh = rec is not None and rc in (0, 1) and "已寫" in out
        tail = "\n".join(out.strip().splitlines()[-25:])
        if not fresh:
            return {"passed": False, "n_trades": None, "zero_trades": False, "text": tail or f"校驗沒有運行（返回碼 {rc}）",
                    "checks": [], "outcome": "failed"}
        return {"passed": bool(rec.get("passed")), "n_trades": rec.get("n_trades"),
                "zero_trades": bool(rec.get("zero_trades_need_review")), "text": tail,
                "outcome": "completed",
                **({"verification_sizing": rec["verification_sizing"]} if "verification_sizing" in rec else {}),
                # COT 證據可達數 MB，不放進流程狀態；只帶摘要，抽查時從 校驗記錄.json 讀原文並核對摘要
                **({"cot_evidence_sha256": _evidence_sha(rec["cot_evidence"])} if rec.get("cot_evidence") is not None else {}),
                "checks": [{"name": c.get("name"), "passed": c.get("passed"), "detail": c.get("detail")} for c in rec.get("checks") or []],
                "range": [start, end]}

    def sample(self, code_dir: Path, n: int, start: str, end: str) -> Path:
        rc, out, outcome = self._run(code_dir, ["sample", Path(code_dir).name, "--n", str(n), "--start", start, "--end", end])
        if outcome != "completed":
            raise ProcToolsError(outcome, "抽樣子程序" + "\n" + "\n".join(out.strip().splitlines()[-10:]))
        m = re.search(r"已寫 (\S+\.md)", out)
        if rc != 0 or not m:
            raise ProcToolsError("failed", "抽樣沒有成功：" + "\n".join(out.strip().splitlines()[-10:]))
        p = Path(m.group(1))
        if not p.is_absolute():
            p = Path(code_dir) / p
        return p

    @staticmethod
    def freeze_issue(code_dir: Path) -> str | None:
        """詳情頁和入隊前先跑同一套唯讀檢查，落盤時 freeze 仍會再次核對。"""
        from ..stratgen.freeze import freeze_eligibility
        try:
            result = freeze_eligibility(code_dir)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return "凍結資料無法核實，請檢查規則單和校驗記錄"
        return "；".join(result["reasons"]) or None

    def freeze(self, code_dir: Path) -> dict:
        from ..stratgen.freeze import FreezeRefused, freeze
        try:
            rec = freeze(Path(code_dir))
        except FreezeRefused as e:
            raise RuntimeError("不能凍結：" + "；".join(map(str, e.args[0]))) from None
        return {"version": rec.get("version"), "date": rec.get("date")}


def git_commit(code_dir: Path, message: str, *, provider: str = "claude") -> str:
    """`git add strategies/<代號>` 後只提交這個路徑（不 push）。不在 git 倉庫裡 ⟹ 跳過。返回說明。"""
    code_dir = Path(code_dir).resolve()
    with _git_lock:
        try:
            top = subprocess.run(["git", "-C", str(code_dir), "rev-parse", "--show-toplevel"], capture_output=True,
                                 text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return "沒有提交（找不到 git）"
        if top.returncode != 0:
            return "沒有提交（不在 git 倉庫裡）"
        root = Path(top.stdout.strip()).resolve()
        rel = str(code_dir.relative_to(root))
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        r = subprocess.run(["git", "-C", str(root), "add", "--", rel], capture_output=True, text=True, env=env, timeout=60)
        if r.returncode != 0:
            return "沒有提交（git add 失敗：" + r.stderr.strip()[-200:] + "）"
        diff = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--quiet", "--", rel], env=env, timeout=60)
        if diff.returncode == 0:
            return "沒有改動，未提交"
        trailer = "生成工具：Codex CLI" if provider == "codex" else GIT_TRAILER
        msg = message.rstrip() + "\n\n" + trailer + "\n"
        r = subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", msg, "--", rel],
                           capture_output=True, text=True, env=env, timeout=120)
        if r.returncode != 0:
            return "提交失敗：" + (r.stderr or r.stdout).strip()[-300:]
        h = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
        return "已提交 " + h.stdout.strip()
