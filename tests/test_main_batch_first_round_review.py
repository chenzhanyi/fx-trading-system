import copy
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from fx.operations.batches import BatchOperations, FIRST_ROUND_HOLD, MAIN_MANIFEST
from fx.screen import batch_state, core, legacy_review, v2_rules
from screen_util import make_strategy
from test_main_batch_coordinator import coordinator as co
from test_screen_batch_adjudication import BATCH, cohort, scored

import main_batch_first_round_review as recovery


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))


@pytest.fixture
def halted(tmp_path, cohort, monkeypatch):
    strategies, _, rules = cohort
    directory = make_strategy(strategies, "legacy")
    scored_dir, rec = scored(strategies, "scored", rules)
    rec.update(screened_at="2026-11-20T12:00:00Z", statistical_passed=False, stopped_at="A1")
    rec["gates"]["A1"]["status"] = "fail"
    core.write_record(scored_dir, rec)
    batch = {"number": 4, "keys": ["old", "scored"], "sha256": BATCH,
             "family_ids": {"old": "legacy", "scored": "scored"},
             "idea_snapshots": {k: {"fingerprint": str(i) * 64, "index_symbol": "EURUSD"}
                                for k, i in (("old", 1), ("scored", 2))}}
    later = {"number": 5, "keys": ["next"], "sha256": "d"*64, "family_ids": {"next": "next"},
             "idea_snapshots": {"next": {"fingerprint": "e"*64, "index_symbol": "EURUSD"}}}
    manifest = {"batches": [batch, later]}
    manifest["manifest_sha256"] = v2_rules.canonical_hash(manifest)
    state = tmp_path / ".cache/main-batch-coordinator"
    report_path = tmp_path / "reports/main-batches-20261120/batch-04.json"
    for key, value in {"FORMAL_ROOT": tmp_path, "STATE_DIR": state, "CHECKPOINT": state / "checkpoint.json",
                       "PAUSE_FILE": state / "PAUSE", "MANIFEST": tmp_path / "docs" / MAIN_MANIFEST,
                       "REPORTS": report_path.parent, "NAMESPACE": "main"}.items():
        monkeypatch.setattr(co, key, value)
    items, signed = [], {}
    for key, d in (("old", directory), ("scored", scored_dir)):
        source = {"key": key, "family_id": batch["family_ids"][key], "plan": "p1", **batch["idea_snapshots"][key]}
        write(d / "流程狀態.json", {"origin": source})
        item = {"key": key, "code": d.name, "status": "done"}
        items.append({**item, "freeze_evidence": co.verified_freeze(d.name)})
        signed[key] = {**batch["idea_snapshots"][key], "family_id": batch["family_ids"][key]}
    baseline = {"at_utc": "2026-11-20T12:00:00Z", "sha256": {"one": "aa"}}
    report = {"batch": 4, "manifest_sha256": manifest["manifest_sha256"], "batch_sha256": BATCH,
        "plan_id": "p1", "generation_state": "done", "keys": batch["keys"], "items": items,
        "screen": {"old": {"code": "legacy", "state": "held", "category": "source_integrity_mismatch"},
                   "scored": {"code": "scored", "version": rec["version"], "screened_at": rec["screened_at"],
                              "state": "already_screened", "category": "screen_record_present"}},
        "source_locks": signed, "stopped_at": FIRST_ROUND_HOLD, "screen_items_requiring_review": ["old"],
        "old_ledgers_before": baseline, "old_ledgers_after": baseline, "old_ledger_integrity": {"ok": True}}
    write(co.MANIFEST, manifest)
    write(report_path, report)
    write(co.CHECKPOINT, {"next_batch": 4, "active_batch": None, "manifest_sha256": manifest["manifest_sha256"],
        "completed": {"3": {"batch_sha256": "a"*64}}, "halted": {"batch": 4, "reason": FIRST_ROUND_HOLD,
                                                                "report": str(report_path)}})
    plan = {"id": "p1", "items": items, "state": "done", "settings": {"origin_family_ids": batch["family_ids"],
            "source_fingerprints": {k: v["fingerprint"] for k, v in batch["idea_snapshots"].items()}}}
    write(tmp_path / ".cache/inbox/轉換計劃.json", {"active": None, "history": [plan]})
    monkeypatch.setattr(co, "verify_batch_still_eligible", lambda *_a, **_kw: {"index_sha256": "1"*64})
    monkeypatch.setattr(co, "snapshot_old_ledgers", lambda: baseline)
    monkeypatch.setattr(co, "check_old_ledger_integrity", lambda *_: {"ok": True})
    details = {"state": "idle", "version": 1, "record_state": "missing"}
    def api(route):
        if route == "/api/screen/legacy/job":
            return details
        pytest.fail(f"Unexpected request: {route}")
    monkeypatch.setattr(co, "json_request", api)
    receipt = {**{k: items[0]["freeze_evidence"][k] for k in recovery.IDENTITY},
        "code": "legacy", "family_id": "legacy", "status": "deferred",
        "source_key": "old", "source_fingerprint": signed["old"]["fingerprint"], "revision": "v1",
        "reason": "探索與校驗零成交，人工暫緩"}
    monkeypatch.setattr(legacy_review, "validated_disposition", lambda *args: copy.deepcopy(receipt) or None, raising=False)
    monkeypatch.setattr(legacy_review, "disposition_lock", lambda _: nullcontext(), raising=False)
    monkeypatch.setattr(legacy_review, "effective_metadata", lambda *a, **kw: {"classification": "A", "family_id": "legacy"})
    return SimpleNamespace(report=report, path=report_path, directory=directory, scored=scored_dir, receipt=receipt,
                           details=details, root=tmp_path)


