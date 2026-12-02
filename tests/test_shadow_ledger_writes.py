"""Ruling 2026-11-23: protected ledgers may change only through the shadow service."""
import importlib.util
import json
import pathlib
import sqlite3
from contextlib import closing

import pytest

from fx.shadow import ledger_writes as lw
from fx.shadow.continuation import GapReplayRelease

SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "main_batch_coordinator.py"
spec = importlib.util.spec_from_file_location("main_batch_coordinator_lw", SCRIPT)
coordinator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coordinator)

P = "fxcm-eur-cz1"
Q = "fxcm-eur-ma"


def make_ledger(root, name):
    directory = root / "data" / "shadow" / name
    directory.mkdir(parents=True)
    with closing(sqlite3.connect(directory / "ledger.sqlite3")) as db, db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("CREATE TABLE t (v TEXT)")
    return directory


def write(directory, value):
    uri = (directory / "ledger.sqlite3").resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("INSERT INTO t VALUES (?)", (value,))


def shadow_write(project, names, value, kind="tick"):
    ledger_root = project / "data" / "shadow"
    with lw.record_writes(project, ledger_root, names, owner=f"shadow-{kind}", lease_id="lease-x", kind=kind):
        for name in names:
            write(ledger_root / name, value)


def snapshot(project, names, at):
    shas = {}
    for name in names:
        state = lw.ledger_state(project / "data" / "shadow" / name)
        base = project / "data" / "shadow" / name
        shas[str(base / "ledger.sqlite3")] = state["db"]
        shas[str(base / "ledger.sqlite3-wal")] = state["wal"]
    return {"at_utc": at, "sha256": shas}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    state_dir = tmp_path / ".cache" / "main-batch-coordinator"
    monkeypatch.setattr(coordinator, "STATE_DIR", state_dir)
    monkeypatch.setattr(coordinator, "CHECKPOINT", state_dir / "checkpoint.json")
    monkeypatch.setattr(coordinator, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(coordinator, "LEDGER_ROOT", tmp_path / "data" / "shadow")
    monkeypatch.setattr(coordinator, "json_request",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no HTTP in tests")))
    monkeypatch.setattr(coordinator, "read_quota", lambda: None)
    return tmp_path


def test_protected_sets_agree():
    assert lw.PROTECTED_PIPELINES == tuple(coordinator.OLD_SHADOWS) == GapReplayRelease.target_pipeline_ids


def test_rebuild_review_requires_the_archive_and_exact_new_genesis(tmp_path):
    import hashlib
    from fx.shadow.journal import Journal
    from main_batch_rebuild_review import verify_rebuild

    def at(day):
        return f"2026-11-{day:02d}T00:00:00+00:00"

    archive = tmp_path / "_archive/rebuild-november"
    strategy = b"frozen strategy"
    config = {"id": P, "code_sha256": hashlib.sha256(strategy).hexdigest(),
              "deps_sha256": "old", "source": "demo", "start": at(1)}
    old = Journal(archive / P)
    old.create(config, strategy)
    original = lw.ledger_state(old.directory)
    old.set_status({"state": "old last tick"})
    archived = lw.ledger_state(old.directory)
    receipt = {"name": P, "ledger_sha256": archived["db"], "wal_sha256": archived["wal"]}
    (archive / "archive.json").write_text(json.dumps({"reason": "approved rebuild", "archived_at": at(3),
                                                      "pipelines": [receipt]}))
    fresh = Journal(tmp_path / P)
    fresh.create({**config, "deps_sha256": "new", "source": "real", "start": at(3)}, strategy)
    genesis = lw.ledger_state(fresh.directory)
    fresh.set_status({"state": "new first tick"})
    latest = lw.ledger_state(fresh.directory)
    rows = [{"pipeline": P, "seq": 1, "utc": at(2), "before": original, "after": archived},
            {"pipeline": P, "seq": 2, "utc": at(4), "before": genesis, "after": latest}]
    before, after = {"at_utc": at(1), P: original}, {"at_utc": at(5), P: latest}

    def review():
        return verify_rebuild(tmp_path, [P], before, after, after, rows, lambda snapshot: {P: snapshot[P]})

    assert review()["pipelines"][P]["first_new_seq"] == 2
    rows[1]["before"] = original
    with pytest.raises(ValueError, match="新帳第一筆"):
        review()
    rows[1]["before"] = genesis
    old.set_status({"state": "foreign archive change"})
    with pytest.raises(ValueError, match="封存檔"):
        review()


def test_rebuild_halt_requires_fresh_confirmation_and_preserves_other_holds(project, monkeypatch):
    import main_batch_rebuild_review as rebuild
    base = {"at_utc": coordinator.now(), "sha256": {}}
    path = _halted_fixture(project, monkeypatch, base)
    cp = coordinator.load_checkpoint()
    cp["halted"]["reason"] = coordinator.FOREIGN_LEDGER_WRITE
    coordinator.save_checkpoint(cp)
    report = json.loads(path.read_bytes())
    report["stopped_at"] = coordinator.FOREIGN_LEDGER_WRITE
    report["screen"] = {"k1": {"state": "held"}}
    coordinator.write_report(report)
    proof = {"archive": "verified manifest", "pipelines": {P: {}}, "reason": "documented replacement"}
    updates = {}
    monkeypatch.setattr(rebuild, "inspect", lambda *a, **kw: (base, [], proof, dict(updates), "review-hash"))
    apply = {"apply": True, "manual_ruling": "認列本次", "expected_batch": 1, "review_id": "review-hash"}
    assert coordinator.reconcile_ledger_halt(**apply)["state"] == "unproven"
    updates["k1"] = {"state": "skipped", "category": "released_before_screen"}
    assert coordinator.reconcile_ledger_halt(**{**apply, "review_id": "older"})["state"] == "unproven"
    assert coordinator.load_checkpoint()["halted"] and json.loads(path.read_bytes())["screen"]["k1"]["state"] == "held"
    assert coordinator.reconcile_ledger_halt(**apply)["applied"]
    assert coordinator.load_checkpoint()["next_batch"] == 2
    assert json.loads(path.read_bytes())["screen_category_counts"] == {"released_before_screen": 1}


def test_missing_and_empty_wal_are_one_state(tmp_path):
    (tmp_path / "ledger.sqlite3").write_bytes(b"x")
    missing = lw.ledger_state(tmp_path)
    (tmp_path / "ledger.sqlite3-wal").write_bytes(b"")
    assert lw.ledger_state(tmp_path) == missing
    (tmp_path / "ledger.sqlite3-wal").write_bytes(b"frames")
    assert lw.ledger_state(tmp_path) != missing


def test_record_writes_journals_only_real_changes_and_links_hashes(project):
    d = make_ledger(project, P)
    before = lw.ledger_state(d)
    shadow_write(project, [P], "a")
    with lw.record_writes(project, d.parent, [P], owner="o", lease_id="l", kind="tick"):
        pass  # no write -> no entry
    with lw.record_writes(project, d.parent, [P], owner="o", lease_id=None, kind="tick"):
        write(d, "unofficial-root")  # lease no-op -> nothing journaled
    entries = lw.read_journal(lw.journal_path(project))
    assert len(entries) == 1
    entry = entries[0]
    assert entry["before"] == before and entry["prev_entry_sha256"] == lw.GENESIS
    assert entry["writer"]["service"] == "shadow-service" and entry["writer"]["lease_id"] == "lease-x"
    shadow_write(project, [P], "b")
    entries = lw.read_journal(lw.journal_path(project))
    assert entries[1]["prev_entry_sha256"] == entries[0]["entry_sha256"]
    assert entries[1]["after"] == lw.ledger_state(d)


def test_failed_transaction_still_journals_partial_change(project):
    d = make_ledger(project, P)
    with pytest.raises(ValueError):
        with lw.record_writes(project, d.parent, [P], owner="o", lease_id="l", kind="tick"):
            write(d, "partial")
            raise ValueError("boom")
    (entry,) = lw.read_journal(lw.journal_path(project))
    assert entry["outcome"] == "error:ValueError" and entry["after"] == lw.ledger_state(d)


def test_chain_passes_for_shadow_only_writes_and_unchanged(project):
    make_ledger(project, P)
    make_ledger(project, Q)
    base = snapshot(project, [P, Q], coordinator.now())
    assert coordinator.check_old_ledger_integrity(base, base)["ok"] is True
    shadow_write(project, [P], "a")
    shadow_write(project, [P, Q], "b", kind="gap-replay")  # replay touches several at once
    shadow_write(project, [P], "c")
    result = coordinator.check_old_ledger_integrity(base, snapshot(project, [P, Q], coordinator.now()))
    assert result["ok"] is True and result["unchanged"] is False
    assert result["pipelines"][P]["entries"] == [1, 2, 4]
    assert result["pipelines"][Q]["entries"] == [3]
    kinds = [e["kind"] for e in lw.read_journal(lw.journal_path(project))]
    assert kinds == ["tick", "gap-replay", "gap-replay", "tick"]


@pytest.mark.parametrize("where", ["before_first", "between", "after_last", "no_shadow_write"])
def test_foreign_write_anywhere_is_detected(project, where):
    d = make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    if where == "before_first":
        write(d, "foreign")
    if where != "no_shadow_write":
        shadow_write(project, [P], "a")
    if where == "between":
        write(d, "foreign")
    if where != "no_shadow_write":
        shadow_write(project, [P], "b")
    if where in ("after_last", "no_shadow_write"):
        write(d, "foreign")
    result = coordinator.check_old_ledger_integrity(base, snapshot(project, [P], coordinator.now()))
    assert result["ok"] is False
    assert str(d / "ledger.sqlite3") in result["foreign_files"]


def test_shadow_writes_before_baseline_do_not_excuse_later_foreign_write(project):
    d = make_ledger(project, P)
    shadow_write(project, [P], "old")
    base = snapshot(project, [P], "2999-01-01T00:00:00+00:00")  # baseline after all entries
    write(d, "foreign")
    result = coordinator.check_old_ledger_integrity(base, snapshot(project, [P], coordinator.now()))
    assert result["ok"] is False


@pytest.mark.parametrize("tamper", ["edit_after", "drop_middle", "partial_tail", "foreign_writer"])
def test_tampered_journal_fails_closed(project, tamper):
    make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    for value in "abc":
        shadow_write(project, [P], value)
    path = lw.journal_path(project)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    if tamper == "edit_after":
        row = json.loads(lines[1])
        row["after"]["db"] = "0" * 64
        lines[1] = json.dumps(row) + "\n"
    elif tamper == "drop_middle":
        del lines[1]
    elif tamper == "partial_tail":
        lines[-1] = lines[-1][:20]
    else:
        row = json.loads(lines[2])
        row["writer"]["service"] = "batch"
        row["entry_sha256"] = lw.entry_digest(row)
        lines[2] = json.dumps(row) + "\n"
    path.write_text("".join(lines), encoding="utf-8")
    with pytest.raises(lw.JournalCorrupt):
        lw.read_journal(path)
    result = coordinator.check_old_ledger_integrity(base, snapshot(project, [P], coordinator.now()))
    assert result["ok"] is False and "corrupt" in result["error"]


def _halted_fixture(project, monkeypatch, base):
    report = {"batch": 1, "batch_sha256": "b1", "manifest_sha256": "m", "plan_id": "p1",
              "generation_state": "done", "items": [{"key": "k1", "code": None, "status": "skipped"}],
              "keys": ["k1"], "screen": {}, "old_ledgers_before": base,
              "old_ledgers_after": base, "stopped_at": "四本保護賬本 SHA 有變化",
              "changed_ledger_files": ["x"], "old_ledger_integrity": {"unchanged": False}}
    path = coordinator.write_report(report)
    checkpoint = {"schema_version": 1, "manifest_sha256": "m", "next_batch": 1, "active_batch": None,
                  "completed": {}, "halted": {"batch": 1, "report": str(path),
                                              "reason": "四本保護賬本 SHA 有變化"}}
    coordinator.save_checkpoint(checkpoint)
    monkeypatch.setattr(coordinator, "load_manifest",
                        lambda: {"manifest_sha256": "m", "batches": [{"number": 1, "sha256": "b1"}]})
    monkeypatch.setattr(coordinator, "generation_failure_category", lambda row: "材料本身")
    return path


def test_reconcile_unproven_changes_nothing(project, monkeypatch):
    d = make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    path = _halted_fixture(project, monkeypatch, base)
    write(d, "foreign")
    cp_before = coordinator.CHECKPOINT.read_bytes()
    report_before = path.read_bytes()
    for apply in (False, True):
        result = coordinator.reconcile_ledger_halt(
            apply=apply, current_snapshot=snapshot(project, [P], coordinator.now()))
        assert result["state"] == "unproven" and result["applied"] is False
    assert coordinator.CHECKPOINT.read_bytes() == cp_before and path.read_bytes() == report_before


def test_reconcile_proven_dry_run_then_apply_is_idempotent(project, monkeypatch):
    make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    path = _halted_fixture(project, monkeypatch, base)
    shadow_write(project, [P], "a", kind="gap-replay")
    shadow_write(project, [P], "b")
    current = snapshot(project, [P], coordinator.now())
    dry = coordinator.reconcile_ledger_halt(apply=False, current_snapshot=current)
    assert dry["state"] == "proven_dry_run" and dry["applied"] is False
    assert coordinator.load_checkpoint()["halted"]
    done = coordinator.reconcile_ledger_halt(apply=True, current_snapshot=current)
    assert done["state"] == "reconciled"
    checkpoint = coordinator.load_checkpoint()
    assert "halted" not in checkpoint and checkpoint["next_batch"] == 2
    assert checkpoint["completed"]["1"]["plan_id"] == "p1"
    assert checkpoint["completed"]["1"]["ledger_halt_review"]["ruling_date"] == "2026-11-23"
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["stopped_at"] is None and report["ledger_halt_review"]["original_reason"]
    assert "changed_ledger_files" not in report and report["old_ledger_integrity"]["ok"] is True
    backup = pathlib.Path(done["backup"])
    assert json.loads((backup / "checkpoint.json").read_text())["halted"]["batch"] == 1
    assert (backup / "batch-01.json").is_file() and (backup / "batch-01.md").is_file()
    assert "停批覆核" in path.with_suffix(".md").read_text(encoding="utf-8")
    again = coordinator.reconcile_ledger_halt(apply=True, current_snapshot=current)
    assert again["state"] == "already_reconciled" and again["applied"] is False
    assert coordinator.load_checkpoint()["next_batch"] == 2


def test_reconcile_refuses_halt_with_another_reason(project, monkeypatch):
    make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    _halted_fixture(project, monkeypatch, base)
    monkeypatch.setattr(coordinator, "generation_failure_category", lambda row: "狀態未知")
    result = coordinator.reconcile_ledger_halt(apply=True, current_snapshot=base)
    assert result["state"] == "unproven" and any("another reason" in p for p in result["problems"])


def test_batch_completion_accepts_shadow_writes_and_halts_on_foreign(project, monkeypatch):
    """wait_for_batch: the halt decision uses the new rule."""
    d = make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    shadow_write(project, [P], "a")
    ok = coordinator.check_old_ledger_integrity(base, snapshot(project, [P], coordinator.now()))
    assert ok["ok"] is True
    write(d, "foreign")
    bad = coordinator.check_old_ledger_integrity(base, snapshot(project, [P], coordinator.now()))
    assert bad["ok"] is False
    md = coordinator.report_to_markdown({"batch": 1, "keys": [], "old_ledgers_before": base,
                                         "old_ledgers_after": base, "old_ledger_integrity": bad})
    assert "非影子服務改動的檔案" in md and str(d / "ledger.sqlite3") in md


def test_cli_journaled_is_noop_without_official_lease():
    from contextlib import nullcontext
    from fx.shadow.cli import _journaled
    assert isinstance(_journaled(pathlib.Path("/nonexistent"), (P,), "o", None, "tick"), nullcontext)


def test_shadow_run_tick_is_journaled_under_its_lease(tmp_path, monkeypatch):
    """The real `_run` loop wraps each protected tick in the journal (wiring check)."""
    from contextlib import contextmanager
    from fx.shadow import cli
    d = make_ledger(tmp_path, P)
    root = d.parent

    class FakeJournal:
        directory = d

        def info(self):
            return {"symbol": "EURUSD"}, {}

    class FakePipeline:
        host = None

        def __init__(self, journal, *_a, **_k):
            self.journal = journal

        def tick(self):
            write(self.journal.directory, "tick")

        def close(self):
            pass

    leases = []

    @contextmanager
    def fake_lease(owner, ledger_root=None):
        leases.append(owner)
        yield "lease-from-test"

    monkeypatch.setattr(cli, "journals", lambda _root: [FakeJournal()])
    monkeypatch.setattr(cli, "Pipeline", FakePipeline)
    monkeypatch.setattr(cli, "_shadow_write_lease", fake_lease)
    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "_record_shadow_pass", lambda *a, **k: None)
    before = lw.ledger_state(d)
    assert cli._run(root, None, once=True, poll_seconds=1, closures={}, delay_s=0) == 0
    (entry,) = lw.read_journal(lw.journal_path(tmp_path))
    assert leases == [f"shadow-tick:{P}"]
    assert entry["before"] == before and entry["after"] == lw.ledger_state(d)
    assert entry["writer"]["lease_owner"] == f"shadow-tick:{P}" and entry["kind"] == "tick"


def test_reconcile_manual_ruling_releases_only_when_no_other_problem(project, monkeypatch):
    """鏈證不出時可按用戶人工裁定放行並記入報告；其他問題仍擋。"""
    d = make_ledger(project, P)
    base = snapshot(project, [P], coordinator.now())
    path = _halted_fixture(project, monkeypatch, base)
    write(d, "foreign")
    cur = snapshot(project, [P], coordinator.now())
    ruling = "用戶 2026-11-23 人工裁定放行"
    assert coordinator.reconcile_ledger_halt(apply=False, current_snapshot=cur, manual_ruling=ruling)["state"] == "manual_dry_run"
    monkeypatch.setattr(coordinator, "generation_failure_category", lambda row: "狀態未知")
    blocked = coordinator.reconcile_ledger_halt(apply=True, current_snapshot=cur, manual_ruling=ruling)
    assert blocked["state"] == "unproven" and coordinator.load_checkpoint()["halted"]
    monkeypatch.setattr(coordinator, "generation_failure_category", lambda row: "材料本身")
    done = coordinator.reconcile_ledger_halt(apply=True, current_snapshot=cur, manual_ruling=ruling)
    assert done["state"] == "reconciled" and "halted" not in coordinator.load_checkpoint()
    review = json.loads(path.read_text(encoding="utf-8"))["ledger_halt_review"]
    assert review["manual_ruling"] == ruling and "人工裁定" in review["verdict"]
