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
from . import sandbox

GIT_TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
_git_lock = threading.Lock()
PROC_OUTPUT_LIMIT = 32 * 1024 * 1024
PROC_TAIL_BYTES = 256 * 1024
PROGRESS_LIMIT = 2 * 1024 * 1024
PROC_LINE_LIMIT = 64 * 1024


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
            p = subprocess.Popen(argv, cwd=str(code_dir), env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                 bufsize=0)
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
        rc, out, outcome = self._run(code_dir, ["verify", Path(code_dir).name, "--start", start, "--end", end],
                                     timeout_s=self.verify_timeout_s)
        if outcome != "completed":
            return {"passed": False, "n_trades": None, "zero_trades": False,
                    "text": "\n".join(out.strip().splitlines()[-25:]), "checks": [], "outcome": outcome}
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