def operations(halted):
    ops = BatchOperations(repo_root=halted.root, state_root=halted.root / ".cache",
                          reports_root=halted.root / "reports",
                          wake_callback=lambda: pytest.fail("Reconciliation dispatched more work"))
    ops._manifest_rows = lambda: [("main", co.MANIFEST, co.load_manifest(), co.STATE_DIR, co.REPORTS)]
    return ops


def test_review_uses_archived_plan_and_publishes_existing_scores_without_dispatch(halted, monkeypatch):
    frozen = (halted.directory / "凍結.json").read_bytes()
    preview = recovery.run(co, 4)
    assert preview["state"] == "ready" and preview["items"][0]["status"] == "deferred"
    assert "pending_batch_sha256" in core.read_record(halted.scored)
    members = BatchOperations.screen_members(halted.root / ".cache")
    assert list(members) == ["legacy"] and members["legacy"]["batch"] == BATCH
    assert members["legacy"]["review_freeze"]["version"] == 1
    receipt = recovery.run(co, 4, preview["review_id"])
    assert receipt["state"] == "reconciled" and receipt["applied"]
    report = recovery.read(halted.path)
    assert report["screen"]["old"]["category"] == "legacy_deferred"
    assert report["screen"]["old"]["legacy_disposition"] == halted.receipt
    assert report["screen"]["old"]["first_round_passed"] is False and not (halted.directory / "篩選記錄.json").exists()
    assert report["second_round_pending"] == {} and report["shadow_evidence"] == {}
    assert (halted.directory / "凍結.json").read_bytes() == frozen
    assert batch_state.publication(halted.root / ".cache", BATCH) == {"state": "published", "versions": {"scored": 1}}
    assert core.read_record(halted.scored)["published_batch_sha256"] == BATCH
    checkpoint = co.load_checkpoint()
    assert checkpoint["next_batch"] == 5 and checkpoint["completed"]["3"] == {"batch_sha256": "a"*64}
    assert recovery.run(co, 4, preview["review_id"])["state"] == "already_reconciled"
    with pytest.raises(ValueError, match="已保存裁定不同"):
        recovery.run(co, 4, "0"*64)


@pytest.mark.parametrize("change", ["pending_review", "no_receipt", "unknown_version", "pending_job", "unknown_job",
                                     "unobserved_qualification", "stale_source", "stale_freeze",
                                     "unobserved_item", "wrong_plan", "wrong_ledger", "missing_score", "changed_gate"])
