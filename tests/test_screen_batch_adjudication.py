from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from fx.data import config as data_config
from fx.operations.batches import BatchOperations
from fx.screen import batch_state, core, v2, v2_correlation, v2_rules
from screen_util import CFG, SEGS, make_strategy
from test_screen_v2_core_cohort import _freeze_v2, _record, _series, _v2_snapshot
from test_main_batch_coordinator import coordinator

screening = coordinator._screening

BATCH = "c" * 64


def scored(strategies, code, rules, *, n=30, kind="A", pending=True):
    directory = make_strategy(strategies, code)
    freeze = _freeze_v2(directory, code, kind)
    rec = _record(code, freeze, family=code, classification=kind, n=n,
                  rules_hash=rules["config_sha256"], series=_series(kind))
    rec["rules_snapshot"] = {"rules_config": rules["config"]}
    if pending:
        core._pending_score(rec, BATCH, kind)
    core.write_record(directory, rec)
    return directory, rec


@pytest.fixture
def cohort(tmp_path, monkeypatch):
    directory = tmp_path / "cohorts"
    cfg = data_config.settings()
    cfg["screen_v2"] = {**cfg["screen_v2"], "cohort_dir": str(directory),
                        "family_ledger": str(tmp_path / "family.sqlite")}
    monkeypatch.setattr(data_config, "settings", lambda: cfg)
    rules = _v2_snapshot()["rules"]
    enabled = tmp_path / "enabled-v2.json"
    enabled.write_text(json.dumps(rules["config"]))
    monkeypatch.setattr(v2_rules, "DEFAULT_CONFIG", enabled)
    return tmp_path / "strategies", directory, rules


def eligible(directory, rules, cohort_dir):
    return v2_correlation.is_current_candidate(directory.name, "EURUSD", directory.name, directory.name + ":v1",
        rules["config_sha256"], strategies_dir=directory.parent, cohort_dir=cohort_dir)[0]


def previous_rules():
    previous = _v2_snapshot()["rules"]
    cfg = previous["config"]
    cfg.pop("rules_revision")
    cfg["activation"] = {k: v for k, v in cfg["activation"]["supersedes"].items() if k != "rules_revision"}
    cfg["activation"]["existing_queued_jobs"] = "preserve_submission_snapshot"
    cfg["A"].pop("first_batch_window")
    cfg["A"].pop("validation_gate")
    cfg["A"]["A4"]["correlation_window"] = cfg["correlation_cohort"]["windows"]["A"] = "development"
    cfg["family"].pop("forbid_upgrade_after_validation_use_or_first_round_failure")
    previous["config_sha256"] = v2_rules.canonical_hash(cfg)
    v2_rules.validate_rules(cfg)
    return previous


