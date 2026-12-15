import importlib.util
import json
import pathlib
import sqlite3

import pytest


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "track_main_batch_second_round.py"
spec = importlib.util.spec_from_file_location("track_main_batch_second_round", SCRIPT)
tracker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tracker)


def _fixture(tmp_path):
    db_path = tmp_path / "lineage.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
        CREATE TABLE families(symbol TEXT, family_id TEXT, classification TEXT, source_evidence TEXT,
          source_hash TEXT, max_version_seq INTEGER, upgrades INTEGER, n INTEGER, created_at TEXT);
        CREATE TABLE versions(symbol TEXT, family_id TEXT, version_id TEXT, sequence INTEGER, strategy_code TEXT,
          freeze_fingerprints TEXT, upgrade_reason TEXT, tested_variant TEXT, source_evidence TEXT, created_at TEXT);
        CREATE TABLE first_round_reservations(symbol TEXT, family_id TEXT, version_id TEXT, request_id TEXT,
          request_fingerprint TEXT, ruleset_id TEXT, rules_hash TEXT, created_at TEXT);
        CREATE TABLE holdout_reservations(reservation_id TEXT, symbol TEXT, family_id TEXT, version_id TEXT,
          request_id TEXT, start_utc TEXT, end_exclusive_utc TEXT, ruleset_id TEXT, rules_hash TEXT,
          status TEXT, detail TEXT, created_at TEXT, updated_at TEXT);
        INSERT INTO families VALUES('EURUSD','fam-1','B','{}','hash',1,0,1,'now');
        INSERT INTO versions VALUES('EURUSD','fam-1','CODE1:v1',1,'CODE1','{}',NULL,NULL,'{}','now');
        INSERT INTO first_round_reservations VALUES('EURUSD','fam-1','CODE1:v1','first','fp','two_round_v2','rules','now');
        """)
    report_path = tmp_path / "batch-01.json"
    report_path.write_text(json.dumps({
        "batch": 1,
        "items": [{"key": "idea:I01", "code": "CODE1", "freeze_evidence": {"version": 1}}],
        "source_locks": {"idea:I01": {"family_id": "fam-1", "index_symbol": "EURUSD"}},
        "screen": {"idea:I01": {"code": "CODE1", "version": 1, "symbol": "EURUSD",
                                 "family_id": "fam-1", "category": "first_round_pass",
                                 "first_round_passed": True}},
    }), encoding="utf-8")
    return db_path, report_path, tmp_path / "second-round.jsonl"


def _mature_pipeline(start="2026-01-01T00:00:00Z", as_of="2026-11-20T00:00:00Z"):
    return [{"config": {"id": "pipe-1", "strategy": "CODE1", "version": 1,
                         "symbol": "EURUSD", "start": start},
             "status": {"state": "running", "as_of": as_of}}]


def test_tracker_executes_guarded_entry_once_then_recovers_from_native_receipt(tmp_path):
    db_path, report_path, audit_path = _fixture(tmp_path)
    before = db_path.read_bytes()
    calls = []

    def run_cli(candidate):
        calls.append(candidate["version_id"])
        with sqlite3.connect(db_path) as db:
            db.execute("INSERT INTO holdout_reservations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("reservation", candidate["symbol"], candidate["family_id"], candidate["version_id"],
                        "req", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "two_round_v2", "rules",
                        "consumed", None, "now", "now"))
        audit_path.write_text(json.dumps({"event": "complete", "symbol": candidate["symbol"],
            "family_id": candidate["family_id"], "version_id": candidate["version_id"],
            "holdout": {"n_trades": 5, "expectancy_pips": 1.25}, "completed_at": "now"}) + "\n",
            encoding="utf-8")
        return {"returncode": 0}

    qual = lambda *_a: {"qualified": True, "shadow": {"n_trades": 20}}
    first = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path,
        settings={}, qualification_fn=qual, run_cli=run_cli, pipelines=_mature_pipeline(),
        checked_at="2026-11-20T00:00:00Z")
    assert first["idea:I01"]["state"] == "complete"
    assert first["idea:I01"]["native_result"]["holdout"]["n_trades"] == 5
    written_at = report_path.stat().st_mtime_ns
    second = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path,
        settings={}, qualification_fn=lambda *_a: (_ for _ in ()).throw(AssertionError("must not requalify")),
        run_cli=lambda _candidate: (_ for _ in ()).throw(AssertionError("must not retry consumed family")),
        pipelines=_mature_pipeline(), checked_at="2026-11-20T00:01:00Z")
    assert second["idea:I01"]["state"] == "complete"
    assert calls == ["CODE1:v1"]
    assert report_path.stat().st_mtime_ns == written_at
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert "第二輪資格與原生結論追蹤" in report_path.with_suffix(".md").read_text(encoding="utf-8")
    assert saved["second_round_tracking"]["idea:I01"]["native_result"]["event"] == "complete"
    assert db_path.read_bytes() != before  # only the fixture CLI wrote the simulated native receipt


def test_reserved_without_terminal_audit_is_never_retried(tmp_path):
    db_path, report_path, audit_path = _fixture(tmp_path)
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO holdout_reservations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("reservation", "EURUSD", "fam-1", "CODE1:v1", "req", "start", "end",
                    "two_round_v2", "rules", "reserved", None, "now", "now"))
    calls = []
    result = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path,
        settings={}, qualification_fn=lambda *_a: calls.append("qualification"),
        run_cli=lambda *_a: calls.append("cli"), pipelines=_mature_pipeline(),
        checked_at="2026-11-20T00:00:00Z")
    assert result["idea:I01"]["state"] == "reserved_no_terminal_audit"
    assert result["idea:I01"]["retry_allowed"] is False
    assert calls == []


def test_restart_after_entry_launch_without_receipt_fails_closed(tmp_path):
    db_path, report_path, audit_path = _fixture(tmp_path)
    kwargs = dict(ledger_path=db_path, audit_path=audit_path, settings={}, pipelines=_mature_pipeline(),
                  checked_at="2026-11-20T00:00:00Z")
    try:
        tracker.track_report(report_path, qualification_fn=lambda *_a: {"qualified": True},
            run_cli=lambda _candidate: (_ for _ in ()).throw(KeyboardInterrupt()), **kwargs)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("fixture did not interrupt the entry")
    calls = []
    result = tracker.track_report(report_path,
        qualification_fn=lambda *_a: calls.append("qualification"),
        run_cli=lambda *_a: calls.append("retry"), **kwargs)
    assert result["idea:I01"]["state"] == "native_attempt_uncertain"
    assert result["idea:I01"]["retry_allowed"] is False
    assert calls == []


def test_reports_not_qualified_without_invoking_native_entry(tmp_path):
    db_path, report_path, audit_path = _fixture(tmp_path)
    calls = []
    result = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path,
        settings={}, qualification_fn=lambda *_a: (_ for _ in ()).throw(ValueError("尚無影子資格")),
        run_cli=lambda *_a: calls.append("cli"), pipelines=_mature_pipeline(),
        checked_at="2026-11-20T00:00:00Z")
    assert result["idea:I01"]["state"] == "not_yet_qualified"
    assert calls == []


def test_manual_or_development_pause_wins_after_read_only_qualification(tmp_path):
    db_path, report_path, audit_path = _fixture(tmp_path)
    calls = []
    result = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path,
        settings={}, qualification_fn=lambda *_a: {"qualified": True},
        run_cli=lambda *_a: calls.append("cli"), before_run=lambda: "paused_manual",
        pipelines=_mature_pipeline(), checked_at="2026-11-20T00:00:00Z")
    assert result["idea:I01"]["state"] == "paused_manual"
    assert result["idea:I01"]["qualification"]["qualified"] is True
    assert calls == []


@pytest.mark.parametrize("pipelines", [None, [], "young"])
def test_second_round_no_longer_waits_for_shadow(tmp_path, pipelines):
    """2026-12-16：第二輪在影子之前——沒有影子、影子未滿月數都直接判第二輪資格。"""
    db_path, report_path, audit_path = _fixture(tmp_path)
    calls = []
    result = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path,
        settings={}, qualification_fn=lambda *_a: calls.append("qualify") or {"qualified": True},
        run_cli=None,
        pipelines=_mature_pipeline(start="2026-10-01T00:00:00Z") if pipelines == "young" else pipelines,
        checked_at="2026-11-20T00:00:00Z")
    row = result["idea:I01"]
    assert calls == ["qualify"] and row["state"] == "eligible_waiting_native_entry"
    assert "shadow_registration" not in row


def test_unchanged_shadow_asof_throttles_repeated_qualification(tmp_path):
    db_path, report_path, audit_path = _fixture(tmp_path)
    qual_calls = []
    qualify = lambda *_a: (qual_calls.append("checked") or {"qualified": False})
    tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path, settings={},
        qualification_fn=qualify, run_cli=None, pipelines=_mature_pipeline(),
        checked_at="2026-11-20T00:00:00Z")
    second = tracker.track_report(report_path, ledger_path=db_path, audit_path=audit_path, settings={},
        qualification_fn=qualify, run_cli=None, pipelines=_mature_pipeline(),
        checked_at="2026-11-20T00:01:00Z")
    assert qual_calls == ["checked"]
    assert second["idea:I01"]["last_qualification_at"] == "2026-11-20T00:00:00Z"


def test_ledger_reader_uses_read_only_connection(tmp_path):
    db_path, _report_path, _audit_path = _fixture(tmp_path)
    before = db_path.read_bytes()
    with tracker._read_only_db(db_path) as db:
        try:
            db.execute("INSERT INTO families VALUES('X','x','B','{}','h',0,0,0,'now')")
        except sqlite3.OperationalError as exc:
            assert "readonly" in str(exc).lower()
        else:
            raise AssertionError("lineage connection was writable")
    assert db_path.read_bytes() == before


def test_tracking_rejects_reports_with_altered_key_family_or_fingerprint():
    manifest = {"manifest_sha256": "m", "batches": [{"number": 1, "sha256": "b",
        "keys": ["k"], "family_ids": {"k": "f"},
        "idea_snapshots": {"k": {"fingerprint": "fp"}}}]}
    report = {"batch": 1, "manifest_sha256": "m", "batch_sha256": "b", "keys": ["k"],
              "source_locks": {"k": {"family_id": "f", "fingerprint": "fp"}}}
    assert tracker.report_matches_manifest(report, manifest)
    report["source_locks"]["k"]["family_id"] = "other"
    assert not tracker.report_matches_manifest(report, manifest)
