import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace

import pytest

from fx import remote_timeout
from fx.data import config
from fx.web.api import ApiError, App
from fx.web.optimize_manager import Optimizer
from fx.web.optimize_remote import RemoteUploadError
from screen_util import make_strategy
from stratgen_util import SYNTH_TUNE


CODE, STATION = "edge_a", "windows-office"
REF = f"tb-012345fedcba-{CODE}-grid"


@pytest.fixture
def failed(tmp_path, monkeypatch):
    strategy = make_strategy(tmp_path / "strategies", CODE)
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SYNTH_TUNE,
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    market = app.data_dir / "m1" / "EURUSD" / "2024.parquet"
    market.parent.mkdir(parents=True)
    market.write_bytes(b"original market")
    q = Optimizer(SimpleNamespace(app=app), worker_slots=SimpleNamespace(can_start=lambda *_: True))
    monkeypatch.setattr(q, "_ensure_thread", lambda: None)
    monkeypatch.setattr("fx.web.optimize_manager.load_hosts", lambda _: {STATION: SimpleNamespace(enabled=True)})
    monkeypatch.setattr(remote_timeout, "telemetry_path", lambda root: root / ".cache" / "remote-timeouts.jsonl")
    b = q.submit(CODE, {"worker": STATION, "client_ref": REF, "mode": "manual", "basis": "screen",
                         "values": {"entry_hour": [10, 12]}, "start": "2024-01-01", "end": "2025-01-01"})
    path = q.root / b["id"] / "batch.json"
    batch = json.loads(path.read_text())
    batch["status"] = "failed"
    log = remote_timeout.telemetry_path(tmp_path)
    for case in batch["cases"]:
        case.update(status="failed", message=str(RemoteUploadError(255, "connection_timeout")))
        remote_timeout.append_run(log, run_id=f"opt-{b['id']}-{case['id']}", identity=None, workload=None,
                                  decision={"reason": "preflight_failed"}, status="scp_upload_failure",
                                  stage="preflight", cleanup_failed=True, details={
                                      "worker_id": STATION, "strategy_key": CODE, "artifact_bytes_uploaded": 0,
                                      "artifact_upload_failure": "connection_timeout", "artifact_upload_returncode": 255,
                                      "result_download_state": "not_started"})
    q._write(batch)
    q.wake.clear()
    return q, batch, log


def record_legacy_memory_exit(log, case):
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    row, = [r for r in rows if r["run_id"].endswith("-" + case["id"])]
    row.update(stage="verify", status="memory_error", error_kind="memory_error")
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.mark.parametrize("paused", [True, False])
def test_incremental_history_change_blocks_retry_without_mutating_original_cases(failed, paused):
    q, batch, log = failed
    batch["status"] = "paused" if paused else "done"
    batch["cases"][0].update(status="done", run_id="prior", message="")
    batch["cases"][1].update(error_kind="out_of_memory", message="記憶體不足")
    record_legacy_memory_exit(log, batch["cases"][1])
    if paused:
        batch["message"] = batch["cases"][1]["message"]
        batch["cases"][2].update(status="queued", message="")
    q._write(batch)
    before = (q.root / batch["id"] / "batch.json").read_bytes()
    assert q.peek(CODE, batch["id"])["can_retry_memory"]
    assert q.summary()["queued"] == 0
    new = q.app.data_dir / "history_updates" / "m1" / "EURUSD" / "2024-05.parquet"
    new.parent.mkdir(parents=True)
    new.write_bytes(b"newly filled minutes")
    view = q.get(CODE, batch["id"])
    assert not view["can_retry_memory"] and "行情已更新" in view["retry_blocked_reason"]
    assert q.peek(CODE, batch["id"])["retry_blocked_reason"] == view["retry_blocked_reason"]
    with pytest.raises(ApiError, match="行情已更新") as error:
        q.retry_memory(CODE, batch["id"])
    assert error.value.status == 409
    assert q.retry_failed_cases(CODE, batch["id"], REF) is None
    assert (q.root / batch["id"] / "batch.json").read_bytes() == before
    assert not q.wake.is_set()