def test_mixed_existing_rules_and_pending_scores_hold_actual_terminal_report(cohort, monkeypatch, tmp_path):
    strategies, cohort_dir, rules = cohort
    previous = previous_rules()
    old, old_score = scored(strategies, "already_scored", previous, pending=False)
    old_score["correlation_series"] = _series("A", revision=1)
    old_score["gates"].pop("A5")
    core._finalize_v2_cohorts({old.name: (old, old_score)}, strategies_dir=strategies, rules=previous, summary_path=None)
    new, _ = scored(strategies, "new_score", rules)
    before = (cohort_dir / "EURUSD-A.json").read_bytes()
    rows = {old.name: {"code": old.name, "version": 1, "state": "already_screened", "first_round_passed": True,
                       "category": "first_round_pass"},
            new.name: {"code": new.name, "version": 1, "state": "done", "statistical_passed": True}}
    screening.finalize_batch_results(strategies, BATCH, rows)
    assert all(r["state"] == "held" and r["category"] == "cohort_unverified" and not r["first_round_passed"]
               for r in rows.values())
    assert all("規則不同" in r["reason"] for r in rows.values())
    batch = {"keys": list(rows)}
    final = {"state": "done", "items": [{"key": code, "code": code, "status": "done"} for code in rows]}
    reason, details = coordinator.terminal_hold_reason(final, batch, rows)
    assert reason == "派工/來源完整性尚未核實" and set(details["screen_items_requiring_review"]) == set(rows)
    assert eligible(old, previous, cohort_dir) and not eligible(new, rules, cohort_dir)
    assert before == (cohort_dir / "EURUSD-A.json").read_bytes()

    native_rows = {old.name: {"code": old.name, "version": 1, "state": "already_screened",
                              "category": "first_round_pass", "first_round_passed": True},
                   new.name: {"code": new.name, "version": 1, "state": "done", "statistical_passed": True}}
    state = tmp_path / ".cache" / "main-batch-coordinator"
    for name, value in {"FORMAL_ROOT": tmp_path, "STATE_DIR": state, "CHECKPOINT": state / "checkpoint.json",
                        "REPORTS": tmp_path / "reports", "PAUSE_FILE": state / "PAUSE"}.items():
        monkeypatch.setattr(coordinator, name, value)
    active = {"active_batch": {"plan_id": "p1"}, "next_batch": 1}
    coordinator.save_checkpoint(active)
    monkeypatch.setattr(coordinator, "json_request", lambda _: {"last": {**final, "id": "p1"}})
    monkeypatch.setattr(coordinator, "active_development_work", lambda: [])
    monkeypatch.setattr(coordinator, "screen_and_wait", lambda *_a, **_k: (native_rows, [], False))
    monkeypatch.setattr(coordinator, "wait_for_shadow_evidence", lambda *_a, **_k: {})
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers", lambda: {})
    monkeypatch.setattr(coordinator, "read_quota", lambda: {})
    monkeypatch.setattr(coordinator, "verify_batch_still_eligible", lambda *_a, **_k: {})
    with pytest.raises(RuntimeError, match="Batch held"):
        coordinator.wait_for_batch({"manifest_sha256": "m"}, {**batch, "number": 1, "sha256": BATCH,
                                   "family_ids": {}, "idea_snapshots": {}}, active, 1, one_tick=True)
    assert coordinator.load_checkpoint()["halted"]["reason"] == reason
    report = json.loads((tmp_path / "reports" / "batch-01.json").read_text())
    assert report["stopped_at"] == reason and not report["second_round_pending"]
    assert report["screen_category_counts"] == {"cohort_unverified": 2}


def test_rejected_batch_preserves_current_candidates_across_all_its_classes(cohort, tmp_path):
    strategies, cohort_dir, rules = cohort
    originals = {}
    for kind in ("A", "B"):
        directory, record = scored(strategies, f"incumbent_{kind.lower()}", rules, kind=kind, pending=False)
        core._finalize_v2_cohorts({directory.name: (directory, record)}, rules=rules,
                                  strategies_dir=strategies, summary_path=None)
        originals[directory] = (directory / core.RECORD_NAME).read_bytes()
    valid, _ = scored(strategies, "entry_a", rules)
    invalid, incomplete = scored(strategies, "entry_b", rules, kind="B")
    incomplete.pop("correlation_series")
    core.write_record(invalid, incomplete)
    before = {p: p.read_bytes() for p in cohort_dir.glob("*.json")}
    rows = {d.name: {"code": d.name, "version": 1, "state": "done"} for d in (valid, invalid)}

    screening.finalize_batch_results(strategies, BATCH, rows)

    assert all(row["state"] == "held" for row in rows.values())
    assert all(eligible(d, rules, cohort_dir) for d in originals)
    assert before == {p: p.read_bytes() for p in cohort_dir.glob("*.json")}
    assert originals == {d: (d / core.RECORD_NAME).read_bytes() for d in originals}
    assert not batch_state.publication(tmp_path / ".cache", BATCH)
    assert all(core.read_record(d).get("pending_batch_sha256") == BATCH for d in (valid, invalid))


@pytest.mark.parametrize("revision", [1, 2])
def test_batch_uses_submitted_rules_to_identify_required_validation_gate(cohort, revision):
    strategies, cohort_dir, rules = cohort
    if revision == 1:
        rules = previous_rules()
    directory, record = scored(strategies, "a_without_validation", rules)
    record["gates"].pop("A5")
    record["correlation_series"] = _series("A", revision=revision)
    core.write_record(directory, record)
    rows = {"a": {"code": directory.name, "version": 1, "state": "done"}}
    screening.finalize_batch_results(strategies, BATCH, rows)
    assert eligible(directory, rules, cohort_dir) is (revision == 1)
    assert rows["a"]["first_round_passed"] is (revision == 1)
    if revision == 2:
        assert rows["a"]["state"] == "held" and "A5" in rows["a"]["reason"]


