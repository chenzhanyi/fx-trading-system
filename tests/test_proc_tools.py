import os
import subprocess
import sys
import threading
import time

import pytest

from fx.genflow.flow import Flow, GenConfig
from fx.genflow.tools import ProcTools, ProcToolsError


class ScriptProcTools(ProcTools):
    def _argv(self, code_dir, args):
        return [sys.executable, "-u", "-c", args[0]]


def _tools(tmp_path, **kwargs):
    return ScriptProcTools(use_sandbox=False, **kwargs)


def test_streams_partial_output_and_persists_progress(tmp_path):
    log = tmp_path / "progress.txt"
    tools = _tools(tmp_path)
    tools.set_flow_hooks(progress_path=lambda _code: log)
    rc, out, outcome = tools._run(tmp_path, ["print('first', flush=True); print('second', file=__import__('sys').stderr, flush=True)"])
    assert rc == 0 and outcome == "completed"
    assert "first" in out and "second" in out
    assert "[stdout] first" in log.read_text() and "[stderr] second" in log.read_text()


def test_timeout_preserves_tail_and_reaps_process(tmp_path):
    tools = _tools(tmp_path, timeout_s=0.2)
    started = []
    tools.set_flow_hooks(on_start=lambda _code, p: started.append(p))
    rc, out, outcome = tools._run(tmp_path, ["print('before timeout', flush=True); import time; time.sleep(20)"])
    assert rc == -1 and outcome == "timeout" and "before timeout" in out
    assert started and started[0].poll() is not None


def test_cancel_stops_registered_process_group(tmp_path):
    tools = _tools(tmp_path, timeout_s=10)
    started = threading.Event()
    procs = []
    tools.set_flow_hooks(on_start=lambda _code, p: (procs.append(p), False)[-1],
                         on_progress=lambda _code, line: started.set() if line == "ready" else None,
                         cancelled=lambda _code: started.is_set())
    rc, out, outcome = tools._run(tmp_path, ["print('ready', flush=True); import time; time.sleep(20)"])
    assert rc == -2 and outcome == "cancelled" and "ready" in out
    assert procs and procs[0].poll() is not None


def test_output_limit_is_explicit_failure(tmp_path):
    tools = _tools(tmp_path, output_limit_bytes=128)
    rc, out, outcome = tools._run(tmp_path, ["print('x' * 10000, flush=True)"])
    assert rc == -3 and outcome == "output_limit"
    assert "output_limit" in out


def test_parent_exit_with_descendant_holding_pipe_is_cleaned_up(tmp_path):
    tools = _tools(tmp_path, timeout_s=5)
    script = (
        "import subprocess,sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "print('parent exited', flush=True)"
    )
    start = time.monotonic()
    rc, out, outcome = tools._run(tmp_path, [script])
    assert outcome == "unexpected_child" and rc == -4
    assert "parent exited" in out and time.monotonic() - start < 5


def test_flow_receives_verify_phase_and_persists_step_progress(tmp_path):
    code_dir = tmp_path / "strategy-code"
    code_dir.mkdir()
    log_dir = tmp_path / "logs" / "strategy-code" / "01-verify-test"
    tool = _tools(tmp_path)
    flow = Flow(tmp_path / "strategies", cfg=GenConfig(verify_timeout_minutes=5), tools=tool,
                log_root=tmp_path / "logs", ws_root=tmp_path / "work", start_workers=False, git=False)
    flow._running[code_dir.name] = {"log_dir": str(log_dir), "cancel": False, "proc": None}
    rc, out, outcome = tool._run(code_dir, ["print('PROGRESS phase=verify stage=full_run_1 event=start', flush=True)"])
    assert rc == 0 and outcome == "completed" and "PROGRESS phase=verify" in out
    assert flow._running[code_dir.name]["phase"] == "verify_full_run_1"
    assert "full_run_1" in (log_dir / "progress.txt").read_text()
    flow.shutdown()


def test_exception_during_streaming_still_reaps_process(tmp_path, monkeypatch):
    tools = _tools(tmp_path, timeout_s=10)
    procs = []
    tools.set_flow_hooks(on_start=lambda _code, p: (procs.append(p), False)[1])
    monkeypatch.setattr(tools, "_append_progress", lambda *_: (_ for _ in ()).throw(RuntimeError("logger failed")))
    with pytest.raises(RuntimeError, match="logger failed"):
        tools._run(tmp_path, ["print('start', flush=True); import time; time.sleep(20)"])
    assert procs and procs[0].poll() is not None


@pytest.mark.parametrize("value", [0, -1, 121, float("inf"), float("nan"), True, "60"])
def test_verify_timeout_minutes_has_independent_bounded_setting(value):
    with pytest.raises(ValueError, match="verify_timeout_minutes"):
        GenConfig(verify_timeout_minutes=value)
    assert GenConfig(timeout_minutes=45, verify_timeout_minutes=60).verify_timeout_minutes == 60


def test_gitignore_targets_only_strategy_audit_npz():
    ignored = subprocess.run(["git", "check-ignore", "--no-index", "strategies/demo/抽查/audit.npz"],
                             capture_output=True, text=True)
    generic = subprocess.run(["git", "check-ignore", "--no-index", "strategies/demo/other.npz"],
                             capture_output=True, text=True)
    assert ignored.returncode == 0
    assert generic.returncode == 1


class FixedScriptProcTools(ProcTools):
    script = ""

    def _argv(self, code_dir, args):
        return [sys.executable, "-u", "-c", self.script]


def test_verify_timeout_note_leads_with_running_stage_and_stage_timings(tmp_path):
    tools = FixedScriptProcTools(use_sandbox=False, verify_timeout_s=1.5)
    noise = "\n".join(f"truncation detail {i}" for i in range(60))
    tools.script = (
        "import time\n"
        "for s, e in (('lint', 0.0), ('prepare', 0.222), ('full_run_1', 2510.751), ('cut_points', 0.068)):\n"
        "    print(f'PROGRESS phase=verify stage={s} event=start', flush=True)\n"
        "    print(f'PROGRESS phase=verify stage={s} event=end elapsed_seconds={e}', flush=True)\n"
        "print('PROGRESS phase=verify stage=full_run_2 event=start', flush=True)\n"
        f"print({noise!r}, flush=True)\n"
        "time.sleep(30)\n")
    ver = tools.verify(tmp_path, "2017-01-01", "2020-01-01")
    assert ver["outcome"] == "timeout" and not ver["passed"]
    first = ver["text"].splitlines()[0]
    assert first.startswith("校驗逾時") and "full_run_2" in first and "已進行約" in first
    assert "第一次完整回測（full_run_1）2510.8 秒" in ver["text"].splitlines()[1]
    assert ver["text"].rstrip().endswith("truncation detail 59")          # 保留的是尾段
    assert ver["stage_timings"]["completed"]["full_run_1"] == pytest.approx(2510.751)
    assert ver["stage_timings"]["running"] == "full_run_2"