def test_original_batch_requeued_once_even_when_concurrent_or_restarted(failed, monkeypatch):
    q, original, _ = failed
    batch_id = original["id"]
    second = Optimizer(q.jobs, worker_slots=q.worker_slots)
    monkeypatch.setattr(second, "_ensure_thread", lambda: None)
    writes = []
    write = q._write
    def count_write(batch):
        writes.append(batch["id"])
        write(batch)
    for manager in (q, second):
        monkeypatch.setattr(manager, "_write", count_write)
    gate = Barrier(4)
    def retry(manager):
        gate.wait(timeout=5)
        return manager.retry_unstarted_uploads(CODE, batch_id, REF)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(retry, (q, second, q, second)))
    assert writes == [batch_id] and all(r == responses[0] for r in responses)
    result = responses[0]
    assert (result["id"], result["client_ref"], result["worker"], result["status"]) == (batch_id, REF, None, "queued")
    assert result["total"] == 3 and all(c["status"] == "queued" and "request" not in c for c in result["cases"])
    receipt = result["upload_recovery"]
    assert receipt["from_worker"] == STATION and receipt["to_worker"] == "local"
    assert [e["id"] for e in receipt["cases"]] == ["01", "02", "03"]
    for evidence, case in zip(receipt["cases"], original["cases"]):
        assert evidence["message"] == case["message"]
        assert evidence["tag"] == f"opt-{batch_id}-{case['id']}"
        assert evidence["details"]["artifact_upload_returncode"] == 255
    stored, = q._batches()
    assert all({k: v for k, v in a.items() if k not in ("status", "message")} ==
               {k: v for k, v in b.items() if k not in ("status", "message")}
               for a, b in zip(stored["cases"], original["cases"]))
    assert q.wake.is_set() != second.wake.is_set()
    stored["status"] = "failed"
    q._write(stored)
    restarted = Optimizer(q.jobs, worker_slots=q.worker_slots)
    replay = restarted.retry_unstarted_uploads(CODE, batch_id, REF)
    assert replay["status"] == "failed" and replay["upload_recovery"] == receipt and not restarted.wake.is_set()


@pytest.mark.parametrize("corruption", [
    "missing", "duplicate", "worker", "strategy", "stage", "status", "failure", "returncode", "bytes", "bool_bytes",
    "download", "compute", "mixed", "run_id", "artifact", "uncertain", "freeze", "snapshot", "market", "basis",
    "mode", "other_ref", "request", "memory", "extra_case", "stale_time", "future_time", "time_type", "cutoff",
    "mixed_error", "version", "hash", "partial_hash", "missing_request",
])
def test_ineligible_history_or_inputs_are_untouched_even_when_local_busy(failed, corruption):
    q, batch, log = failed
    batch_id, case = batch["id"], batch["cases"][1]
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    row = rows[1]
    if corruption == "missing":
        rows.pop()
    elif corruption == "duplicate":
        rows.append(row)
    elif corruption == "extra_case":
        rows.append({**row, "run_id": f"opt-{batch_id}-04"})
    elif corruption in ("worker", "strategy", "failure", "returncode", "bytes", "bool_bytes", "download"):
        key, value = {
            "worker": ("worker_id", "other"), "strategy": ("strategy_key", "another"),
            "failure": ("artifact_upload_failure", "permission_denied"), "returncode": ("artifact_upload_returncode", 1),
            "bytes": ("artifact_bytes_uploaded", 100), "bool_bytes": ("artifact_bytes_uploaded", False),
            "download": ("result_download_state", "complete"),
        }[corruption]
        row["details"][key] = value
    elif corruption in ("stage", "status", "compute", "stale_time", "future_time", "time_type", "mixed_error"):
        key, value = {"stage": ("stage", "worker"), "status": ("status", "ssh_timeout"),
                      "compute": ("compute_seconds", 1), "stale_time": ("at", row["at"] - 3600),
                      "future_time": ("at", row["at"] + 3600), "time_type": ("at", str(row["at"])),
                      "mixed_error": ("error_kind", "cancelled")}[corruption]
        row[key] = value
    elif corruption == "mixed":
        case["status"] = "done"
    elif corruption == "run_id":
        case["run_id"] = "partial"
    elif corruption == "memory":
        case["error_kind"] = "out_of_memory"
    elif corruption == "artifact":
        (q.app.runs_dir / f"incomplete_opt-{batch_id}-02").mkdir()
    elif corruption == "uncertain":
        path = log.parent / "service-manager" / "remote-cancel-uncertain.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"pending": [{"tag": row["run_id"]}]}))
    elif corruption in ("freeze", "snapshot"):
        directory = q.app.strategies_dir if corruption == "freeze" else q.root / batch_id / "strategies"
        with (directory / CODE / "strategy.py").open("a") as stream:
            stream.write("\n# drift")
    elif corruption == "market":
        (q.app.data_dir / "m1" / "EURUSD" / "2024.parquet").unlink()
    elif corruption == "cutoff":
        q.app.segments = {**SYNTH_TUNE, "tune": ["2024-01-01", "2024-10-01"]}
    elif corruption == "basis":
        batch["basis"] = "usd"
    elif corruption == "mode":
        batch["mode"] = "auto"
    elif corruption == "other_ref":
        batch["client_ref"] += "x"
    elif corruption == "request":
        case["request"]["params"]["entry_hour"] = 13
    elif corruption == "version":
        batch["version"] += 1
    elif corruption == "hash":
        batch["sheet_sha256"] = "f" * 64
    elif corruption == "partial_hash":
        batch.pop("code_sha256")
    elif corruption == "missing_request":
        case.pop("request")
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    q._write(batch)
    q.worker_slots.can_start = lambda *_: False
    assert q.retry_unstarted_uploads(CODE, batch_id, REF) is None
    assert list(q._batches()) == [batch] and not q.wake.is_set()