@pytest.mark.parametrize("keep_snapshot", [True, False])
def test_current_candidate_and_committed_replay_require_the_original_validation_gate(cohort, keep_snapshot):
    strategies, cohort_dir, rules = cohort
    directory, _ = scored(strategies, "validated_a", rules)
    versions = {directory.name: 1}
    record = core.finalize_batch_cohorts(strategies, BATCH, versions)[directory.name]
    assert eligible(directory, rules, cohort_dir)
    if not keep_snapshot:
        record.pop("rules_snapshot")
    record["gates"].pop("A5")
    core.write_record(directory, record)
    assert not eligible(directory, rules, cohort_dir)
    with pytest.raises(core.ScreenRefused, match="A5"):
        core.finalize_batch_cohorts(strategies, BATCH, versions)


def test_historical_candidate_with_unknown_rules_hash_keeps_its_committed_decision(cohort):
    strategies, cohort_dir, _ = cohort
    old = previous_rules()
    directory, record = scored(strategies, "historical_v1", old)
    record["gates"].pop("A5")
    record["correlation_series"] = _series("A", revision=1)
    core.write_record(directory, record)
    published = core.finalize_batch_cohorts(strategies, BATCH, {directory.name: 1})[directory.name]
    published.pop("rules_snapshot")
    core.write_record(directory, published)
    assert eligible(directory, old, cohort_dir)


def test_committed_batch_retry_does_not_publish_an_unfinished_independent_score(cohort, monkeypatch):
    strategies, cohort_dir, rules = cohort
    committed, _ = scored(strategies, "original_winner", rules, n=40)
    versions = {committed.name: 1}
    first = core.finalize_batch_cohorts(strategies, BATCH, versions)
    # An independent worker persisted its statistics, then stopped before adjudicating its cohort.
    other, score = scored(strategies, "a_new_score", rules, n=80, pending=False)
    with monkeypatch.context() as guard:
        guard.setattr(core, "write_record", lambda *_: pytest.fail("Completed batch replay wrote a decision"))
        guard.setattr(v2_correlation, "_atomic_json", lambda *_: pytest.fail("Completed batch replay published"))
        assert core.finalize_batch_cohorts(strategies, BATCH, versions) == first
    assert eligible(committed, rules, cohort_dir) and not eligible(other, rules, cohort_dir)
    core._finalize_v2_cohorts({other.name: (other, score)}, rules=rules, strategies_dir=strategies, summary_path=None)
    assert eligible(other, rules, cohort_dir) and not eligible(committed, rules, cohort_dir)
    assert not core.finalize_batch_cohorts(strategies, BATCH, versions)[committed.name]["first_round_passed"]


@pytest.mark.parametrize("failure", ["artifact", "entry", "other", "commit"])
def test_release_can_repair_every_pointer_without_rescoring(cohort, monkeypatch, failure):
    strategies, cohort_dir, rules = cohort
    old, saved = scored(strategies, "z_other", rules, n=90, pending=False)
    core._finalize_v2_cohorts({old.name: (old, saved)}, strategies_dir=strategies, rules=rules, summary_path=None)
    new, _ = scored(strategies, "a_entry", rules, n=20)
    monkeypatch.setattr(v2, "screen_v2", lambda *a, **k: pytest.fail("publication reran the scorer"))
    with monkeypatch.context() as patch:
        write, atomic = core.write_record, v2_correlation._atomic_json
        def fail_pointer(directory, record):
            if (directory == old and failure == "other") or (directory == new and failure == "entry"):
                raise OSError("pointer")
            return write(directory, record)
        def fail_json(path, payload):
            if ((failure == "commit" and path.name == "publication.json" and payload.get("state") == "published")
                    or (failure == "artifact" and path.name == "EURUSD-A.json")):
                raise OSError("publication")
            return atomic(path, payload)
        patch.setattr(core, "write_record", fail_pointer)
        patch.setattr(v2_correlation, "_atomic_json", fail_json)
        with pytest.raises(OSError):
            core.finalize_batch_cohorts(strategies, BATCH, {new.name: 1})
    assert not eligible(new, rules, cohort_dir)
    assert not core.read_record(new)["first_round_passed"]
    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(core.finalize_batch_cohorts, strategies, BATCH, {new.name: 1}) for _ in range(2)]
        assert calls[0].result() == calls[1].result()
    assert eligible(old, rules, cohort_dir)
    artifact = json.loads((cohort_dir / "EURUSD-A.json").read_text())
    assert all(core.read_record(d)["cohort"]["cohort_id"] == artifact["cohort_id"] for d in (old, new))
    assert core.read_record(new)["cohort"]["status"] == "redundant"


