"""Screen workers and transport, using a synthetic strategy and M1 series."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
import hashlib
import json
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading

import pandas as pd
import pytest

from fx.data import config
from fx import remote_timeout
from fx.screen import core, remote, runs
from fx.shadow.hosts import Host
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web import optimize_remote

from screen_util import EDGE, freeze_now, make_data, make_strategy


def synthetic_spec(tmp_path, *, boundary=False):
    code_dir = make_strategy(tmp_path / "strategies", "screen_probe")
    (code_dir / "strategy.py").write_text(
        """from fx.backtest.strategy import Close, Open

DEFAULTS = {}

class Strategy:
    def __init__(self):
        self.params = {}

    def on_bar(self, ctx):
        hour = ctx.now.hour
        if ctx.position is None and hour == 8:
            return Open("long", stop=0.5, size_factor=0.5)
        if ctx.position is not None and hour == 9:
            return Close(fraction=0.5)
        if ctx.position is not None and hour == 10:
            return Close()
""", encoding="utf-8")
    freeze_now(code_dir)
    data = tmp_path / "data"
    make_data(data, EDGE, start="2020-12-29", end="2021-01-07")
    segments = config.settings()["segments"] if not boundary else {
        "tune": ["2020-12-29", "2020-12-31"], "validate": ["2020-12-31", "2021-01-04"],
        "holdout": ["2021-01-04", None]}
    system = core.system_sha256()
    return runs.RunSpec(
        code=code_dir.name, code_dir=str(code_dir), symbol="EURUSD", spec=config.symbol("EURUSD"),
        deps_combined=system["deps_combined"], system_combined=system["combined"], timeframe="H1",
        start="2020-12-30T00:00:00+00:00", end="2021-01-01T00:00:00+00:00", params={},
        cost_mode="fixed", spread_pips=1.2, slippage_pips=0.2, lots=1.0, warmup_days=1,
        data_dir=str(data), segments=segments, initial_balance=10000, label="synthetic",
        sheet_sha256=sheet_sha256(code_dir / "規則單.md"), code_sha256=file_sha256(code_dir / "strategy.py"),
    )


def _report(result):
    return {k: v for k, v in result.items() if k != "seconds"}


def _timeout_worker_context():
    return {"python": "3.12.1", "implementation": "CPython", "platform": "Windows-11",
            "runtime_sha256": "a" * 64, "executable": "C:/worker/runtime/python.exe",
            "package_versions": {"numpy": "2.0", "pandas": "2.2", "pyarrow": "18.0", "PyYAML": "6.0"},
            "data_path": "D:/fx/data", "cache_path": "D:/fx/cache",
            "resource_policy": {"enabled": True, "cpu_percent": 5, "memory_mib": 1024,
                                "process_memory_mib": 2048}, "resource_applied": False}


def assert_real_roundtrip(tmp_path, host_id):
    """Manually invoked over registered pinned SSH on disposable synthetic data."""
    spec = synthetic_spec(tmp_path)
    expected = runs.execute(spec)
    assert expected["trades"]
    result = remote.run_remote(remote.assigned_host(host_id), spec, cancel_event=threading.Event())
    assert _report(result) == _report(expected)
    return {"trades": len(result["trades"]), "decisions": result["n_decisions"],
            "scaled_partial": sum(trade["size_factor"] == 0.5 and trade["n_partials"] == 1
                                  for trade in result["trades"])}


@pytest.mark.parametrize(("calibration_fails", "tune"), [(False, False), (True, False), (False, True)])
def test_mock_transport_invokes_real_worker(tmp_path, monkeypatch, capsys, calibration_fails, tune):
    from fx.data import store
    from fx.web import market_prewarm

    spec = synthetic_spec(tmp_path, boundary=True)
    spec = replace(spec, start="2020-12-31T00:00:00+00:00", end="2021-01-04T00:00:00+00:00",
                   cacheable=False, include_trade_costs=True)
    if tune:
        make_data(Path(spec.data_dir), EDGE, start="2020-06-01", end="2020-06-10")
        segments = {"tune": ["2020-06-02", "2020-06-05"], "validate": ["2020-06-05", "2020-06-08"],
                    "holdout": ["2020-06-08", None]}
        spec = replace(spec, start="2020-06-03T00:00:00+00:00", end="2020-06-05T00:00:00+00:00",
                       cacheable=True, segments=segments)
    monkeypatch.setattr(remote.config, "settings", lambda: {"segments": spec.segments})
    host = Host("test-worker", "windows.example", "worker", tmp_path / "identity", tmp_path / "known-hosts")
    monkeypatch.setattr(remote, "load_hosts", lambda _: {host.id: host})
    worker_root = tmp_path / host.remote_root
    cache = worker_root / "cache"
    cache.mkdir(parents=True)
    policy = market_prewarm._windows({"segments": spec.segments, "backtest": {"warmup_days": 1}})
    objects, _ = market_prewarm._objects(spec.data_dir, [spec.symbol], policy, threading.Event())
    for item in objects:
        shutil.copyfile(item.path, cache / f"{item.sha256}.parquet")
    full = store.read_m1(spec.data_dir, spec.symbol, spec.data_years())
    first = pd.Timestamp(spec.start) - pd.Timedelta(days=spec.warmup_days)
    last = pd.Timestamp(spec.end) - pd.Timedelta(minutes=1)
    expected_rows = full[full.time.between(first, last)].reset_index(drop=True)
    copied = []
    cleaned = []
    context = {}
    observed_timeouts = []
    original_estimate = remote_timeout.estimated_decisions
    seeded = set()
    if calibration_fails:
        monkeypatch.setattr(remote_timeout, "fingerprint",
                            lambda *_a, **_k: (_ for _ in ()).throw(OSError("fingerprint failure")))

    def seed_baseline(path, identity, workload):
        if identity and workload and (identity, workload) not in seeded:
            seeded.add((identity, workload))
            for index in range(3):
                decision = {"timeout_seconds": 3600, "sample_count": 0, "estimated_decisions": None,
                            "estimated_compute": None, "estimated_launch": None, "reason": "seed",
                            "capped": False, "identity_match": True}
                remote_timeout.append_row(path, remote_timeout.make_row(
                    run_id=f"baseline-{index}", identity=identity, workload=workload, decision=decision,
                    status="success", stage="verified", n_decisions=100, compute_seconds=8000,
                    launch_seconds=30))
        return original_estimate(path, identity, workload)

    monkeypatch.setattr(remote_timeout, "estimated_decisions", seed_baseline)

    def ps(_host, command, **options):
        if "--context" in command:
            return subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "context": _timeout_worker_context()}), "")
        if "'begin-use'" in command:
            return subprocess.CompletedProcess([], 0, "legacy-worker\n", "")
        if "New-Item -ItemType Directory" in command:
            import re
            relative = re.search(r"jobs\\([a-z0-9-]+)", command).group(1)
            job = worker_root / "jobs" / relative
            job.mkdir(parents=True)
            context["job"] = job
        if "[IO.File]::Move" in command:
            for path in context["job"].glob("*.parquet"):
                path.replace(cache / path.name)
        elif "Get-FileHash" in command:
            import re
            digests = re.findall(r"'([a-f0-9]{64})'", command)
            hits = "\n".join(digest for digest in digests if (cache / f"{digest}.parquet").is_file())
            return subprocess.CompletedProcess([], 0, hits, "")
        if "--screen-manifest-sha256" in command:
            observed_timeouts.append(options["timeout"])
            job = context["job"]
            manifest = job / "manifest.json"
            return subprocess.run([sys.executable, str(job / "optimize_worker.py"), str(manifest),
                                   "--screen-manifest-sha256", file_sha256(manifest)],
                                  capture_output=True, encoding="utf-8", timeout=20)
        return subprocess.CompletedProcess([], 0, "", "")

    def upload(_host, path, remote_path, *args, **kwargs):
        assert not remote_path.endswith(".parquet")
        copied.append(remote_path)
        shutil.copyfile(path, tmp_path / remote_path)

    def download(argv, **kwargs):
        shutil.copyfile(context["job"] / "result.json", argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(optimize_remote, "_ps", ps)
    monkeypatch.setattr(optimize_remote, "_upload", upload)
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", download)
    def cleanup(_host, path, **kwargs):
        job = worker_root / path
        rows = store.read_m1(job / "project" / "data", spec.symbol)
        pd.testing.assert_frame_equal(rows, expected_rows)
        cleaned.append(kwargs)
        shutil.rmtree(job)

    monkeypatch.setattr(optimize_remote, "_remove_workspace", cleanup)

    result = remote.run_remote(host, spec, cancel_event=threading.Event())
    timing = [json.loads(line.removeprefix(remote.TIMING_PREFIX))["phases"]
              for line in capsys.readouterr().out.splitlines() if line.startswith(remote.TIMING_PREFIX)]
    assert len(timing) == 1
    assert {"remote_prepare", "remote_pack", "remote_upload", "remote_launch", "remote_compute",
            "remote_download", "remote_verify", "remote_cleanup"} <= set(timing[0])
    assert all(value >= 0 for value in timing[0].values())
    assert timing[0]["remote_compute"] <= result["seconds"] + 0.001
    assert _report(result) == _report(runs.execute(spec))
    assert result["trades"]
    assert all(trade["size_factor"] == 0.5 and trade["n_partials"] == 1 for trade in result["trades"])
    # A half lot pays $5/pip on a 1.2-pip spread plus two 0.2-pip market slippages.
    n = len(result["trades"])
    assert result["closed_trade_costs"] == pytest.approx({"n_trades": n, "total_usd": n * 8.0})
    assert not any(path.endswith(".parquet") for path in copied)
    assert cleaned == [{"keep_cancel_sentinel": False}]
    cached_end = max(pd.read_parquet(path).time.max() for path in cache.glob("*.parquet"))
    assert cached_end < pd.Timestamp(spec.segments["holdout"][0], tz="UTC")
    if tune:
        assert cached_end > pd.Timestamp(spec.end)
    assert observed_timeouts == ([3600] if calibration_fails else [14400])
    copied.clear()
    result = remote.run_remote(host, spec, cancel_event=threading.Event())
    assert result["trades"]
    assert not any(path.endswith(".parquet") for path in copied)
    assert observed_timeouts == ([3600, 3600] if calibration_fails else [14400, 14400])
    rows = remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
    assert sum(row["status"] == "success" and row["identity_match"] is False for row in rows) == 2


def test_cost_evidence_survives_cache_without_changing_compact_trade_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_SCREEN_WORKER", "local")
    spec = synthetic_spec(tmp_path)
    baseline = replace(spec, include_trade_costs=True)
    cache = tmp_path / "result-cache"
    measured, = runs.run_many([baseline], cache_dir=cache)
    plain = runs.execute(spec)
    assert measured["trades"] == plain["trades"]
    assert measured["closed_trade_costs"]["n_trades"] == len(plain["trades"]) > 0
    assert "closed_trade_costs" not in plain
    assert runs.cache_get(cache, spec) is None

    monkeypatch.setattr(runs, "execute", lambda *_: pytest.fail("expected a cache hit"))
    cached, = runs.run_many([baseline], cache_dir=cache)
    assert cached["cached"] is True
    assert cached["trades"] == measured["trades"]
    assert cached["closed_trade_costs"] == measured["closed_trade_costs"]


def test_worker_rejects_bad_manifest_hash_and_cancel_sentinel(tmp_path):
    bootstrap = Path(optimize_remote.__file__).with_name("optimize_worker.py")
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    isolated = partial(subprocess.run, capture_output=True, encoding="utf-8", timeout=10)
    argv = [sys.executable, str(bootstrap), str(manifest), "--screen-manifest-sha256", "wrong"]
    rejected = isolated(argv)
    assert rejected.returncode and "checksum mismatch" in rejected.stdout
    (tmp_path / "cancel.requested").touch()
    cancelled = isolated(argv)
    assert cancelled.returncode and "checksum mismatch" not in cancelled.stdout
    assert json.loads((tmp_path / "worker.pid.json").read_text())["manifest"] == str(manifest)


def test_remote_holdout_guard_before_ssh(tmp_path, monkeypatch):
    spec = synthetic_spec(tmp_path)
    host = Host("test-worker", "windows.example", "worker", tmp_path / "identity", tmp_path / "known-hosts")
    monkeypatch.setattr(remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(optimize_remote, "_ps", lambda *a, **kw: pytest.fail("unexpected SSH"))
    held_out = replace(spec, start="2024-01-01T00:00:00+00:00", end="2024-01-02T00:00:00+00:00")
    with pytest.raises(ValueError, match="tune"):
        remote.run_remote(host, held_out, cancel_event=threading.Event())
    mismatched = replace(spec, cacheable=False)
    with pytest.raises(ValueError, match="validate"):
        remote.run_remote(host, mismatched, cancel_event=threading.Event())


def test_assignment_reports_actual_cache_and_dispatch_progress(tmp_path, monkeypatch):
    spec = synthetic_spec(tmp_path)
    calls = []
    events = []
    result = {"trades": [], "seconds": 1, "n_rejects": 0, "n_decisions": 0}
    cache = tmp_path / "result-cache"
    runs.cache_put(cache, spec, result)
    missing = replace(spec, slippage_pips=1.0)
    monkeypatch.setenv("FX_SCREEN_WORKER", "office")
    monkeypatch.setattr(remote, "assigned_host", lambda worker: worker)
    monkeypatch.setattr(remote, "run_remote", lambda host, s, **kwargs: (calls.append((host, s)) or result))
    monkeypatch.setattr(runs, "execute", lambda *_: pytest.fail("unexpected local execution"))
    outputs = runs.run_many([spec, missing], cache_dir=cache, progress=events.append)
    progress = [json.loads(line.removeprefix("@screen-progress ")) for line in events
                if line.startswith("@screen-progress ")]
    assert progress == [{"completed": completed, "total": 2, "worker": "office"} for completed in range(3)]
    assert calls == [("office", missing)]
    assert [item["cached"] for item in outputs] == [True, False]


def test_remote_failure_does_not_retry_or_fall_back(tmp_path, monkeypatch):
    spec = replace(synthetic_spec(tmp_path), cacheable=False)
    calls = []
    monkeypatch.setenv("FX_SCREEN_WORKER", "office")
    monkeypatch.setattr(remote, "assigned_host", lambda worker: worker)

    def fail(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("remote failure")

    monkeypatch.setattr(remote, "run_remote", fail)
    monkeypatch.setattr(runs, "execute", lambda *_: pytest.fail("unexpected local execution"))
    with pytest.raises(RuntimeError, match="remote failure"):
        runs.run_many([spec], cache_dir=tmp_path / "result-cache", progress=lambda _: None)
    assert len(calls) == 1


def test_changed_local_data_identity_cannot_cache_remote_result(tmp_path, monkeypatch):
    spec = synthetic_spec(tmp_path)
    cache = tmp_path / "result-cache"
    monkeypatch.setenv("FX_SCREEN_WORKER", "office")
    monkeypatch.setattr(remote, "assigned_host", lambda worker: worker)

    def execute_remote(*args, **kwargs):
        source = Path(spec.data_dir) / "m1" / spec.symbol / "2020.parquet"
        source.unlink()
        return {"trades": [], "seconds": 1}

    monkeypatch.setattr(remote, "run_remote", execute_remote)
    with pytest.raises(RuntimeError, match="行情資料已變更"):
        runs.run_many([spec], cache_dir=cache, progress=lambda _: None)
    assert not cache.exists()


def test_coordinator_signal_requests_bounded_transport_cleanup():
    import os
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(RuntimeError, match="取消"):
        with remote.cancellation() as stop:
            os.kill(os.getpid(), signal.SIGTERM)
            assert stop.is_set()
    assert signal.getsignal(signal.SIGTERM) == previous


def test_cancelled_start_preserves_tombstone_before_pid_exists(tmp_path, monkeypatch):
    from fx.web import market_cache
    monkeypatch.setattr(market_cache, "_existing", lambda _host, items, stop: {item.sha256 for item in items})
    spec = synthetic_spec(tmp_path)
    stop = threading.Event()
    host = Host("test-worker", "windows.example", "worker", tmp_path / "identity", tmp_path / "known-hosts")
    monkeypatch.setattr(remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(optimize_remote, "_upload", lambda *args, **kwargs: None)
    monkeypatch.setattr(optimize_remote, "_record_cancel_uncertain", lambda *args: None)
    monkeypatch.setattr(optimize_remote, "_clear_cancel_uncertain", lambda *args: None)
    calls = []

    def powershell(_, script, **options):
        if "'begin-use'" in script:
            return subprocess.CompletedProcess([], 0, "legacy-worker\n", "")
        if "--screen-manifest-sha256" in script:
            stop.set()
            assert options["on_cancel"]() is True
            raise RuntimeError("cancelled transport")
        if "Stop-Process" in script:
            calls.append("cancel")
            assert script.index("cancel.requested") < script.index("Test-Path -LiteralPath $f")
            assert options["timeout"] == 12
        if "Remove-Item" in script:
            calls.append("cleanup")
            assert "$_.Name -ne 'cancel.requested'" in script
            assert options["timeout"] == 3
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(optimize_remote, "_ps", powershell)
    with pytest.raises(RuntimeError, match="cancelled transport"):
        remote.run_remote(host, spec, cancel_event=stop)
    assert calls == ["cancel", "cleanup"]


def test_result_payload_verifies_transfer_checksum(tmp_path):
    path = tmp_path / "result.json"
    path.write_text('{"manifest_sha256":"test","result":{}}')
    with pytest.raises(ValueError, match="指紋"):
        remote._read_result(path, {"result_sha256": "wrong"}, "test")
    correct_transfer = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="派發"):
        remote._read_result(path, {"result_sha256": correct_transfer}, "different-manifest")


def test_admission_refusal_recognises_only_pre_compute_worker_codes():
    from fx.web import screen_jobs

    assert screen_jobs.TIMING_PREFIX == remote.TIMING_PREFIX
    assert screen_jobs.ADMISSION_PREFIX == remote.ADMISSION_PREFIX
    oom = {"ok": False, "kind": "out_of_memory"}
    assert "8 GiB" in remote.admission_refusal({**oom, "error": (
        "resource policy requires at least 8 GiB free physical and 4 GiB free commit; "
        "metrics unavailable or reserve is insufficient")})
    assert "計算名額" in remote.admission_refusal({**oom, "error": "Windows worker compute slot is busy"})
    assert remote.admission_refusal({**oom, "error": "Windows 可提交記憶體剩餘 900 MiB，調優需要至少 1024 MiB 的餘量。"}) \
        == "工作站可提交記憶體剩餘 900 MiB，需要至少 1024 MiB"
    assert "無法讀取" in remote.admission_refusal({**oom, "error": "Windows 可提交記憶體無法讀取，調優需要至少 1024 MiB 的餘量。"})
    # A MemoryError raised by the backtest itself, or any other failure, is not an admission refusal.
    assert remote.admission_refusal({**oom, "error": "Unable to allocate 2.00 GiB for an array"}) is None
    assert remote.admission_refusal({**oom, "error": ""}) is None
    assert remote.admission_refusal({"ok": False, "kind": "backtest_failed",
                                     "error": "Windows worker compute slot is busy"}) is None
    assert remote.admission_refusal({"ok": True}) is None


def test_worker_admission_refusal_raises_structured_error_and_cleans_up(tmp_path, monkeypatch, capsys):
    from fx.web import market_cache
    spec = synthetic_spec(tmp_path)
    host = Host("test-worker", "windows.example", "worker", tmp_path / "identity", tmp_path / "known-hosts")
    monkeypatch.setattr(remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(market_cache, "_existing", lambda _host, items, stop: {item.sha256 for item in items})
    monkeypatch.setattr(optimize_remote, "_upload", lambda *args, **kwargs: None)
    cleaned = []
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *args, **kwargs: cleaned.append(kwargs))
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable",
                        lambda *a, **k: pytest.fail("refused run must not download a result"))

    def powershell(_, script, **options):
        if "'begin-use'" in script:
            return subprocess.CompletedProcess([], 0, "legacy-worker\n", "")
        if "--screen-manifest-sha256" in script:
            payload = {"ok": False, "kind": "out_of_memory", "error": "Windows worker compute slot is busy"}
            return subprocess.CompletedProcess([], 1, json.dumps(payload) + "\n", "")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(optimize_remote, "_ps", powershell)
    with pytest.raises(remote.AdmissionRefused, match="計算名額"):
        remote.run_remote(host, spec, cancel_event=threading.Event())
    assert cleaned == [{"keep_cancel_sentinel": False}]
    lines = capsys.readouterr().out.splitlines()
    admission = [json.loads(line.removeprefix(remote.ADMISSION_PREFIX)) for line in lines
                 if line.startswith(remote.ADMISSION_PREFIX)]
    assert admission == [{"worker": "test-worker", "reason": "工作站的計算名額正被其他任務佔用"}]
    timing = [line for line in lines if line.startswith(remote.TIMING_PREFIX)]
    assert len(timing) == 1 and "remote_compute" not in timing[0]


@pytest.mark.parametrize("payload,expected_error,expected_stage", [
    ({"ok": False, "kind": "out_of_memory", "error": "Unable to allocate 2 GiB"}, "memory_error", "worker"),
    ({"ok": False, "kind": "backtest_failed", "error": "private detail"}, "failed", "worker"),
])
def test_screen_worker_failure_telemetry_preserves_kind_and_failure_stage(
        tmp_path, monkeypatch, payload, expected_error, expected_stage):
    from fx import remote_timeout
    monkeypatch.setattr(remote_timeout, "telemetry_path", lambda _root: tmp_path / "remote-timeouts.jsonl")

    host, spec = _staged_transport(tmp_path, monkeypatch,
        lambda _script: subprocess.CompletedProcess([], 1, json.dumps(payload), ""))
    with pytest.raises(RuntimeError):
        remote.run_remote(host, spec, cancel_event=threading.Event())
    row, = [item for item in remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
            if item.get("status") != "success"]
    assert row["error_kind"] == expected_error
    assert row["stage"] == expected_stage
    assert "private detail" not in json.dumps(row)


def test_explicit_admission_code_is_used_before_text_fallback():
    explicit = {"ok": False, "kind": "admission_refused", "reason": "slot_busy", "error": "anything"}
    assert remote.admission_code(explicit) == "slot_busy"
    assert remote.admission_refusal(explicit) == "工作站的計算名額正被其他任務佔用"
    commit = {**explicit, "reason": "commit_low",
              "error": "Windows 可提交記憶體剩餘 900 MiB，調優需要至少 1024 MiB 的餘量。"}
    assert remote.admission_refusal(commit) == "工作站可提交記憶體剩餘 900 MiB，需要至少 1024 MiB"
    assert remote.admission_refusal({**explicit, "reason": "physical_low", "error": ""}) == "工作站可用實體記憶體不足"
    assert remote.admission_code({**explicit, "reason": "made_up"}) is None
    assert remote.admission_refusal({**explicit, "reason": "made_up"}) is None
    # Older workers: text fallback still requeues, but carries no machine code.
    legacy = {"ok": False, "kind": "out_of_memory", "error": "Windows worker compute slot is busy"}
    assert remote.admission_code(legacy) is None and "計算名額" in remote.admission_refusal(legacy)


def _staged_transport(tmp_path, monkeypatch, launch, *, end_use=None, stage=None):
    """Patch every transport step around the launch; ``launch(script)`` returns its CompletedProcess."""
    from fx.web import market_cache

    spec = synthetic_spec(tmp_path)
    host = Host("test-worker", "windows.example", "worker", tmp_path / "identity", tmp_path / "known-hosts")
    monkeypatch.setattr(remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(market_cache, "begin_use", lambda *a, **k: True)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *a, **k: None)
    monkeypatch.setattr(market_cache, "stage_objects", stage or (lambda *a, **k: None))
    monkeypatch.setattr(market_cache, "end_use", end_use or (lambda *a, **k: None))
    monkeypatch.setattr(optimize_remote, "_upload", lambda *a, **k: None)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *a, **k: None)
    monkeypatch.setattr(optimize_remote, "_record_cancel_uncertain", lambda *a: None)
    monkeypatch.setattr(optimize_remote, "_clear_cancel_uncertain", lambda *a: None)
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 0, "", ""))

    def powershell(_, script, **options):
        if "--screen-manifest-sha256" in script:
            return launch(script)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(optimize_remote, "_ps", powershell)
    return host, spec


def test_screen_cleanup_failure_preserves_timeout_telemetry(tmp_path, monkeypatch):
    from fx import remote_timeout

    def timeout(_script):
        raise remote.transport.RemoteSSHTimeout("compute deadline")

    host, spec = _staged_transport(tmp_path, monkeypatch, timeout)
    monkeypatch.setattr(remote.transport, "_remove_workspace",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("cleanup unavailable")))
    with pytest.raises(remote.transport.RemoteSSHTimeout, match="compute deadline"):
        remote.run_remote(host, spec, cancel_event=threading.Event())
    row, = remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
    assert row["status"] == "ssh_timeout" and row["stage"] == "worker"
    assert row["cleanup_failed"] is True


def test_timeout_decision_fingerprint_failure_falls_back_without_failing_run(tmp_path, monkeypatch):
    from fx import remote_timeout

    host, spec = _staged_transport(tmp_path, monkeypatch,
        lambda _script: subprocess.CompletedProcess([], 1, json.dumps({"ok": False, "error": "worker error"}), ""))
    monkeypatch.setattr(remote_timeout, "fingerprint", lambda *_a, **_k: (_ for _ in ()).throw(OSError("fingerprint")))
    with pytest.raises(RuntimeError, match="worker error"):
        remote.run_remote(host, spec, cancel_event=threading.Event())
    row, = remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
    assert row["identity"] is None and row["workload"] is None
    assert row["timeout_seconds"] == 3600 and row["stage"] == "worker"


def test_failed_lease_release_keeps_verified_result(tmp_path, monkeypatch, capsys):
    import re

    canned = {"trades": [], "seconds": 0.5, "n_rejects": 0, "n_decisions": 3}

    def launch(script):
        sha = re.search(r"--screen-manifest-sha256 '([0-9a-f]{64})'", script).group(1)
        body = {"ok": True, "manifest_sha256": sha, "result_sha256": "a" * 64}
        return subprocess.CompletedProcess([], 0, json.dumps(body) + "\n", "")

    def end_use(*args, **kwargs):
        raise RuntimeError("工作站 test-worker 無法處理資料快取（job）：工作站程序紀錄不合法")

    host, spec = _staged_transport(tmp_path, monkeypatch, launch, end_use=end_use)
    def download(argv, **kwargs):
        # Model a successful SCP result transfer so the new byte accounting can
        # record an observed size instead of treating the mocked download as 0.
        Path(argv[-1]).write_bytes(b"{}\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", download)
    monkeypatch.setattr(remote, "_read_result", lambda *a: dict(canned))
    assert remote.run_remote(host, spec, cancel_event=threading.Event()) == canned
    out = capsys.readouterr().out
    assert "任務租約未能解除" in out and "工作站程序紀錄不合法" in out


def _identity(spec):
    return (spec.code, spec.sheet_sha256, spec.code_sha256)


def test_failure_before_launch_is_proof_of_not_started(tmp_path, monkeypatch):
    def stage(*args, **kwargs):
        raise RuntimeError("遠端工作站傳檔失敗：OSError")

    host, spec = _staged_transport(tmp_path, monkeypatch, lambda script: pytest.fail("launched"), stage=stage)
    with pytest.raises(RuntimeError, match="傳檔失敗") as raised:
        remote.run_remote(host, spec, cancel_event=threading.Event())
    assert remote.not_started_identity(raised.value) == _identity(spec)


@pytest.mark.parametrize("stdout,returncode", [
    ('{"ok":false,"kind":"admission_refused","reason":"slot_busy","error":"Windows worker compute slot is busy"}\n',
     1),
    ('{"ok":false,"kind":"out_of_memory","error":"Windows worker compute slot is busy"}\n', 1),
    ('{"ok":false,"kind":"admission_refused","reason":"slot_busy","error":"x"}\nstray output\n', 1),
])
def test_refusal_after_launch_is_requeueable_but_never_proof(tmp_path, monkeypatch, capsys, stdout, returncode):
    host, spec = _staged_transport(
        tmp_path, monkeypatch, lambda script: subprocess.CompletedProcess([], returncode, stdout, ""))
    with pytest.raises(remote.AdmissionRefused) as raised:
        remote.run_remote(host, spec, cancel_event=threading.Event())
    # Even the explicit, final-line code arrives after launch: the gate-5 marker must stay.
    assert remote.not_started_identity(raised.value) is None
    assert raised.value.reason == ("slot_busy" if "admission_refused" in stdout else None)
    # Still announced to the queue, which may requeue it when no gate-5 marker exists.
    assert any(line.startswith(remote.ADMISSION_PREFIX) for line in capsys.readouterr().out.splitlines())


def test_failure_after_launch_is_never_proof(tmp_path, monkeypatch):
    def launch(script):
        raise RuntimeError("遠端工作站通訊失敗：TimeoutExpired")

    host, spec = _staged_transport(tmp_path, monkeypatch, launch)
    with pytest.raises(RuntimeError, match="通訊失敗") as raised:
        remote.run_remote(host, spec, cancel_event=threading.Event())
    assert remote.not_started_identity(raised.value) is None


def test_post_result_recheck_compares_only_the_pinned_identity(tmp_path, monkeypatch):
    """Review 2026-12-06 #7: a validation result is never rejected because environment-dependent
    qualification evidence (git, flow state, tuning dirs) is momentarily unverifiable."""
    import inspect
    from fx.screen import remote_worker

    spec = synthetic_spec(tmp_path)
    pinned = remote_worker.frozen_identity(spec)
    assert inspect.getsource(remote._run_remote).count("frozen_identity(") == 1

    def unavailable(*_args, **_kwargs):
        raise OSError("git subprocess timed out")

    monkeypatch.setattr(remote_worker, "frozen_snapshot_bytes", unavailable)
    monkeypatch.setattr(remote_worker, "system_sha256", unavailable)
    assert remote_worker.pinned_identity_unchanged(spec, pinned)
    (Path(spec.code_dir) / "strategy.py").write_text("DEFAULTS = {}\n", encoding="utf-8")
    assert not remote_worker.pinned_identity_unchanged(spec, pinned)