def test_no_settlement_with_unverified_evidence(halted, monkeypatch, change):
    receipt = halted.receipt
    preview = recovery.run(co, 4)
    if change == "pending_review":
        receipt["status"] = "review"
    elif change == "no_receipt":
        receipt.clear()
    elif change == "unknown_version":
        receipt["version"] = 2
    elif change == "pending_job":
        halted.details["state"] = "running"
    elif change == "unknown_job":
        halted.details.clear()
    elif change == "unobserved_qualification":
        receipt["status"] = "qualified"
    elif change == "stale_source":
        origin = recovery.read(halted.directory / "流程狀態.json")
        origin["origin"]["fingerprint"] = "f"*64
        write(halted.directory / "流程狀態.json", origin)
    elif change == "stale_freeze":
        (halted.directory / "strategy.py").write_text("changed\n")
    elif change == "unobserved_item":
        halted.report["screen"]["scored"]["state"] = "missing"
        write(halted.path, halted.report)
    elif change == "wrong_plan":
        book = halted.root / ".cache/inbox/轉換計劃.json"
        data = recovery.read(book)
        data["history"][0]["items"][0]["key"] = "wrong"
        write(book, data)
    elif change == "wrong_ledger":
        monkeypatch.setattr(co, "check_old_ledger_integrity", lambda *_: {"ok": False})
    elif change == "missing_score":
        (halted.scored / "篩選記錄.json").unlink()
    elif change == "changed_gate":
        score = core.read_record(halted.scored)
        score["gates"]["A1"]["status"] = "pass"
        core.write_record(halted.scored, score)
    with pytest.raises(ValueError):
        recovery.run(co, 4, preview["review_id"])
    assert co.load_checkpoint()["halted"]["batch"] == 4
    assert not batch_state.publication(halted.root / ".cache", BATCH)
    assert "first_round_halt_review" not in recovery.read(halted.path)


def test_recovery_revalidates_receipt_and_can_retry_between_report_and_checkpoint(halted, monkeypatch):
    original = copy.deepcopy(halted.report)
    first = recovery.run(co, 4)["review_id"]
    halted.receipt["revision"] = "v2"
    with pytest.raises(ValueError, match="已變更"):
        recovery.run(co, 4, first)
    revision = recovery.run(co, 4)["review_id"]
    assert revision != first
    with monkeypatch.context() as m:
        def fail(_):
            raise OSError("disk full")
        m.setattr(co, "save_checkpoint", fail)
        with pytest.raises(OSError, match="disk full"):
            recovery.run(co, 4, revision)
    assert co.load_checkpoint()["halted"]["batch"] == 4 and not recovery.read(halted.path)["stopped_at"]
    assert recovery.run(co, 4, revision)["state"] == "reconciled"
    assert co.load_checkpoint()["next_batch"] == 5
    backup = co.cohort_control_dir({"number": 4}) / "first-round-halt-report.json"
    assert recovery.read(backup) == original


@pytest.mark.parametrize("status, outcome", [("deferred", "legacy_deferred"), ("closed", "legacy_closed"),
    ("preserved", "legacy_preserved"), ("review", "legacy_review_pending"), ("qualified", "submitted")])
def test_active_plan_uses_bound_decision_and_qualified_member_uses_normal_queue(halted, monkeypatch, status, outcome):
    halted.receipt["status"] = status
    batch = recovery.read(co.MANIFEST)["batches"][0]
    posts = []
    def api(route, body=None):
        if route == "/api/strategies/legacy":
            return {"version": 1, "timeframe": "H1", "symbol": "EURUSD",
                    "freeze": {"status": "frozen", "version": 1}, "verify": {"passed": True, "current": True}}
        if route == "/api/screen/legacy/job":
            return {"state": "queued" if posts else "idle", "version": 1, "eligible": True}
        assert route == "/api/screen/jobs" and status == "qualified"
        assert body == {"worker": "auto", "only_new": True, "items": [{"code": "legacy", "version": 1}]}
        posts.append(body)
        return {"jobs": [{"code": "legacy", "version": 1, "id": "native-first-round"}]}
    monkeypatch.setattr(co, "json_request", api)
    monkeypatch.setattr(co, "active_development_work", lambda: [])
    rows, receipts, pending = co.screen_and_wait({}, batch, halted.report["items"][:1], 1,
                                               one_tick=True, plan_id="p1")
    if outcome == "submitted":
        assert pending and len(posts) == 1 and len(receipts) == 1 and not rows
    else:
        assert not pending and not posts and not receipts
        assert rows["old"]["category"] == outcome and rows["old"]["first_round_passed"] is False
        assert rows["old"]["legacy_disposition"] == halted.receipt