@pytest.mark.parametrize("kind", ["A", "B"])
def test_cancellation_wins_over_partial_publication_but_preserves_earlier_complete_decisions(cohort, monkeypatch, kind):
    strategies, cohort_dir, rules = cohort
    old, saved = scored(strategies, "z_other", rules, n=20, pending=False, kind=kind)
    core._finalize_v2_cohorts({old.name: (old, saved)}, strategies_dir=strategies, rules=rules, summary_path=None)
    new, stat = scored(strategies, "a_entry", rules, n=100, kind=kind)
    kind_gate = "A5" if kind == "A" else "5"
    with monkeypatch.context() as patch:
        write = core.write_record
        def fail_incumbent(directory, record):
            if directory == old:
                raise OSError("incumbent")
            return write(directory, record)
        patch.setattr(core, "write_record", fail_incumbent)
        with pytest.raises(OSError):
            core.finalize_batch_cohorts(strategies, BATCH, {new.name: 1})
    assert core._stored_record(new)["candidate_passed"] and not eligible(new, rules, cohort_dir)
    rows = [{"key": "k", "code": new.name, "status": "done"}]
    outcome = screening.cancelled_batch_results(strategies, BATCH, rows)["k"]
    assert outcome["category"] == "batch_cancelled" and outcome["statistical_passed"]
    assert not outcome["first_round_passed"] and outcome["gates"][kind_gate] == stat["gates"][kind_gate]
    assert eligible(old, rules, cohort_dir) and not eligible(new, rules, cohort_dir)
    assert core._stored_record(new)["cohort"]["status"] == "batch_cancelled"
    core._finalize_v2_cohorts({new.name: (new, stat)}, strategies_dir=strategies, rules=rules, summary_path=None)
    assert not eligible(new, rules, cohort_dir)
    with pytest.raises(core.ScreenRefused):
        core.finalize_batch_cohorts(strategies, BATCH, {new.name: 1})
    # A separate batch whose publication committed first keeps its existing effective decision.
    done = "a" * 64
    independent, score = scored(strategies, "committed", rules, kind=kind, n=200)
    score["pending_batch_sha256"] = done
    core.write_record(independent, score)
    core.finalize_batch_cohorts(strategies, done, {independent.name: 1})
    row = screening.cancelled_batch_results(strategies, done, [{"code": independent.name, "key": "x"}])["x"]
    assert row["first_round_passed"] and row["category"] == "first_round_pass" and eligible(independent, rules, cohort_dir)


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("kind", ["A", "B"])
def test_worker_finishing_after_cancel_saves_statistics_once_and_old_retries_cannot_promote(cohort, tmp_path, monkeypatch, kind):
    strategies, cohort_dir, rules = cohort
    directory = make_strategy(strategies, "finishing")
    frozen = _freeze_v2(directory, directory.name, kind)
    monkeypatch.setattr(BatchOperations, "screen_members", lambda _: {directory.name: {"batch": BATCH}})
    snapshot = _v2_snapshot()
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1)
    started, finish = threading.Event(), threading.Event()
    calls = []
    def score(targets, *args, **kwargs):
        calls.append(targets[0].code)
        started.set()
        assert finish.wait(5)
        record = _record(directory.name, frozen, family=directory.name, classification=kind,
                         rules_hash=rules["config_sha256"], series=_series(kind))
        record["rules_snapshot"] = {"rules_config": rules["config"]}
        return {directory.name: (record, None)}
    monkeypatch.setattr(v2, "screen_v2", score)
    log = tmp_path / "validation.log"
    def run():
        return core.screen([directory], ctx=ctx, rules_submission=snapshot, validation_log=log, request_id="job")
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(run)
        assert started.wait(5)
        assert core.cancel_batch_scores(strategies, BATCH, [directory.name]) == {}
        finish.set()
        result = work.result()["records"][directory.name]
    assert result["statistical_passed"] and result["cohort"]["status"] == "batch_cancelled"
    assert result["first_round_passed"] is False and result["family_n"] == 1
    assert core._stored_record(directory) == result
    prior = log.read_bytes()
    assert run()["records"][directory.name] == result and calls == [directory.name] and prior == log.read_bytes()
    assert not eligible(directory, rules, cohort_dir)