def test_verified_failure_waits_through_capacity_pressure(failed):
    q, batch, _ = failed
    q.worker_slots.can_start = lambda *_: False
    with pytest.raises(ApiError, match="調優隊列已滿，等待本機安全接續原網格") as exc:
        q.retry_unstarted_uploads(CODE, batch["id"], REF)
    assert exc.value.status == 409 and list(q._batches()) == [batch] and not q.wake.is_set()
    q.worker_slots.can_start = lambda worker, owner: (worker, owner) == ("local", "optimize")
    assert q.retry_unstarted_uploads(CODE, batch["id"], REF)["worker"] is None


def test_upgrade_recovers_original_batch_without_duplicated_freeze_hashes(failed):
    q, batch, _ = failed
    # Before batch.json recorded these fields the same signed identity lived in its frozen snapshot.
    hashes = {key: batch.pop(key) for key in ("sheet_sha256", "code_sha256")}
    q._write(batch)
    resumed = q.retry_unstarted_uploads(CODE, batch["id"], REF)
    assert resumed and resumed["status"] == "queued" and resumed["worker"] is None
    assert resumed["upload_recovery"]["identity"] == {"version": batch["version"], **hashes}
    assert q.retry_unstarted_uploads(CODE, batch["id"], REF) == resumed


def test_formal_grid_requeues_transient_failures_but_never_contract_violations(failed):
    q, original, _ = failed
    path = q.root / original["id"] / "batch.json"
    batch = json.loads(path.read_text())
    batch["status"] = "done"
    batch["cases"][0].update(status="done", message="")
    batch["cases"][1].update(status="failed", message="MemoryError: 記憶體不足", error_kind="out_of_memory",
                             worker_exit_confirmed=True)
    q._write(batch)
    assert q.retry_failed_cases(CODE, original["id"], "tb-012345fedcba-other-grid") is None
    retried = q.retry_failed_cases(CODE, original["id"], REF)
    assert retried["status"] == "queued" and retried["case_retries"] == 1
    assert [c["status"] for c in retried["cases"]][1:] == ["queued"] * (len(batch["cases"]) - 1)
    assert q.retry_failed_cases(CODE, original["id"], REF) is None       # still queued
    batch = json.loads(path.read_text())
    batch["status"] = "done"
    batch["cases"][1].update(status="failed", message="調參行情已更新", error_kind="contract")
    q._write(batch)
    assert q.retry_failed_cases(CODE, original["id"], REF) is None