@pytest.mark.parametrize("when", ["verifying", "after_publication"])
def test_namespace_pause_during_first_round_review_preserves_stop(halted, monkeypatch, when):
    token = recovery.run(co, 4)["review_id"]
    old_read = co.json_request
    def api(route):
        if route == "/api/inbox/plan":
            return {"plan": None}
        if route == "/api/gen":
            return {}
        return old_read(route)
    monkeypatch.setattr(co, "json_request", api)
    monkeypatch.setattr(co, "batch_quota", lambda _: None)
    monkeypatch.setattr(co, "active_development_work", lambda _: [])
    with monkeypatch.context() as delayed:
        if when == "verifying":
            original = co.snapshot_old_ledgers
            def pause_during_read():
                co.pause_entrypoint()
                return original()
            delayed.setattr(co, "snapshot_old_ledgers", pause_during_read)
        else:
            def pause_after_publication(*a, **kw):
                co.pause_entrypoint()
                return {}
            delayed.setattr(co, "wait_for_shadow_evidence", pause_after_publication)
        with pytest.raises(ValueError, match="暫停"):
            recovery.run(co, 4, token)
    assert co.PAUSE_FILE.is_file() and co.load_checkpoint()["next_batch"] == 4
    assert recovery.read(halted.path)["stopped_at"] == FIRST_ROUND_HOLD
    assert bool(batch_state.publication(halted.root / ".cache", BATCH)) == (when == "after_publication")
    co.resume_entrypoint()
    assert not co.PAUSE_FILE.exists() and recovery.run(co, 4, token)["state"] == "reconciled"
    assert co.load_checkpoint()["next_batch"] == 5


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_in_flight_control_from_before_halt_precedes_first_round_confirmation(halted, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    token = recovery.run(co, 4)["review_id"]
    ops = operations(halted)
    halt_cp = co.load_checkpoint()
    previous = copy.deepcopy(halt_cp)
    previous.pop("halted")
    previous["active_batch"] = {"number": 4, "state": "running"}
    co.save_checkpoint(previous)
    row = ops.detail("main:004")
    assert action in row["available_actions"]
    reached, release = Event(), Event()
    original = ops._apply_control_steps
    def interleaved(*args, **kwargs):
        # The command has a valid running-row snapshot and a pending receipt; an independent
        # coordinator has just persisted the original stop before the command writes its marker.
        co.save_checkpoint(halt_cp)
        reached.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(ops, "_apply_control_steps", interleaved)
    ops.wake_callback = lambda: None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ops.control, "main:004", action, {"version": row["version"], "request_id": "in-flight"})
        try:
            assert reached.wait(5)
            with pytest.raises(ValueError, match="忙碌"):
                recovery.run(co, 4, token)
        finally:
            release.set()
        assert future.result()["ok"]
    assert co.load_checkpoint()["halted"]["batch"] == 4
    assert not batch_state.publication(halted.root / ".cache", BATCH)
    with pytest.raises(ValueError, match="暫停或取消"):
        recovery.run(co, 4, token)