def test_old_cancelled_pending_projection_is_cached_invalidated_and_read_only(cohort, tmp_path, monkeypatch):
    from fx.web import api
    from types import SimpleNamespace
    strategies, _, rules = cohort
    directory, _ = scored(strategies, "historic", rules)
    path = directory / core.RECORD_NAME
    original = path.read_bytes()
    state = tmp_path / ".cache"
    checkpoint = state / "main-batch-coordinator" / "checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text(json.dumps({"completed": {"1": {"batch_sha256": BATCH, "plan_id": "old"}}}))
    unrelated = state / "unrelated-coordinator" / "checkpoint.json"
    unrelated.parent.mkdir()
    unrelated.write_text("{")
    native = state / "inbox" / "轉換計劃.json"
    native.parent.mkdir()
    native.write_text(json.dumps({"history": [{"id": "old", "state": "done"}]}))
    read = batch_state._read
    reads = Counter()
    def counted(file, default):
        reads[file] += 1
        return read(file, default)
    monkeypatch.setattr(batch_state, "_read", counted)
    for _ in range(1000):
        assert core.read_record(directory)["pending_batch_sha256"] == BATCH
    assert reads[checkpoint] == reads[native] == reads[unrelated] == 1
    replacement = native.with_suffix(".tmp")
    replacement.write_text(json.dumps({"history": [{"id": "old", "state": "cancelled"}]}))
    replacement.replace(native)
    assert core.read_record(directory)["cohort"]["status"] == "batch_cancelled" and reads[native] == 2
    app = SimpleNamespace(strategies_dir=strategies)
    assert api.screen_detail(app, directory.name)[1]["record"]["cohort"]["status"] == "batch_cancelled"
    listed = api.screen_list(app)[1]["strategies"][0]
    assert not listed["first_round_passed"] and listed["cohort_status"] == "batch_cancelled"
    assert path.read_bytes() == original


def test_only_original_frozen_version_is_reserved_after_cancellation(cohort, tmp_path):
    strategies, _, rules = cohort
    directory, _ = scored(strategies, "reused", rules)
    uncreated = make_strategy(strategies, "not_yet", frozen=False)
    core.cancel_batch_scores(strategies, BATCH, [directory.name, uncreated.name])
    state_root = tmp_path / ".cache"
    archived = BatchOperations.screen_members(state_root)
    frozen = json.loads((directory / "凍結.json").read_text())["current"]
    assert uncreated.name not in archived
    assert batch_state.member_cancelled(archived[directory.name], frozen)
    assert not batch_state.member_cancelled(archived[directory.name], {**frozen, "version": 2})
    assert not batch_state.member_cancelled(archived[directory.name], {**frozen, "code_sha256": "x"*64})
    assert not batch_state.member_cancelled({"cancelled_versions": [None]}, {"version": 2})


def test_uncommitted_publication_cannot_promote_an_independent_incumbent(cohort, monkeypatch):
    import numpy as np
    strategies, cohort_dir, rules = cohort
    incumbent, old = scored(strategies, "z_old", rules, n=70, pending=False)
    excluded, prior = scored(strategies, "b_promoted", rules, n=60, pending=False)
    new, entry = scored(strategies, "a_entry", rules, n=100)
    # A and B are orthogonal. Z correlates above 0.7 with both.
    days = list(old["correlation_series"]["daily"])
    x, y = np.random.default_rng(13).normal(size=(2, len(days)))
    x -= x.mean()
    x /= np.linalg.norm(x)
    y -= y.mean()
    y -= np.dot(x, y) * x
    y /= np.linalg.norm(y)
    for directory, record, vector in ((incumbent, old, x + y), (excluded, prior, y), (new, entry, x)):
        record["correlation_series"]["daily"] = dict(zip(days, vector))
        core.write_record(directory, record)
    core._finalize_v2_cohorts({incumbent.name: (incumbent, old)}, strategies_dir=strategies, rules=rules, summary_path=None)
    assert eligible(incumbent, rules, cohort_dir) and not eligible(excluded, rules, cohort_dir)
    with monkeypatch.context() as patch:
        write = core.write_record
        def fail_after_promotion(directory, record):
            if directory == incumbent:
                raise OSError("last incumbent pointer")
            return write(directory, record)
        patch.setattr(core, "write_record", fail_after_promotion)
        with pytest.raises(OSError):
            core.finalize_batch_cohorts(strategies, BATCH, {new.name: 1})
    assert core._stored_record(excluded)["candidate_passed"] and not core._stored_record(excluded).get("published_batch_sha256")
    assert not core.read_record(excluded)["first_round_passed"] and not eligible(excluded, rules, cohort_dir)
    core.cancel_batch_scores(strategies, BATCH, [new.name])
    assert eligible(incumbent, rules, cohort_dir) and not eligible(excluded, rules, cohort_dir)
    assert not eligible(new, rules, cohort_dir)


