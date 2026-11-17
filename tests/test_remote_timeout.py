import json
from concurrent.futures import ThreadPoolExecutor

from fx import remote_timeout
from fx.remote_timeout import (FALLBACK_TIMEOUT, MAX_TIMEOUT, append_row, context_identity,
                               decide, estimated_decisions, make_row, read_rows)


def _row(run_id, *, identity="worker-a", workload="same", decisions=100,
         compute=100.0, launch=30.0, capped=False, identity_match=True,
         status="success", timeout=3600):
    decision = {"timeout_seconds": timeout, "sample_count": 3, "estimated_decisions": decisions,
                "estimated_compute": compute, "estimated_launch": launch, "raw_timeout": 350,
                "reason": "calibrated", "capped": capped, "identity_match": identity_match}
    return make_row(run_id=run_id, identity=identity, workload=workload, decision=decision,
                    status=status, stage="verified", n_decisions=decisions,
                    compute_seconds=compute, launch_seconds=launch)


def test_three_exact_samples_enable_formula_and_bounds(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    for i, (compute, launch) in enumerate(((10, 5), (12, 7), (11, 6))):
        append_row(path, _row(str(i), compute=compute, launch=launch))
    d = decide(path, "worker-a", "same", 100)
    assert d["sample_count"] == 3
    assert d["estimated_compute"] == 12
    assert d["estimated_launch"] == 7
    assert d["raw_timeout"] == 151
    assert d["timeout_seconds"] == FALLBACK_TIMEOUT
    assert d["reason"] == "calibrated"

    lower = decide(path, "worker-a", "same", 100)
    assert lower["timeout_seconds"] >= 3600


def test_cap_and_identity_or_workload_changes(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    for i in range(3):
        append_row(path, _row(str(i), compute=8000, launch=10))
    d = decide(path, "worker-a", "same", 100)
    assert d["timeout_seconds"] == MAX_TIMEOUT
    assert d["capped"] is True
    assert d["reason"] == "calibrated_capped"
    # Capped runs cannot become baseline samples, so a second decision falls back.
    for i in range(3, 6):
        append_row(path, _row(str(i), compute=8000, launch=10, capped=True))
    assert decide(path, "worker-a", "same", 100)["sample_count"] == 3
    assert decide(path, "worker-b", "same", 100)["reason"] == "insufficient_samples"
    assert decide(path, "worker-a", "other", 100)["reason"] == "insufficient_samples"
    assert decide(path, "worker-a", "same", 101)["reason"] == "workload_domain_mismatch"


def test_insufficient_bad_missing_zero_and_failed_rows_do_not_train(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    append_row(path, _row("one"))
    assert decide(path, "worker-a", "same", 100)["reason"] == "insufficient_samples"
    append_row(path, _row("zero", decisions=0))
    append_row(path, _row("failure", status="failed"))
    # Rows missing eligibility flags are treated as malformed.
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"schema": 1, "status": "success", "run_id": "bad", "identity": "worker-a",
                            "workload": "same", "n_decisions": 100, "compute_seconds": 1,
                            "launch_seconds": 1, "timeout_seconds": 3600}) + "\n")
        f.write("{broken-json\n")
    assert len(read_rows(path)) == 3
    assert estimated_decisions(path, "worker-a", "same") is None
    assert decide(path, "worker-a", "same", None)["reason"] == "decision_count_unknown"
    assert decide(path, None, "same", 100)["reason"] == "identity_missing"


