"""Lifecycle acceptance with generated data only. Production code decides every pass and failure."""
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.data import store
from fx.screen import v2_second_round as round2
from fx.screen.v2_holdout_status import second_round_verdict
from fx.shadow import enroll, runner
from lifecycle_lab import (CODE, DUPLICATE, HOST, SOURCE, SYMBOL, WEAK, count_holdout_reads, enrollment_time,
                           freeze_costs, git, initialize, isolate, mature_shadow, mount_and_draft, mount_console,
                           register_batch, run_guarded, scan, stop_process, submit_first_round, synthetic_market, track)


@pytest.fixture(scope="module")
def first_round(tmp_path_factory):
    root = tmp_path_factory.mktemp("synthetic-first-round")
    initialize(root)
    with pytest.MonkeyPatch.context() as patch:
        isolate(root, patch)
        receipts = submit_first_round(root, (CODE, DUPLICATE, WEAK))
        register_batch(root, receipts, patch)
    return root


@pytest.fixture
def installation(tmp_path, first_round, monkeypatch):
    # Each scenario forks the whole installation at its published batch boundary, with its own once-only ledger.
    shutil.copytree(first_round, tmp_path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    return tmp_path, isolate(tmp_path, monkeypatch)


@pytest.fixture
def candidate(installation, monkeypatch):
    root, settings = installation
    start = enrollment_time()
    monkeypatch.setattr(runner, "now_utc", lambda: start)
    monkeypatch.setattr(round2, "_utc_now", lambda: (start - pd.Timedelta(minutes=1)).to_pydatetime())
    return root, settings, start


def holdout_market(root, *, trend=1):
    store.merge_write(root / "data", SYMBOL, synthetic_market("2025-01-01", "2025-06-01", trend=trend))


@pytest.fixture
def passed_holdout(candidate, monkeypatch):
    root, settings, start = candidate
    holdout_market(root)
    sha, profile = freeze_costs()
    original = profile.read_bytes()
    reads = count_holdout_reads(root, monkeypatch)
    assert scan(settings)["auto"] == []
    admissions = track(root, settings, run_cli=run_guarded)
    assert set(admissions) == {CODE}
    assert admissions[CODE]["state"] == "complete", admissions[CODE]
    assert admissions[CODE]["reservation"]["status"] == "consumed"
    assert admissions[CODE]["native_result"]["profile_sha256"] == sha
    assert second_round_verdict(CODE, 1)["passed"]
    yield root, settings, start
    assert track(root, settings, run_cli=run_guarded)[CODE]["state"] == "complete"
    assert reads == [SYMBOL] and profile.read_bytes() == original


@pytest.fixture
def shadow(passed_holdout):
    root, settings, start = passed_holdout
    result = scan(settings)
    assert len(result["auto"]) == 1, result
    journal, = runner.journals(runner.journal_root())
    assert pd.Timestamp(journal.info()[0]["start"]) == start
    return root, settings, start, journal


def deny_mount(root, settings, monkeypatch, *, failed):
    from fx.web.api import ApiError

    mounts = mount_console(root, settings, monkeypatch)
    judgment = mounts.eligibility(CODE)
    assert not judgment["eligible"]
    assert {check["key"] for check in judgment["checks"] if not check["ok"]} == failed, judgment
    with pytest.raises(ApiError) as err:
        mounts.mount({"account": SOURCE, "strategy": CODE})
    assert err.value.status == 409 and mounts.store.list() == []


def test_first_round_and_correlation(installation, monkeypatch):
    from fx.screen.core import read_record

    root, settings = installation
    winner, redundant, failed = [read_record(root / "strategies" / code) for code in (CODE, DUPLICATE, WEAK)]
    assert winner["first_round_passed"] is True, winner["gates"]
    assert redundant["statistical_passed"] and not redundant["first_round_passed"]
    assert redundant["cohort"]["status"] == "redundant"
    assert failed["gates"]["5"]["status"] == "fail" and not failed["first_round_passed"]
    report = json.loads((root / "reports" / "batch-01.json").read_text())
    assert report["second_round_pending"] == {CODE: {"state": "awaiting_holdout"}}
    reads = count_holdout_reads(root, monkeypatch)
    assert set(track(root, settings)) == {CODE}
    view = scan(settings)
    assert {r["strategy"] for r in view["skipped"]} == {DUPLICATE, WEAK}
    assert view["auto"] == [] and reads == []


def test_candidate_reaches_unsigned_draft(shadow, monkeypatch):
    root, settings, start, journal = shadow
    early = start + pd.DateOffset(weeks=7)
    mature_shadow(journal, end=early)
    monkeypatch.setattr(round2, "_utc_now", lambda: early.to_pydatetime())
    early_proof = runner.reconcile(journal)
    assert early_proof["passed"] and early_proof["n_trades"] >= 20
    assert not round2.shadow_qualification(CODE)["passed"]
    deny_mount(root, settings, monkeypatch, failed={"shadow"})

    end = start + pd.DateOffset(months=3, weeks=1)
    monkeypatch.setattr(round2, "_utc_now", lambda: end.to_pydatetime())
    mature_shadow(journal, end=end)
    proof = round2.shadow_qualification(CODE)
    assert proof["passed"], (proof, journal.info()[1])
    assert proof["proof"]["shadow_closed_trades"] >= 20
    assert all(proof["proof"]["shadow_reconciliation"]["checks"].values())
    mount_and_draft(root, settings, journal, monkeypatch)
    assert scan(settings)["auto"] == [journal.directory.name]


def test_unfrozen_cost_stops_before_reservation(candidate, monkeypatch):
    root, settings, _ = candidate
    holdout_market(root)
    reads = count_holdout_reads(root, monkeypatch)
    outcome = track(root, settings, run_cli=run_guarded)[CODE]
    assert outcome["state"] == "eligible_entry_rejected_without_reservation", outcome
    assert "成本" in outcome["native_cli_error"] and not outcome["reservation"] and not outcome["audit_events"]
    assert second_round_verdict(CODE, 1)["state"] == "none"
    assert not scan(settings)["auto"] and reads == []


def test_another_verified_freeze_cannot_use_old_screen(candidate, monkeypatch):
    from fx.stratgen.freeze import freeze_status

    root, settings, _ = candidate
    rel = Path("strategies") / CODE
    # Deploy previously verified, frozen v2; the v1 validation receipt stays in its original location.
    git(root, "restore", "--source=synthetic-v2", "--worktree", "--", rel.as_posix())
    assert freeze_status(root / rel)["version"] == 2 and freeze_status(root / rel)["status"] == "frozen"
    freeze_costs()
    holdout_market(root)
    reads = count_holdout_reads(root, monkeypatch)
    outcome = track(root, settings, run_cli=run_guarded)[CODE]
    assert outcome["state"] == "not_yet_qualified", outcome
    assert not outcome["reservation"] and not outcome["audit_events"]
    assert not scan(settings)["auto"] and reads == []


def test_loss_in_second_round_closes_family(candidate, monkeypatch):
    root, settings, _ = candidate
    holdout_market(root, trend=-1)
    freeze_costs()
    reads = count_holdout_reads(root, monkeypatch)
    for _ in range(2):
        outcome = track(root, settings, run_cli=run_guarded)[CODE]
        assert outcome["state"] == "failed_closed", outcome
        # The steep synthetic loss now stops the simulation before the expectancy gate.
        assert "保留段模擬餘額已耗盡" in outcome["native_result"]["reason"]
        assert outcome["retry_allowed"] is False
    assert second_round_verdict(CODE, 1)["state"] == "failed"
    assert not scan(settings)["auto"] and reads == [SYMBOL]
    deny_mount(root, settings, monkeypatch, failed={"holdout", "shadow"})


def test_mature_time_with_insufficient_closed_trades(shadow, monkeypatch):
    root, settings, start, journal = shadow
    end = start + pd.DateOffset(months=3, weeks=1)
    monkeypatch.setattr(round2, "_utc_now", lambda: end.to_pydatetime())
    mature_shadow(journal, end=end, wide_spread_after=start + pd.DateOffset(weeks=2))
    replay = runner.reconcile(journal)
    assert replay["passed"] and 0 < replay["n_trades"] < 20, replay
    assert pd.Timestamp(replay["as_of"]) >= start + pd.DateOffset(months=3)
    assert not round2.shadow_qualification(CODE)["passed"]
    deny_mount(root, settings, monkeypatch, failed={"shadow"})


def test_inconsistent_worker_trade_blocks_qualification(shadow, monkeypatch):
    from fx.shadow.remote import RemoteWorker

    root, settings, start, journal = shadow
    end = start + pd.DateOffset(months=3, weeks=1)
    monkeypatch.setattr(round2, "_utc_now", lambda: end.to_pydatetime())
    send = RemoteWorker._request

    def damaged_reply(self, payload, timeout=None):
        reply = send(self, payload, timeout)
        if payload["op"] == "advance":
            assert reply["ledgers"]["trades"]
            reply["ledgers"]["trades"][0]["exit_reason"] = "synthetic-transport-error"
        return reply

    monkeypatch.setattr(RemoteWorker, "_request", damaged_reply)
    # The production worker speaks its usual JSONL over a local pipe to this environment's Python.
    host = SimpleNamespace(id=HOST, worker_command=lambda: [sys.executable, "-m", "fx.shadow.worker"])
    mature_shadow(journal, end=end, host=host)
    assert journal.info()[1]["executor"] == HOST
    replay = runner.reconcile(journal)
    assert replay["n_trades"] >= 20 and pd.Timestamp(replay["as_of"]) >= start + pd.DateOffset(months=3)
    assert {key for key, passed in replay["checks"].items() if not passed} == {"trades"}
    assert not round2.shadow_qualification(CODE)["passed"]
    deny_mount(root, settings, monkeypatch, failed={"shadow"})


def test_restart_after_reserved_reader_crashes(candidate, monkeypatch):
    root, settings, start = candidate
    holdout_market(root)
    freeze_costs()
    stop_process(root, "holdout-read", start)
    report = json.loads((root / "reports" / "batch-01.json").read_text())
    assert report["second_round_tracking"][CODE]["state"] == "native_entry_started"
    assert second_round_verdict(CODE, 1)["state"] == "reserved"
    reads = count_holdout_reads(root, monkeypatch)
    for _ in range(2):
        row = track(root, settings, run_cli=run_guarded)[CODE]
        assert row["state"] == "reserved_no_terminal_audit" and row["retry_allowed"] is False
        assert [event["event"] for event in row["audit_events"]] == ["reserved"]
    assert not scan(settings)["auto"] and reads == []


def test_restart_after_shadow_registration(passed_holdout, monkeypatch):
    root, settings, start = passed_holdout
    stop_process(root, "journal-created", start)
    shadow_root = runner.journal_root()
    journal, = runner.journals(shadow_root)
    assert not enroll.read_state(shadow_root)["enrolled"]
    config_before, status_before = journal.info()
    inode = (journal.directory / "ledger.sqlite3").stat().st_ino
    monkeypatch.setattr(runner, "now_utc", lambda: start + pd.Timedelta(days=1))
    assert pd.Timestamp(config_before["start"]) == start
    for _ in range(2):
        assert scan(settings)["auto"] == [journal.directory.name]
        recovered, = runner.journals(shadow_root)
        assert recovered.info() == (config_before, status_before)
        assert (recovered.directory / "ledger.sqlite3").stat().st_ino == inode
    assert enroll.read_state(shadow_root)["enrolled"][journal.directory.name]["note"] == "重啟後補記"