def test_partial_prelaunch_failure_requeues_only_the_missing_candidate_locally(failed):
    q, batch, log = failed
    first, missing, last = batch["cases"]
    for case in (first, last):
        run_id = f"original_opt-{batch['id']}-{case['id']}"
        (q.app.runs_dir / run_id).mkdir()
        case.update(status="done", run_id=run_id, message="", summary={"n_trades": 9}, pips={"n_trades": 9})
    batch.update(status="done")
    missing["message"] = str(RemoteUploadError(1, "scp_failure"))
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    rows[1]["details"].update(artifact_upload_failure="scp_failure", artifact_upload_returncode=1)
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
    q._write(batch)
    assert q.peek(CODE, batch["id"])["can_retry_failed"]
    result = q.retry_unstarted_uploads(CODE, batch["id"], REF)
    stored, = q._batches()
    assert result["status"] == "queued" and result["worker"] is None and result["case_retries"] == 1
    assert stored["cases"][0] == first and stored["cases"][2] == last
    assert stored["cases"][1]["status"] == "queued" and stored["cases"][1]["request"] == missing["request"]
    assert [row["id"] for row in result["upload_recovery"]["cases"]] == [missing["id"]]
    assert q.retry_unstarted_uploads(CODE, batch["id"], REF) == result


@pytest.mark.parametrize("problem", ["unknown_error", "old_compute", "running", "pending", "pause", "validation",
                                     "cancelled", "limit", "wrong_market"])
def test_generic_entry_refuses_unproven_or_held_work(failed, problem):
    q, batch, log = failed
    if problem == "unknown_error":
        batch["cases"][0]["message"] = "network problem"
    elif problem == "old_compute":
        row = json.loads(log.read_text().splitlines()[0])
        row.update(stage="worker", status="ssh_timeout")
        with log.open("a") as f:
            f.write(json.dumps(row) + "\n")
    elif problem == "running":
        batch["cases"][1]["status"] = "running"
    elif problem == "pending":
        p = log.parent / "service-manager/remote-cancel-uncertain.json"
        p.parent.mkdir()
        tag = f"opt-{batch['id']}-01"
        p.write_text(json.dumps({"pending": [{"tag": tag, "host_id": STATION, "job_dir": "jobs/" + tag}]}))
    elif problem == "pause":
        p = log.parent / "tune-batch/012345fedcba/pause.json"
        p.parent.mkdir(parents=True)
        p.write_text("{}")
    elif problem == "validation":
        batch["cases"][0]["request"]["segment"] = "validation"
    elif problem == "cancelled":
        q.retry_scope = lambda _: "所屬批次已取消。"
    elif problem == "limit":
        batch["case_retries"] = 2
    elif problem == "wrong_market":
        batch["market_files"] = {}
    q._write(batch)
    path = q.root / batch["id"] / "batch.json"
    before = path.read_bytes()
    assert not q.peek(CODE, batch["id"])["can_retry_failed"]
    assert q.retry_failed_cases(CODE, batch["id"], REF) is None
    assert q.retry_unstarted_uploads(CODE, batch["id"], REF) is None
    assert path.read_bytes() == before and not q.wake.is_set()


