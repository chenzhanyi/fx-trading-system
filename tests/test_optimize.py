"""Optimization queue persistence, scope and candidate generation."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from fx.data import config
from fx.stratgen.freeze import current_hashes
from fx.stratgen.lint import lint
from fx.stratgen.verify import verify
from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.web.optimize import make_cases
from fx.web.optimize_manager import Optimizer
from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, edit


def test_auto_samples_timeframes_switches_and_sma():
    params = [
        {"name": "sma", "default": 10, "lo": 2, "hi": 30, "is_int": True},
        {"name": "filter", "default": True, "choices": [False, True]},
    ]
    cases = make_cases(params, ["M15", "H1"], "M15", {"mode": "auto"}, max_cases=8)
    assert cases == make_cases(params, ["M15", "H1"], "M15", {"mode": "auto"}, max_cases=8)
    assert len(cases) == 8
    assert cases[0] == {"baseline": True, "tf": "M15", "params": {"sma": 10, "filter": True}}
    assert any(c["tf"] == "H1" for c in cases)
    assert any(c["params"]["filter"] is False for c in cases)
    assert any(c["params"]["sma"] != 10 for c in cases)
    with pytest.raises(ApiError, match="不在允許"):
        make_cases(params, ["M15"], "M15", {"values": {"filter": [0]}})


def test_switch_survives_strategy_lint_verify_and_optimizer(tmp_path):
    from fx.screen.core import load_target, neighbors
    from fx.stratgen.freeze import freeze

    strategy = copy_demo(tmp_path / "strategies")
    edit(strategy, "- **E1**〔AI補完〕上穿：", "- **E1**〔AI補完〕`enabled` 開啟時才判斷上穿：")
    edit(strategy, "| fast |", "| enabled | true | false–true | 啟用上穿 | 〔AI補完〕 |\n| fast |")
    edit(strategy, "## AI 補完記錄\n", "## AI 補完記錄\n\n- **參數 enabled**（2026-11-10）預設開啟入場。\n")
    edit(strategy, 'DEFAULTS = {', 'TUNING_TIMEFRAMES = ("M15", "H1")\nDEFAULTS = {"enabled": True, ', "strategy.py")
    edit(strategy, "        for name, (lo, hi) in RANGES.items():",
         '        if not isinstance(p["enabled"], bool):\n            raise ValueError("enabled 必須是布林值")\n'
         '        for name, (lo, hi) in RANGES.items():', "strategy.py")
    edit(strategy, '    def on_bar(self, ctx):\n',
         '    def on_bar(self, ctx):\n        if not self.params["enabled"]:\n            return None\n', "strategy.py")
    assert not lint(strategy).errors
    m1 = random_walk_m1(start="2024-03-01", days=5, seed=21)
    result = verify(strategy, "2024-03-04", "2024-03-06", m1=m1, segments=SYNTH_TUNE,
                    spec=config.symbol("EURUSD"), progress=lambda *_: None)
    assert result["passed"]
    freeze(strategy)
    target = load_target(strategy)
    assert any(n["param"] == "enabled" and n["value"] is False for n in neighbors(target.params, 0.1)[0])
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SYNTH_TUNE,
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    try:
        schema = queue.describe(strategy.name)
        assert schema["timeframes"] == ["M15", "H1"]
        assert next(p for p in schema["params"] if p["name"] == "enabled")["choices"] == [False, True]
    finally:
        queue.close()
        jobs.shutdown()


def test_optimizer_shutdown_requeues_interrupted_cases_and_preserves_results(tmp_path):
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SYNTH_TUNE,
              symbols=config.symbols(), registry={})
    app.runs_dir.mkdir(parents=True)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    batch_id = "a" * 12
    batch_dir = queue.root / batch_id
    batch_dir.mkdir(parents=True)
    batch = {"id": batch_id, "strategy": "demo", "worker": None, "status": "running",
             "message": "", "cases": [
                 {"id": "01", "status": "running", "message": ""},
                 {"id": "02", "status": "done", "message": "kept", "run_id": "existing"},
                 {"id": "03", "status": "failed", "message": "historic failure"}]}
    queue._write(batch)
    canceled = threading.Event()

    def active_remote():
        assert queue.stop.wait(2)
        time.sleep(0.05)
        canceled.set()

    active = threading.Thread(target=active_remote)
    active.start()
    queue.batch_threads.add(active)
    try:
        queue.close()
        assert canceled.is_set() and not active.is_alive()
        saved = json.loads((batch_dir / "batch.json").read_text(encoding="utf-8"))
        assert saved["status"] == "queued"
        assert saved["cases"][0]["status"] == "queued"
        assert "已停止" in saved["cases"][0]["message"]
        assert saved["cases"][1]["status"] == "done"
        assert saved["cases"][2]["status"] == "failed"
    finally:
        jobs.shutdown()


def test_queue_resumes_on_assigned_worker_without_local_fallback(tmp_path, monkeypatch):
    from fx.web import optimize_manager, optimize_remote

    strategy = copy_demo(tmp_path / "strategies")
    sheet_hash, code_hash = current_hashes(strategy)
    frozen = {"version": 1, "sheet_sha256": sheet_hash, "code_sha256": code_hash}
    (strategy / "凍結.json").write_text(json.dumps({"current": frozen}), encoding="utf-8")
    st = config.settings()
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=st["segments"],
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    jobs = JobManager(app)
    host = SimpleNamespace(enabled=True)
    online = False
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": host})
    monkeypatch.setattr(optimize_manager, "probe", lambda _, **_k: {"status": "worker_ready" if online else "offline"})
    calls = []
    disconnected = False

    def remote(worker, request, root, run_app, tag, *, cancel_event=None):
        nonlocal online, disconnected
        assert worker is host
        assert run_app is app
        assert current_hashes(root / strategy.name) == (sheet_hash, code_hash)
        assert request["start"] == "2019-01-07"
        calls.append(request["params"]["fast"])
        if request["params"]["fast"] == 11 and not disconnected:
            online = False
            disconnected = True
            raise OSError("connection lost")
        out = app.runs_dir / tag
        out.mkdir()
        (out / "params.json").write_text("{}")
        (out / "summary.json").write_text('{"n_trades":0}')
        return tag

    monkeypatch.setattr(optimize_remote, "run_remote", remote)
    queue = Optimizer(jobs)
    body = {"start": "2019-01-07", "end": "2019-01-09", "worker": "windows-test",
            "values": {"fast": [11]}}
    try:
        with pytest.raises(ApiError, match="只使用調參段"):
            queue.submit(strategy.name, {**body, "end": "2022-01-01"})
        batch = queue.submit(strategy.name, body)
        deadline = time.monotonic() + 5
        while not queue.get(strategy.name, batch["id"])["message"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert queue.get(strategy.name, batch["id"])["status"] == "queued"
        assert not calls and not jobs.list()
        queue.close()
        queue.thread.join(2)
        online = True
        queue = Optimizer(jobs)
        queue.start()
        deadline = time.monotonic() + 5
        while not disconnected and time.monotonic() < deadline:
            time.sleep(0.01)
        while queue.get(strategy.name, batch["id"])["cases"][1]["status"] != "queued" and time.monotonic() < deadline:
            time.sleep(0.01)
        result = queue.get(strategy.name, batch["id"])
        assert result["status"] == "queued"
        assert [case["status"] for case in result["cases"]] == ["done", "queued"]
        online = True
        queue.wake.set()
        while queue.get(strategy.name, batch["id"])["status"] != "done" and time.monotonic() < deadline:
            time.sleep(0.01)
        result = queue.get(strategy.name, batch["id"])
        assert calls == [10, 11, 11]
        assert result["status"] == "done"
        assert result["completed"] == 2
        assert all(case["summary"]["n_trades"] == 0 for case in result["cases"])
        assert not jobs.list()
    finally:
        queue.close()
        jobs.shutdown()


@pytest.mark.parametrize("tag", ["has_underscore", "x" * 33])
def test_remote_optimize_rejects_tags_outside_cli_format_before_ssh(tmp_path, monkeypatch, tag):
    from fx.shadow.hosts import Host
    from fx.web import optimize_remote

    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    monkeypatch.setattr(optimize_remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(optimize_remote, "_ps", lambda *args, **kwargs: pytest.fail("SSH must not run"))

    with pytest.raises(ValueError, match="工作標記格式"):
        optimize_remote.run_remote(host, {}, tmp_path, SimpleNamespace(symbols={}), tag)


def test_remote_cancel_is_bounded_and_checks_process_identity(tmp_path, monkeypatch):
    from fx.shadow.hosts import Host
    from fx.web import optimize_remote

    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    seen = {}
    monkeypatch.setattr(optimize_remote, "_ps", lambda h, script, **kw: (
        seen.update(script=script, kwargs=kw) or SimpleNamespace(returncode=0)))
    assert optimize_remote._cancel_remote(host, "jobs/case-1", "C:\\fx\\jobs\\case-1\\manifest.json",
                                           "C:\\fx\\runtime\\python.exe")
    assert seen["kwargs"]["timeout"] == 12
    assert "Get-CimInstance Win32_Process" in seen["script"]
    assert "$gp.Path" in seen["script"] and "CommandLine" in seen["script"]
    assert "Stop-Process -Id" in seen["script"]
    assert "creation_filetime" in seen["script"] and "TryParse" in seen["script"]
    assert "Start-Sleep -Milliseconds 250" in seen["script"]
    assert "exit 5" in seen["script"]


def test_remote_cancelled_upload_stops_local_transport_without_uncertain_record(tmp_path, monkeypatch):
    import subprocess
    import threading
    from fx.web import optimize_remote

    event = threading.Event()
    created = []

    class Proc:
        returncode = -15
        def __init__(self):
            self.calls = 0
            self.terminated = False
        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                event.set()
                raise subprocess.TimeoutExpired("scp", timeout)
            return "", ""
        def terminate(self):
            self.terminated = True

    proc = Proc()
    monkeypatch.setattr(optimize_remote.subprocess, "Popen", lambda *a, **kw: (created.append(proc) or proc))
    from fx.shadow.hosts import Host
    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    monkeypatch.setattr(Host, "upload_command", lambda *a: ["scp"])
    with pytest.raises(RuntimeError, match="本地傳輸已停止"):
        optimize_remote._upload(host, tmp_path / "input.zip", "remote/path", 30, cancel_event=event)
    assert created == [proc] and proc.terminated


def test_cancelled_remote_operation_before_launch_does_not_spawn(tmp_path, monkeypatch):
    import threading
    from fx.web import optimize_remote

    event = threading.Event()
    event.set()
    monkeypatch.setattr(optimize_remote.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not spawn"))
    with pytest.raises(RuntimeError, match="尚未啟動"):
        optimize_remote._communicate_cancelable(["ssh"], timeout=10, cancel_event=event)


def test_clear_cancel_diagnostic_is_noop_when_parent_directory_is_missing(tmp_path, monkeypatch):
    from fx.web import optimize_remote

    monkeypatch.setattr(optimize_remote, "_CANCEL_DIAGNOSTIC", tmp_path / "missing" / "pending.json")
    optimize_remote._clear_cancel_uncertain("tag")
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize(("stdout", "stderr", "reason"), [
    ("", "", "沒有輸出結果"),
    ("", "#< CLIXML\n<Objs><Obj>PowerShell error</Obj></Objs>", "PowerShell 錯誤輸出"),
    ("noise\n[1,2]", "", "不是有效結果"),
])
def test_remote_worker_invalid_output_saves_bounded_private_diagnostic(
        tmp_path, monkeypatch, stdout, stderr, reason):
    import stat
    from types import SimpleNamespace
    from fx.data import config
    from fx.web import optimize_remote

    monkeypatch.setattr(config, "ROOT", tmp_path)
    result = SimpleNamespace(returncode=1, stdout=stdout, stderr=stderr,
                             args=["ssh", "powershell", "-EncodedCommand", "do-not-store-this"])

    with pytest.raises(RuntimeError, match=reason) as caught:
        optimize_remote._worker_payload(result, tag="opt-batch-29", attempt="abc12345", host_id="windows-office")

    diagnostic = tmp_path / ".cache/worker-diagnostics/opt-batch-29-abc12345.txt"
    assert diagnostic.is_file()
    assert diagnostic.stat().st_size <= 25 * 1024
    assert stat.S_IMODE(diagnostic.stat().st_mode) == 0o600
    assert str(diagnostic.relative_to(tmp_path)) in str(caught.value)
    saved = diagnostic.read_text(encoding="utf-8")
    assert "host=windows-office" in saved
    assert "do-not-store-this" not in saved


def test_remote_worker_diagnostic_redacts_secrets_and_encoded_command(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config
    from fx.web import optimize_remote

    monkeypatch.setattr(config, "ROOT", tmp_path)
    result = SimpleNamespace(returncode=1, stdout="bad output", stderr=(
        'api_key=topsecret {"token":"jsonsecret"} Authorization: Bearer bearersecret '
        '-EncodedCommand abcdef'))

    with pytest.raises(RuntimeError):
        optimize_remote._worker_payload(result, tag="opt-batch-30", attempt="def67890", host_id="windows-office")

    saved = (tmp_path / ".cache/worker-diagnostics/opt-batch-30-def67890.txt").read_text(encoding="utf-8")
    assert all(secret not in saved for secret in ("topsecret", "jsonsecret", "bearersecret", "abcdef"))
    assert saved.count("<redacted>") >= 3


def test_remote_worker_diagnostic_write_failure_preserves_return_code(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config
    from fx.web import optimize_remote

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(optimize_remote, "_save_worker_diagnostic",
                        lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    result = SimpleNamespace(returncode=17, stdout="", stderr="")

    with pytest.raises(RuntimeError, match=r"返回碼 17.*診斷檔無法寫入"):
        optimize_remote._worker_payload(result, tag="opt-batch-31", attempt="ghi24680")


@pytest.mark.parametrize("timeframe", ["M1", "M5", "H4", "D1"])
def test_disk_backtest_matches_full_engine_across_partition_boundaries(tmp_path, timeframe):
    import pandas as pd

    from fx.backtest import CostModel, Sizing, run_backtest
    from fx.backtest.disk_market import run_disk_backtest
    from fx.data import store
    from fx.strategies.ma_cross import MACross

    market = pd.concat([
        random_walk_m1(start="2019-02-25", days=6, seed=3),
        random_walk_m1(start="2019-03-09", days=4, seed=4),
    ], ignore_index=True)
    data, disk = tmp_path / "data", tmp_path / "disk"
    disk.mkdir()
    store.merge_write(data, "EURUSD", market)
    start = pd.Timestamp("2019-02-28", tz="UTC")
    end = pd.Timestamp("2019-03-12 03:17", tz="UTC")
    warm = start - pd.Timedelta(days=3)
    market = store.read_m1(data, "EURUSD")
    market = market.loc[(market.time >= warm) & (market.time + pd.Timedelta(minutes=1) <= end)]
    options = dict(symbol="EURUSD", spec=config.symbol("EURUSD"), timeframe=timeframe,
                   start=start, end=end, cost=CostModel("fixed", 1.2, 0.2),
                   sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                   segments=config.settings()["segments"])
    expected = run_backtest(market, MACross(fast=3, slow=8), **options)
    actual, rows = run_disk_backtest(disk, data, MACross(fast=3, slow=8), warm=warm, **options)
    assert rows == len(market)
    assert actual == expected


def test_memory_error_pauses_batch_and_retry_preserves_other_cases(tmp_path, monkeypatch):
    from fx.web import optimize_manager, optimize_remote

    app = App(tmp_path / "runs", tmp_path / "data", config.settings()["segments"], config.symbols(), {})
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    queue._ensure_thread = lambda: None
    batch_id = "123456abcdef"
    case_request = {"start": "2019-01-01", "end": "2019-01-02"}
    batch = {"id": batch_id, "strategy": "demo", "worker": "windows-test", "status": "queued",
             "cases": [
                 {"id": "01", "status": "done", "message": "", "run_id": "existing"},
                 {"id": "02", "status": "queued", "message": "", "request": case_request},
                 {"id": "03", "status": "queued", "message": "", "request": case_request},
                 {"id": "04", "status": "failed", "message": "invalid parameters"},
             ]}
    (queue.root / batch_id).mkdir(parents=True)
    queue._write(batch)
    host = object()
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": host})
    monkeypatch.setattr(optimize_manager, "probe", lambda _, **_k: {"status": "worker_ready"})
    monkeypatch.setattr(optimize_manager, "freeze_status", lambda _: {"status": "frozen"})
    dispatched = []

    def out_of_memory(host, request, root, app, tag, *, cancel_event=None):
        dispatched.append(tag)
        raise optimize_remote.WorkerMemoryError("Windows 記憶體不足")

    monkeypatch.setattr(optimize_remote, "run_remote", out_of_memory)
    try:
        queue._run_batch(batch)
        paused = queue.get("demo", batch_id)
        assert dispatched == [f"opt-{batch_id}-02"]
        assert paused["status"] == "paused"
        assert paused["can_retry_memory"]
        assert paused["cases"][2]["status"] == "queued"
        retried = queue.retry_memory("demo", batch_id)
        assert retried["status"] == "queued"
        assert [case["status"] for case in retried["cases"]] == ["done", "queued", "queued", "failed"]
        assert retried["cases"][0]["run_id"] == "existing"
    finally:
        queue.close()
        jobs.shutdown()


@pytest.mark.parametrize(("detail", "expected"), [
    ("Windows worker compute slot is busy", "辦公室計算名額已被佔用"),
    ("resource policy requires at least 8 GiB free physical and 4 GiB free commit; reserve is insufficient",
     "低於 8 GiB，或可提交記憶體低於 4 GiB"),
    ("Windows 可提交記憶體剩餘 800 MiB", "Windows 可提交記憶體剩餘 800 MiB"),
])
def test_worker_out_of_memory_details_map_to_actionable_pause_messages(detail, expected):
    from fx.web.optimize_remote import _memory_error_message

    message = _memory_error_message({"kind": "out_of_memory", "error": detail})

    assert message is not None and expected in message
    # Current workers send the same text with the explicit pre-start refusal code.
    explicit = _memory_error_message({"kind": "admission_refused", "reason": "slot_busy", "error": detail})
    assert explicit == message


def test_worker_non_memory_error_is_not_paused_as_resource_failure():
    from fx.web.optimize_remote import _memory_error_message

    assert _memory_error_message({"kind": "backtest_failed", "error": "bad request"}) is None
