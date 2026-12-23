import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.inbox import repair_codex as repair


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Substitute a Python child with real pipes; it never starts a provider."""
    harness = SimpleNamespace(program="", calls=[], launched=threading.Event())
    harness.flow = SimpleNamespace(cfg=SimpleNamespace(
        codex_bin="/example/configured-codex", timeout_minutes=0.25, max_output_mb=2,
        provider="claude", codex_model="different-default", codex_effort="low"))
    monkeypatch.setattr(repair, "resolve_codex", lambda name: name)
    monkeypatch.setattr(repair.codex, "role_env", lambda: {"LANG": "en_US.UTF-8"})
    monkeypatch.setattr(repair.tempfile, "tempdir", str(tmp_path))

    def launch(argv, **options):
        proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", harness.program],
                                start_new_session=True, **options)
        workspace = Path(options["cwd"])
        harness.calls.append((argv, workspace, list(workspace.iterdir()), proc))
        harness.launched.set()
        return proc

    monkeypatch.setattr(repair.worker_process, "launch", launch)
    return harness


def test_final_reply_from_stdin_in_empty_read_only_workspace(cli):
    cli.program = """
import json, sys
def emit(event):
    print(json.dumps(event))
emit({"type": "thread.started"})
emit({"type": "turn.started"})
emit({"type": "item.completed", "item": {"type": "reasoning", "text": "private summary"}})
emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "正在處理"}})
text = sys.stdin.buffer.read().decode("utf-8")
emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": text}})
emit({"type": "turn.completed"})
"""
    prompt = "# 測試原稿\n" + "交易規則。\n" * 8000
    assert repair.run_codex(cli.flow, prompt, threading.Event()) == prompt
    (argv, work, initial_files, proc), = cli.calls
    assert proc.returncode == 0 and not work.parent.exists() and initial_files == []
    assert argv[0] == cli.flow.cfg.codex_bin and argv[-2:] == ["--", "-"]
    assert argv[argv.index("--model") + 1] == "gpt-6.3-astra"
    assert 'model_reasoning_effort="high"' in argv and 'model_provider="openai"' in argv
    assert not any("測試原稿" in arg for arg in argv)
    assert {"--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--strict-config"} <= set(argv)
    assert 'permissions.fx-role.filesystem={":root"="deny", ":minimal"="read", ":workspace_roots"={"."="read"}}' in argv
    assert {'approval_policy="never"', 'web_search="disabled"', 'mcp_servers={}',
            'permissions.fx-role.network.enabled=false', 'features.apps=false', 'features.hooks=false',
            'features.multi_agent=false', 'history.persistence="none"'} <= set(argv)
    disabled = {argv[i + 1] for i, flag in enumerate(argv) if flag == "--disable"}
    assert {"shell_tool", "plugins", "unified_exec", "computer_use", "code_mode", "browser_use",
            "multi_agent_v2", "image_generation", "view_image", "request_permissions_tool"} <= disabled
    for setting in ("log_dir=", "sqlite_home="):
        directory = Path(json.loads(next(a.removeprefix(setting) for a in argv if a.startswith(setting))))
        assert directory.parent == work.parent and directory != work


def _program(lines, *, stderr="", rc=0):
    stdout = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
    return (f"import sys\nsys.stdin.buffer.read()\nprint({stdout!r})\n"
            f"print({stderr!r}, file=sys.stderr)\nsys.exit({rc})")


FINAL = {"type": "item.completed", "item": {"type": "agent_message", "text": "# 修正版"}}
DONE = {"type": "turn.completed"}
PRIVATE = "僅供測試的原稿內容"


@pytest.mark.parametrize(("lines", "stderr", "rc", "label", "stop_batch"), [
    ([{"type": "turn.failed", "error": {"message": "usage_limit " + PRIVATE}}], "", 1, "限流", True),
    ([{"type": "error", "message": "rate limit " + PRIVATE}, FINAL, DONE], "", 0, "限流", True),
    ([], "401 invalid token " + PRIVATE, 1, "登入", True),
    ([], "unknown feature " + PRIVATE, 2, "設定", True),
    ([FINAL, DONE], PRIVATE, 1, "服務未完成", True),
    ([FINAL], "", 0, "回覆格式", False),
    ([{"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": PRIVATE}},
      DONE], "", 0, "回覆格式", False),
    ([{"type": "item.completed", "item": {"type": "agent_message", "text": "   "}}, DONE],
     "", 0, "回覆格式", False),
    ([FINAL, DONE, "unparseable " + PRIVATE], "", 0, "回覆格式", False),
    ([{"type": "item.started", "item": {"type": "command_execution", "command": PRIVATE}}, FINAL, DONE],
     "", 0, "使用工具", False),
    ([{"type": "item.completed", "item": {"type": "file_change"}}, FINAL, DONE], "", 0, "使用工具", False),
])
def test_only_completed_tool_free_turn_is_accepted(cli, lines, stderr, rc, label, stop_batch, capfd):
    cli.program = _program(lines, stderr=stderr, rc=rc)
    with pytest.raises(repair.RepairError, match=label) as caught:
        repair.run_codex(cli.flow, PRIVATE, threading.Event())
    assert caught.value.stop_batch is stop_batch and PRIVATE not in str(caught.value)
    assert capfd.readouterr() == ("", "")
    assert len(cli.calls) == 1 and not cli.calls[0][1].parent.exists()


def test_cancelled_before_launch_and_no_other_provider(cli, monkeypatch):
    stop = threading.Event()
    stop.set()
    with pytest.raises(repair.RepairError, match="已停止"):
        repair.run_codex(cli.flow, PRIVATE, stop)
    stop.clear()
    monkeypatch.setattr(repair, "resolve_codex", lambda _: None)
    with pytest.raises(repair.RepairError, match="找不到") as caught:
        repair.run_codex(cli.flow, PRIVATE, stop)
    assert caught.value.stop_batch and not cli.calls


@pytest.mark.parametrize(("setting", "value"), [
    ("codex_bin", {"invalid": PRIVATE}), ("timeout_minutes", float("nan")), ("max_output_mb", -1),
])
def test_invalid_settings_pause_batch_before_launch(cli, setting, value):
    setattr(cli.flow.cfg, setting, value)
    with pytest.raises(repair.RepairError, match="設定") as caught:
        repair.run_codex(cli.flow, PRIVATE, threading.Event())
    assert caught.value.stop_batch and PRIVATE not in str(caught.value) and not cli.calls


@pytest.mark.parametrize("cancel", [False, True])
def test_stalled_stdin_can_timeout_or_stop_and_reaps_process(cli, cancel):
    cli.program = "import time\ntime.sleep(60)"
    stop = threading.Event()
    if cancel:
        def cancel_when_started():
            if cli.launched.wait(2):
                stop.set()
        canceller = threading.Thread(target=cancel_when_started)
        canceller.start()
    else:
        cli.flow.cfg.timeout_minutes = 0.002
    started = time.monotonic()
    try:
        with pytest.raises(repair.RepairError, match="已停止" if cancel else "逾時") as caught:
            repair.run_codex(cli.flow, "原稿" * 50000, stop)
    finally:
        if cancel:
            canceller.join(2)
    assert not caught.value.stop_batch and time.monotonic() - started < 5
    _, work, _, proc = cli.calls[0]
    assert proc.returncode is not None and not work.parent.exists()
    with pytest.raises(ProcessLookupError):
        os.killpg(proc.pid, 0)


def test_cli_does_not_leave_a_descendant_running_after_exit(cli):
    cli.program = """
import os, sys, time
sys.stdin.buffer.read()
if os.fork() == 0:
    time.sleep(60)
else:
    os._exit(0)
"""
    with pytest.raises(repair.RepairError, match="子程序未正常結束") as caught:
        repair.run_codex(cli.flow, PRIVATE, threading.Event())
    assert caught.value.stop_batch
    with pytest.raises(ProcessLookupError):
        os.killpg(cli.calls[0][3].pid, 0)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_output_limit_covers_both_streams_and_unterminated_lines(cli, stream):
    cli.flow.cfg.max_output_mb = 0.001
    cli.program = f"import sys, time\nsys.{stream}.buffer.write(b'x' * 80000)\nsys.{stream}.flush()\ntime.sleep(60)"
    with pytest.raises(repair.RepairError, match="輸出超過上限") as caught:
        repair.run_codex(cli.flow, PRIVATE, threading.Event())
    assert not caught.value.stop_batch and cli.calls[0][3].returncode is not None
    assert not cli.calls[0][1].parent.exists()