def test_memory_auto_retry_requires_a_new_measured_recovery_and_stops_at_budget(failed, monkeypatch):
    q, batch, log = failed
    now = datetime.now(timezone.utc)
    case, *remaining = batch["cases"]
    case.update(error_kind="out_of_memory", status="failed", message="工作站記憶體不足")
    batch.update(status="paused", message=case["message"])
    for other in remaining:
        other.update(status="queued", message="")
    q._write(batch)
    admission = {"ok": True, "physical_available_bytes": 100, "commit_available_bytes": 100,
                 "required_physical_bytes": 50, "required_commit_bytes": 50}
    row = {"id": STATION, "state": "ready", "enabled": True, "research_enabled": True, "client": {"accepting": True},
           "last_checked": now.isoformat(), "admission": admission}
    q.worker_inventory = lambda: [row]
    q.worker_slots.can_start = lambda *args, **kwargs: True
    assert not q.peek(CODE, batch["id"])["can_retry_memory"]
    # The original worker's exit receipt allows an explicit retry. Upgrade alone never resumes an old pause.
    record_legacy_memory_exit(log, case)
    assert q.peek(CODE, batch["id"])["can_retry_memory"] and q.retry_failed_cases(CODE, batch["id"], REF) is None
    batch["pause_reason"] = "operator"
    q._write(batch)
    assert not q.peek(CODE, batch["id"])["can_retry_memory"]
    assert q.retry_failed_cases(CODE, batch["id"], REF) is None
    batch.update(pause_reason="out_of_memory", paused_at=(now - timedelta(minutes=4)).isoformat())
    case["worker_exit_confirmed"] = True
    q._write(batch)
    for sample in ({**row, "last_checked": (now - timedelta(minutes=5)).isoformat()},
                   {**row, "last_checked": (now - timedelta(minutes=2)).isoformat()},
                   {**row, "state": "offline"}, {**row, "client": {"accepting": False}},
                   {**row, "admission": {"ok": True}}, {**row, "admission": {**admission, "ok": False}},
                   {**row, "admission": {**admission, "commit_available_bytes": 20}}):
        q.worker_inventory = lambda: [sample]
        assert q.retry_failed_cases(CODE, batch["id"], REF) is None
    q.worker_inventory = lambda: [row]
    q.worker_slots.can_start = lambda *a, **kw: False
    assert q.retry_failed_cases(CODE, batch["id"], REF) is None
    # The second and last retry must survive a dispatcher restart and a missing runner response.
    batch["case_retries"] = 1
    q._write(batch)
    q.worker_slots.can_start = lambda *a, **kw: kw["probe"] is row
    resumed = q.retry_failed_cases(CODE, batch["id"], REF)
    assert resumed["status"] == "queued" and resumed["case_retries"] == 2 and "pause_reason" not in resumed
    assert resumed["last_case_retry"]["cases"] == [{"id": case["id"], "message": case["message"],
                                                   "error_kind": "out_of_memory"}]
    stored, = q._batches()
    assert stored["worker"] == STATION and stored["cases"][1:] == remaining
    # Memory can fall again between the scheduler's cached check and the on-station start.
    monkeypatch.setattr("fx.web.optimize_manager.probe", lambda *_a, **_k: {
        "status": "worker_ready", "admission": {**admission, "commit_available_bytes": 20}})
    monkeypatch.setattr("fx.web.optimize_remote.run_remote", lambda *_a, **_k: pytest.fail("low memory launch"))
    q._run_batch(stored)
    waiting, = q._batches()
    assert waiting["status"] == "queued" and "記憶體" in waiting["message"] and waiting["case_retries"] == 2
    batch["case_retries"] = 2
    q._write(batch)
    restarted = Optimizer(q.jobs, worker_slots=q.worker_slots, worker_inventory=q.worker_inventory)
    assert restarted.retry_failed_cases(CODE, batch["id"], REF) is None and not restarted.wake.is_set()


def test_recovery_guards_a_cancel_after_requeue_before_worker_start(failed, monkeypatch):
    q, batch, _ = failed
    assert q.retry_failed_cases(CODE, batch["id"], REF)["status"] == "queued"
    queued, = q._batches()
    q.retry_scope = lambda _: "所屬批次已取消。"
    monkeypatch.setattr("fx.web.optimize_manager.probe", lambda *a, **kw: pytest.fail("cancelled worker probe"))
    q._run_batch(queued)
    stored, = q._batches()
    assert stored["message"] == "所屬批次已取消。" and all(c["status"] == "queued" for c in stored["cases"])
    assert stored["status"] == "paused" and not q.occupied_workers()
    q.retry_scope = lambda _: None
    q.worker_slots.acquire = lambda *_a, **_k: False
    q.worker_slots.owners = dict
    monkeypatch.setattr(q.wake, "wait", lambda _: q.stop.set())
    q._dispatch_batches()
    assert q.peek(CODE, batch["id"])["status"] == "queued" and q.occupied_workers() == {STATION}


@pytest.mark.parametrize("status", ["paused", "cancelled"])
def test_restart_preserves_operator_state_even_with_an_old_running_case(failed, status):
    q, batch, _ = failed
    batch.update(status=status, message="operator")
    batch["cases"][1]["status"] = "running"
    q._write(batch)
    path = q.root / batch["id"] / "batch.json"
    before = path.read_bytes()
    q._requeue_interrupted(crash=True)
    q._requeue_interrupted()
    assert path.read_bytes() == before


def test_concurrent_remote_retries_share_the_case_budget(failed, monkeypatch):
    q, batch, _ = failed
    second = Optimizer(q.jobs, worker_slots=q.worker_slots)
    monkeypatch.setattr(second, "_ensure_thread", lambda: None)
    gate = Barrier(4)

    def retry(manager):
        gate.wait(timeout=5)
        return manager.retry_failed_cases(CODE, batch["id"], REF)

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(retry, (q, second, q, second)))
    assert sum(reply is not None for reply in replies) == 1
    stored, = q._batches()
    assert stored["case_retries"] == 1 and stored["worker"] == STATION
    assert all(c["status"] == "queued" for c in stored["cases"])