def test_context_preflight_failure_and_runtime_change_fall_back(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    base = {"python": "3.12", "implementation": "CPython", "platform": "Windows",
            "runtime_sha256": "a" * 64, "resource_policy": {"enabled": True, "cpu_percent": 5,
            "memory_mib": 1024, "process_memory_mib": 2048}, "resource_applied": False,
            "executable": "C:/worker/python.exe", "package_versions": {"numpy": "1", "pandas": "2",
            "pyarrow": "3", "PyYAML": "6"},
            "data_path": "D:/data", "cache_path": "D:/worker/cache"}
    identity = context_identity("worker-a", base)
    assert identity
    changed = dict(base, runtime_sha256="b" * 64)
    assert context_identity("worker-a", changed) != identity
    for i in range(3):
        append_row(path, _row(str(i)))
    assert decide(path, None, "same", 100)["reason"] == "identity_missing"
    assert decide(path, context_identity("worker-a", changed), "same", 100)["reason"] == "insufficient_samples"
    assert decide(path, identity, "same", None)["timeout_seconds"] == FALLBACK_TIMEOUT
    incomplete = dict(base, resource_policy={"enabled": True, "cpu_percent": 0,
                                              "memory_mib": None, "process_memory_mib": 2048})
    assert context_identity("worker-a", incomplete) is None
    incomplete_versions = dict(base, package_versions={"numpy": "1", "pandas": "2",
                                                        "pyarrow": None, "PyYAML": "6"})
    assert context_identity("worker-a", incomplete_versions) is None


def test_corrupt_numeric_values_and_estimate_overflow_fall_back(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    assert remote_positive(10**400) is False
    for i in range(3):
        append_row(path, _row(str(i), compute=8e307, launch=8e307))
    decision = decide(path, "worker-a", "same", 100)
    assert decision["timeout_seconds"] == FALLBACK_TIMEOUT
    assert decision["reason"] == "estimate_overflow"


def test_duplicate_run_ids_and_telemetry_errors_do_not_change_outcome(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.jsonl"
    for _ in range(3):
        append_row(path, _row("same-run"))
    assert decide(path, "worker-a", "same", 100)["sample_count"] == 1
    from fx import remote_timeout
    monkeypatch.setattr(remote_timeout, "append_row", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError()))
    remote_timeout.append_run(path, run_id="x", identity=None, workload=None, decision={},
                              status="failed", stage="complete")


def test_consume_approval_status_and_timeout_fallback_are_observable(tmp_path, monkeypatch, capsys):
    from fx import remote_timeout_approval as approval

    path = tmp_path / "remote-timeouts.jsonl"
    decision = {"timeout_seconds": 7200, "reason": "calibrated", "capped": False}
    no_grant = remote_timeout.consume_approval(path, "a" * 64, "b" * 64, "no-grant", decision)
    assert no_grant["approval_status"] == "none"
    assert no_grant["timeout_seconds"] == 7200

    monkeypatch.setattr(approval, "consume_with_status",
                        lambda *_a: (None, "error:OSError"))
    failed = remote_timeout.consume_approval(path, "a" * 64, "b" * 64, "failed", decision)
    assert failed["approval_status"] == "error:OSError"
    assert failed["timeout_seconds"] == 7200
    assert capsys.readouterr().out.count("未能領用") == 1


def test_consume_approval_corrupt_store_is_logged_and_fails_closed(tmp_path, capsys):
    store = tmp_path / "remote-timeouts.approvals.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{broken", encoding="utf-8")
    decision = {"timeout_seconds": 7200, "reason": "calibrated", "capped": False}
    result = remote_timeout.consume_approval(tmp_path / "remote-timeouts.jsonl",
                                             "a" * 64, "b" * 64, "bad-store", decision)
    assert result["approval_status"] == "error:ValueError"
    assert result["timeout_seconds"] == 7200
    assert "未能領用（ValueError）" in capsys.readouterr().out


def test_append_run_persists_approval_status_in_details(tmp_path):
    path = tmp_path / "remote-timeouts.jsonl"
    decision = {"timeout_seconds": 3600, "reason": "identity_missing", "approval_status": "none"}
    remote_timeout.append_run(path, run_id="run-status", identity=None, workload=None,
                              decision=decision, status="ssh_timeout", stage="worker",
                              error_kind="ssh_timeout", details={"worker_id": "worker-east"})
    row, = remote_timeout.read_rows(path)
    assert row["details"] == {"worker_id": "worker-east", "approval_status": "none"}


def remote_positive(value):
    from fx.remote_timeout import _positive
    return _positive(value)


def test_parallel_append_is_line_safe(tmp_path):
    path = tmp_path / "parallel.jsonl"
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: append_row(path, _row(str(i))), range(80)))
    rows = read_rows(path)
    assert len(rows) == 80
    assert len({row["run_id"] for row in rows}) == 80
