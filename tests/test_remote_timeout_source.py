"""A real dispatch timeout produces an approvable, one-shot source row."""
from __future__ import annotations

import threading
import zipfile

import pytest

from fx import remote_timeout
from fx import remote_timeout_approval as approval
from fx.data import config
from fx.screen import remote
from fx.screen.runs import RunSpec
from fx.shadow.hosts import Host
from fx.web import market_cache, optimize_remote


def _worker_context():
    return {
        "python": "3.12.1", "implementation": "CPython", "platform": "Windows-11",
        "runtime_sha256": "a" * 64, "executable": "C:/worker/runtime/python.exe",
        "package_versions": {"numpy": "2.0", "pandas": "2.2", "pyarrow": "18.0", "PyYAML": "6.0"},
        "data_path": "D:/fx/data", "cache_path": "D:/fx/cache",
        "resource_policy": {"enabled": True, "cpu_percent": 5, "memory_mib": 1024,
                            "process_memory_mib": 2048},
        "resource_applied": False,
    }


def test_remote_timeout_source_can_be_previewed_and_approved_once(tmp_path, monkeypatch):
    """Exercise identity preflight, worker timeout telemetry, then approval consumption."""
    monkeypatch.setattr(config, "ROOT", tmp_path)
    spec = RunSpec(
        code="timeout_probe", code_dir=str(tmp_path / "strategy"), sheet_sha256="1" * 64,
        code_sha256="2" * 64, deps_combined="3" * 64, system_combined="4" * 64,
        symbol="EURUSD", spec={}, timeframe="H1", start="2024-01-01T00:00:00+00:00",
        end="2024-01-02T00:00:00+00:00", params={}, cost_mode="fixed", spread_pips=1.2,
        slippage_pips=0.2, lots=1.0, warmup_days=1, data_dir=str(tmp_path / "data"),
        segments={"tune": ["2023-12-31", "2024-01-03"], "validate": ["2024-01-03", "2024-01-04"],
                  "holdout": ["2024-01-04", None]}, initial_balance=10000, cacheable=False,
    )
    host = Host("timeout-worker", "windows.example", "worker", tmp_path / "identity",
                tmp_path / "known-hosts")
    monkeypatch.setattr(remote, "assigned_host", lambda _worker: host)
    monkeypatch.setattr(remote, "validate_spec", lambda *_args: ("2023-12-31", "2024-01-02"))
    monkeypatch.setattr(remote, "frozen_identity", lambda _spec: {"code_sha256": "2" * 64,
                                                                    "freeze_sha256": "5" * 64})
    monkeypatch.setattr(remote.config, "settings", lambda: {"segments": spec.segments})
    monkeypatch.setattr(remote.config, "symbols", lambda: {"EURUSD": {}})
    monkeypatch.setattr(market_cache, "permitted_window", lambda *_args, **_kwargs: None)
    files = [type("DataFile", (), {"size": 123, "manifest_item": lambda self: {"path": "EURUSD/2024.parquet",
                                                                                   "sha256": "6" * 64}})()]
    monkeypatch.setattr(market_cache, "market_objects", lambda *_args, **_kwargs: files)
    monkeypatch.setattr(market_cache, "begin_use", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(market_cache, "stage_objects", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(market_cache, "end_use", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(optimize_remote, "_upload", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(optimize_remote, "_worker_context", lambda *_args, **_kwargs: _worker_context())

    def make_bundle(path, _spec):
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
            info = zipfile.ZipInfo("strategy/strategy.py", date_time=(2020, 1, 1, 0, 0, 0))
            archive.writestr(info, "class Strategy: pass\n")

    monkeypatch.setattr(remote, "_make_bundle", make_bundle)
    observed_timeouts = []

    def simulated_long_compute(_host, command, **options):
        assert "--screen-manifest-sha256" in command
        observed_timeouts.append(options["timeout"])
        raise optimize_remote.RemoteSSHTimeout("simulated long computation timed out")

    monkeypatch.setattr(optimize_remote, "_ps", simulated_long_compute)

    with pytest.raises(optimize_remote.RemoteSSHTimeout, match="simulated long computation"):
        remote.run_remote(host, spec, cancel_event=threading.Event())

    telemetry_path = remote_timeout.telemetry_path(tmp_path)
    row, = remote_timeout.read_rows(telemetry_path)
    assert row["status"] == "ssh_timeout"
    assert row["stage"] == "worker"
    assert row["error_kind"] == "ssh_timeout"
    assert row["timeout_seconds"] == remote_timeout.FALLBACK_TIMEOUT
    assert row["identity_match"] is True  # make_row derives this from the preflight identity.
    assert row["identity"] == remote_timeout.context_identity(host.id, _worker_context())
    assert row["workload"]
    assert row["details"]["worker_id"] == host.id
    assert row["details"]["approval_status"] == "none"
    assert observed_timeouts == [3600]

    candidate = approval.preview(tmp_path, run_id=row["run_id"], timeout_seconds=14400,
                                 reason="integration timeout review")
    assert candidate["source_run_id"] == row["run_id"]
    assert candidate["identity"] == row["identity"]
    assert candidate["workload"] == row["workload"]
    issued = approval.approve(tmp_path, run_id=row["run_id"], timeout_seconds=14400,
                              reason="integration timeout review")
    assert issued["source_run_id"] == row["run_id"]

    with pytest.raises(optimize_remote.RemoteSSHTimeout, match="simulated long computation"):
        remote.run_remote(host, spec, cancel_event=threading.Event())
    assert observed_timeouts == [3600, 14400]

    rows = remote_timeout.read_rows(telemetry_path)
    consumed, = [entry for entry in rows if entry.get("approval_id") == issued["approval_id"]]
    assert consumed["reason"] == "approved_once"
    assert consumed["timeout_seconds"] == 14400
    assert consumed["details"]["approval_status"] == "matched"
    store = approval.list_approvals(approval.approval_path(tmp_path))
    assert len(store) == 1 and store[0]["consumed"] is True
    assert approval.consume(approval.approval_path(tmp_path), row["identity"], row["workload"], "third-run") is None
