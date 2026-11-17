import json
import multiprocessing

import pytest

from fx import remote_timeout
from fx import remote_timeout_approval as approval


IDENTITY = "a" * 64
WORKLOAD = "b" * 64


def _seed(root, run_id="run-1", *, identity=IDENTITY, workload=WORKLOAD,
          status="success", decisions=2, identity_match=True, details=None):
    path = remote_timeout.telemetry_path(root)
    decision = {"timeout_seconds": 3600, "sample_count": 0, "estimated_decisions": None,
                "estimated_compute": None, "estimated_launch": None, "raw_timeout": None,
                "reason": "identity_missing", "capped": False, "identity_match": identity_match}
    remote_timeout.append_row(path, remote_timeout.make_row(
        run_id=run_id, identity=identity, workload=workload, decision=decision,
        status=status, stage="verified", n_decisions=decisions if status == "success" else None,
        compute_seconds=2.0 if status == "success" else None,
        launch_seconds=1.0 if status == "success" else None,
        error_kind="ssh_timeout" if status == "ssh_timeout" else None,
        details=(details if details is not None else
                 {"worker_id": "worker-east", "strategy_key": "trend-v4",
                  "timeframe": "H1", "start": "2024-01-01", "end": "2024-02-01",
                  "api_token": "must-not-persist"})))
    return path


def _worker_consume(args):
    store, identity, workload, run_id = args
    return approval.consume(store, identity, workload, run_id)


def test_issue_and_consume_exact_single_use_grant(tmp_path):
    _seed(tmp_path)
    store = approval.approval_path(tmp_path)
    issued = approval.approve(tmp_path, run_id="run-1", timeout_seconds=14400,
                              reason="operator approval ticket ABC-123")
    assert issued["identity"] == IDENTITY
    assert issued["workload"] == WORKLOAD
    assert issued["source_run_id"] == "run-1"
    assert issued["source"] == {"worker_id": "worker-east", "strategy_key": "trend-v4",
                                "timeframe": "H1", "start": "2024-01-01", "end": "2024-02-01"}
    assert issued["expires_at"] - issued["created_at"] == approval.APPROVAL_TTL_SECONDS

    consumed = approval.consume(store, IDENTITY, WORKLOAD, "new-run-1")
    assert consumed["approval_id"] == issued["approval_id"]
    assert consumed["timeout_seconds"] == 14400
    assert consumed["reason"] == "operator approval ticket ABC-123"
    assert consumed["source_run_id"] == "run-1"
    assert consumed["consumed_by_run_id"] == "new-run-1"
    assert consumed["source"]["worker_id"] == "worker-east"
    assert approval.consume(store, IDENTITY, WORKLOAD, "new-run-1") is None
    assert approval.consume(store, IDENTITY, WORKLOAD, "new-run-2") is None
    assert approval.list_approvals(store)[0]["consumed"] is True


def test_issue_rejects_duplicate_live_identity_workload(tmp_path):
    _seed(tmp_path)
    first = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="first")
    with pytest.raises(ValueError, match="revoke"):
        approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="duplicate")
    grants = approval.list_approvals(approval.approval_path(tmp_path))
    assert [grant["approval_id"] for grant in grants] == [first["approval_id"]]


def test_issue_allows_replacement_after_expiry_or_consumption(tmp_path, monkeypatch):
    _seed(tmp_path)
    first = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="first")
    monkeypatch.setattr(approval.time, "time", lambda: first["expires_at"] + 1)
    second = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="after expiry")
    assert second["approval_id"] != first["approval_id"]
    assert approval.consume(approval.approval_path(tmp_path), IDENTITY, WORKLOAD, "claimed")
    third = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="after consume")
    assert third["approval_id"] not in {first["approval_id"], second["approval_id"]}


@pytest.mark.parametrize("seconds", [True, 3600, 14401, 1.0, 7200.0, "7200"])
def test_issue_rejects_bad_duration_types_and_bounds(tmp_path, seconds):
    _seed(tmp_path)
    with pytest.raises(ValueError):
        approval.approve(tmp_path, run_id="run-1", timeout_seconds=seconds, reason="approved")


def test_source_must_be_unique_and_hash_bound(tmp_path):
    _seed(tmp_path)
    with pytest.raises(ValueError, match="exactly one"):
        approval.approve(tmp_path, run_id="missing", timeout_seconds=7200, reason="approved")
    _seed(tmp_path, run_id="run-1")
    with pytest.raises(ValueError, match="exactly one"):
        approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved")

    _seed(tmp_path, run_id="run-2")
    store = approval.approval_path(tmp_path)
    issued = approval.approve(tmp_path, run_id="run-2", timeout_seconds=7200, reason="approved")
    assert approval.consume(store, "c" * 64, WORKLOAD, "current-run") is None
    assert approval.consume(store, IDENTITY, "d" * 64, "current-run") is None
    assert approval.consume(store, IDENTITY, WORKLOAD, "current-run")
    assert approval.revoke(store, issued["approval_id"]) is False


@pytest.mark.parametrize("kwargs", [
    {"identity": "not-a-sha256"},
    {"details": {"worker_id": "worker-east", "strategy_key": "trend-v4",
                 "timeframe": "H1", "start": "2024-01-01"}},
    {"identity_match": False},
])
def test_source_rejects_invalid_identity_or_missing_preflight_details(tmp_path, kwargs):
    _seed(tmp_path, **kwargs)
    with pytest.raises(ValueError):
        approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved")