@pytest.mark.usefixtures("historical_class_a_screening")
def test_cancelled_work_is_rejected_by_queue_and_new_freeze_can_use_normal_dispatch(cohort, tmp_path, monkeypatch):
    from fx.web.screen_jobs import ScreenJobManager
    strategies, _, _ = cohort
    directory = make_strategy(strategies, "dispatch_again")
    frozen = _freeze_v2(directory, directory.name, "A")
    monkeypatch.setattr(ScreenJobManager, "_work", lambda self: None)
    monkeypatch.setattr(core, "validation_log_path", lambda *a, **kw: tmp_path / "validation.log")
    manager = ScreenJobManager(strategies, tmp_path / "data", cwd=tmp_path, state_dir=tmp_path / "_screen",
                               runner=lambda *a, **kw: pytest.fail("cancelled job reached its scorer"))
    try:
        job = manager.submit(directory.name, 1, "local")
        core.cancel_batch_scores(strategies, BATCH, [directory.name])
        queued = manager._jobs[job["id"]]
        queued.update(state="running", worker="local")
        manager._execute(queued)
        assert manager.get(directory.name)["state"] == "cancelled"
        assert manager.submit_batch([{"code": directory.name, "version": 1}], "local",
                                    only_new=True)["rejected"][0]["status"] == "cancelled"
        path = directory / "凍結.json"
        doc = json.loads(path.read_text())
        doc["current"] = {**frozen, "version": 2}
        path.write_text(json.dumps(doc))
        queued = manager.submit_batch([{"code": directory.name, "version": 2}], "local", only_new=True)["jobs"]
        assert len(queued) == 1 and queued[0]["version"] == 2 and "batch_sha256" not in queued[0]
    finally:
        manager.shutdown()


def test_cancelling_new_rules_restores_superseded_artifact_and_actual_old_candidate(cohort, monkeypatch):
    strategies, cohort_dir, rules = cohort
    prior = previous_rules()
    old, base = scored(strategies, "old_rules", prior, pending=False)
    base["gates"].pop("A5")
    base["correlation_series"] = _series("A", revision=1)
    core._finalize_v2_cohorts({old.name: (old, base)}, rules=prior, strategies_dir=strategies, summary_path=None)
    artifact = cohort_dir / "EURUSD-A.json"
    # File identity includes the original formatting, with the same signed logical content.
    saved = json.dumps(json.loads(artifact.read_text()), ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    artifact.write_bytes(saved)
    old_record = (old / core.RECORD_NAME).read_bytes()
    assert eligible(old, prior, cohort_dir)
    new, _ = scored(strategies, "new_rules", rules)
    peer, _ = scored(strategies, "new_rule_peer", rules, pending=False, n=40)
    with monkeypatch.context() as patch:
        save = batch_state.save_publication
        def fail_commit(state, digest, receipt):
            if receipt.get("state") == "published":
                raise OSError("commit interrupted")
            return save(state, digest, receipt)
        patch.setattr(batch_state, "save_publication", fail_commit)
        with pytest.raises(OSError):
            core.finalize_batch_cohorts(strategies, BATCH, {new.name: 1})
    assert core._stored_record(peer)["candidate_passed"] and not eligible(peer, rules, cohort_dir)
    for _ in range(2):
        core.cancel_batch_scores(strategies, BATCH, [new.name])
        assert artifact.read_bytes() == saved and (old / core.RECORD_NAME).read_bytes() == old_record
        assert eligible(old, prior, cohort_dir) and not eligible(new, rules, cohort_dir)
        assert core.read_record(new)["cohort"]["status"] == "batch_cancelled"
        assert not eligible(peer, rules, cohort_dir) and not core.read_record(peer)["first_round_passed"]
        with pytest.raises(core.ScreenRefused):
            core.finalize_batch_cohorts(strategies, BATCH, {new.name: 1})