def test_completed_review_id_via_operations_replays_after_next_batch_starts(halted, monkeypatch):
    import fcntl
    import subprocess

    ops = operations(halted)
    co.save_checkpoint(co.load_checkpoint())
    row = ops.detail("main:004")
    assert row["state"] == "halted" and row["control"]["terminal"]
    assert row["available_actions"] == [] and row["first_round_review_available"] is True
    for action in ("pause", "resume", "cancel"):
        with pytest.raises(ValueError, match="終態"):
            ops.control(row["id"], action, {"version": row["version"], "request_id": action})
    assert not list(co.STATE_DIR.rglob("control.json"))
    def invoke(args, **kwargs):
        assert args[2:4] == ["--first-round-review", "4"]
        result = recovery.run(co, int(args[3]), args[5] if len(args) == 6 else None)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))
    monkeypatch.setattr(subprocess, "run", invoke)
    token = ops.review_first_round(row["id"])["review_id"]
    assert ops.review_first_round(row["id"], token)["state"] == "reconciled"
    checkpoint = co.load_checkpoint()
    checkpoint["active_batch"] = {"number": 5, "plan_id": "active-next", "batch_sha256": "d"*64}
    co.save_checkpoint(checkpoint)
    before = (co.CHECKPOINT.read_bytes(), halted.path.read_bytes())
    completed = ops.detail("main:004")
    assert completed["state"] == "completed" and completed["first_round_review_available"] is False
    assert completed["first_round_review_id"] == token and len(token) == 64
    with (co.STATE_DIR / "coordinator.lock").open("a+") as next_batch:
        fcntl.flock(next_batch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert ops.review_first_round(row["id"], token)["state"] == "already_reconciled"
    for invalid in (token[:12], "0"*64):
        with pytest.raises(ValueError):
            ops.review_first_round(row["id"], invalid)
    assert before == (co.CHECKPOINT.read_bytes(), halted.path.read_bytes())
    assert ops.detail("main:005")["native_plan"]["id"] == "active-next"


def test_other_batch_control_stays_available_during_review_observations(halted, monkeypatch):
    co.save_checkpoint(co.load_checkpoint())
    ops = operations(halted)
    ops.wake_callback = lambda: None
    token = recovery.run(co, 4)["review_id"]
    def pause_later(*a, **kw):
        row = ops.detail("main:005")
        assert row["state"] == "queued"
        response = ops.control(row["id"], "pause", {"version": row["version"], "request_id": "keep-next-paused"})
        assert response["ok"] and response["batch"]["state"] == "paused"
        return {}
    monkeypatch.setattr(co, "wait_for_shadow_evidence", pause_later)
    assert recovery.run(co, 4, token)["state"] == "reconciled"
    assert ops.detail("main:005")["state"] == "paused"


def _stop_for(halted, reason):
    checkpoint = co.load_checkpoint()
    checkpoint["halted"]["reason"] = reason
    co.save_checkpoint(checkpoint)


def test_stopped_batch_pending_scores_have_a_settle_exit(halted):
    """Review 2026-12-06 #8: a non-legacy stop must not leave first-round scores pending forever."""
    _stop_for(halted, "生成項目清單與鎖定鍵集不一致")
    assert core.read_record(halted.scored)["pending_batch_sha256"] == BATCH
    preview = recovery.settle_pending_scores(co, 4)
    assert preview["state"] == "ready" and preview["pending"] == ["scored"] and preview["adjudicate"] == ["scored"]
    with pytest.raises(ValueError, match="重新預覽"):
        recovery.settle_pending_scores(co, 4, "0" * 64)
    result = recovery.settle_pending_scores(co, 4, preview["review_id"])
    assert result["state"] == "settled" and result["outcome"] == "adjudicated" and result["requeued"] == {}
    record = core.read_record(halted.scored)
    assert "pending_batch_sha256" not in record and record["published_batch_sha256"] == BATCH
    assert co.load_checkpoint()["halted"]["pending_scores_settlements"][0]["review_id"] == preview["review_id"]
    assert recovery.settle_pending_scores(co, 4)["state"] == "nothing_pending"


def test_unadjudicable_pending_scores_are_requeued_not_left_pending(halted, monkeypatch):
    _stop_for(halted, "cohort_unverified")

    def refuse(*_args, **_kwargs):
        raise core.ScreenRefused("既有首輪結果與目前同品種、同類候選使用的規則不同")

    monkeypatch.setattr(core, "finalize_batch_cohorts", refuse)
    preview = recovery.settle_pending_scores(co, 4)
    result = recovery.settle_pending_scores(co, 4, preview["review_id"])
    assert result["state"] == "settled" and list(result["requeued"]) == ["scored"]
    record = core.read_record(halted.scored)
    assert "pending_batch_sha256" not in record and record["released_batch_sha256"] == BATCH
    assert record["first_round_passed"] is False and record["cohort"]["candidate"] is False


def test_settle_exit_leaves_the_legacy_stop_to_its_own_review(halted):
    with pytest.raises(ValueError, match="first-round-review"):
        recovery.settle_pending_scores(co, 4)


def test_finalize_batch_results_defers_when_another_batch_owns_the_cohort(monkeypatch, tmp_path):
    from fx.screen import core as screen_core

    def busy(*_args, **_kwargs):
        raise BlockingIOError("同組已有首輪裁定待完成，請稍後按原批次重試")

    monkeypatch.setattr(screen_core, "finalize_batch_cohorts", busy)
    rows = {"k": {"code": "scored", "version": 1, "state": "done", "first_round_passed": True}}
    before = copy.deepcopy(rows)
    assert recovery.screening.finalize_batch_results(tmp_path, BATCH, rows) == "cohort_busy"
    assert rows == before