@pytest.mark.parametrize("status", ["failed", "ssh_timeout"])
def test_timeout_source_without_decision_count_can_approve_next_matching_run(tmp_path, status):
    _seed(tmp_path, status=status, decisions=None)
    store = approval.approval_path(tmp_path)
    issued = approval.approve(tmp_path, run_id="run-1", timeout_seconds=14400, reason="approved retry")
    assert issued["source_run_id"] == "run-1"
    assert approval.consume(store, IDENTITY, WORKLOAD, "fresh-run-id")["timeout_seconds"] == 14400
    assert approval.consume(store, IDENTITY, WORKLOAD, "another-fresh-run-id") is None


def test_expired_grant_is_not_consumed(tmp_path, monkeypatch):
    _seed(tmp_path)
    issued = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved")
    now = issued["expires_at"] + 1
    monkeypatch.setattr(approval.time, "time", lambda: now)
    assert approval.consume(approval.approval_path(tmp_path), IDENTITY, WORKLOAD, "new-run") is None
    assert approval.list_approvals(approval.approval_path(tmp_path))[0]["consumed"] is False


def test_malformed_store_fails_closed_without_overwrite(tmp_path):
    path = approval.approval_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"schema":true,"grants":[]}', encoding="utf-8")
    before = path.read_bytes()
    assert approval.consume(path, IDENTITY, WORKLOAD, "run-1") is None
    with pytest.raises(ValueError):
        approval.list_approvals(path)
    assert path.read_bytes() == before
    assert approval.consume_with_status(path, IDENTITY, WORKLOAD, "run-1") == (None, "error:ValueError")


@pytest.mark.parametrize("failure_point", ["save", "fsync"])
def test_failed_durable_claim_does_not_return_permission(tmp_path, monkeypatch, failure_point):
    _seed(tmp_path)
    store = approval.approval_path(tmp_path)
    approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved")
    if failure_point == "save":
        monkeypatch.setattr(approval, "_save_store", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
    else:
        monkeypatch.setattr(approval.os, "fsync", lambda *_a, **_k: (_ for _ in ()).throw(OSError("fsync failed")))
    assert approval.consume(store, IDENTITY, WORKLOAD, "current-run") is None
    grant, status = approval.consume_with_status(store, IDENTITY, WORKLOAD, "another-run")
    assert grant is None and status == "error:OSError"
    assert approval.list_approvals(store)[0]["consumed"] is False


def test_legacy_duplicate_live_grants_fail_closed_with_status(tmp_path):
    _seed(tmp_path)
    store = approval.approval_path(tmp_path)
    first = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="first")
    # Emulate a store written by the pre-fix implementation.
    second = dict(approval.list_approvals(store)[0])
    second.update(approval_id="f" * 32, reason="legacy duplicate")
    data = approval._decode_store(store)
    data["grants"].append(second)
    approval._save_store(store, data)
    grant, status = approval.consume_with_status(store, IDENTITY, WORKLOAD, "run-now")
    assert grant is None and status == "error:AmbiguousApproval"
    assert approval.consume(store, IDENTITY, WORKLOAD, "run-now") is None
    assert first["approval_id"] != second["approval_id"]


def test_revoke_only_removes_unused_live_grant(tmp_path):
    _seed(tmp_path)
    store = approval.approval_path(tmp_path)
    issued = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved")
    assert approval.revoke(store, issued["approval_id"]) is True
    assert approval.consume(store, IDENTITY, WORKLOAD, "current-run") is None

    issued = approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved again")
    assert approval.consume(store, IDENTITY, WORKLOAD, "current-run")
    assert approval.revoke(store, issued["approval_id"]) is False


def test_competing_processes_claim_at_most_once(tmp_path):
    _seed(tmp_path)
    store = approval.approval_path(tmp_path)
    approval.approve(tmp_path, run_id="run-1", timeout_seconds=7200, reason="approved")
    args = [(str(store), IDENTITY, WORKLOAD, f"current-run-{i}") for i in range(6)]
    # Use processes rather than threads to verify the OS-level advisory lock.
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(6) as pool:
        results = pool.map(_worker_consume, args)
    assert sum(result is not None for result in results) == 1


def test_cli_approve_resolves_unique_source(tmp_path, monkeypatch, capsys):
    _seed(tmp_path)
    from fx.data import config
    monkeypatch.setattr(config, "ROOT", tmp_path)
    assert approval.main(["approve", "--run-id", "run-1", "--seconds", "7200",
                          "--reason", "ticket 9"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["timeout_seconds"] == 7200


def test_preview_displays_safe_source_details_without_issuing(tmp_path):
    _seed(tmp_path)
    result = approval.preview(tmp_path, run_id="run-1", timeout_seconds=7200, reason="ticket 9")
    assert result["source"] == {"worker_id": "worker-east", "strategy_key": "trend-v4",
                                "timeframe": "H1", "start": "2024-01-01", "end": "2024-02-01"}
    assert "api_token" not in json.dumps(result)
    assert not approval.approval_path(tmp_path).exists()
