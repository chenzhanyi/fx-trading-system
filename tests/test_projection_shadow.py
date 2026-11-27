import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import pytest

from fx.shadow.journal import Journal
from fx.web import projection_shadow
from fx.web.projection import get_projection


def _app(tmp_path, *, closed=True):
    runs = tmp_path / "runs"
    operations = runs / "_operations"
    operations.mkdir(parents=True)
    (operations / "admission.json").write_text(json.dumps({
        "schema": "fx-operation-admission-v1", "closed": closed,
        "closed_at": "2026-11-27T00:02:00Z" if closed else None,
        "released_at": "2026-11-27T00:02:00Z" if not closed else None}))
    return SimpleNamespace(shadow_root=tmp_path / "shadow", runs_dir=runs)


def _checkpoint(journal):
    db = sqlite3.connect(journal.path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


def test_shadow_projection_reads_journals_and_persisted_failover_history(tmp_path, monkeypatch):
    root = tmp_path / "shadow"
    journal = Journal(root / "pipe-1")
    journal.create({"id": "pipe-1", "strategy": "sample", "version": 3,
                    "source": "fxcm-usdreal03", "symbol": "XAUUSD", "timeframe": "M1",
                    "spec": {"pip_size": 0.0001},
                    "cost": {"mode": "fixed", "spread_pips": 1.2, "slippage_pips": 0.1}}, b"strategy")
    journal.set_status({"state": "current", "as_of": "2026-11-27T00:02:00Z",
                        "last_bar_time": "2026-11-27T00:00:00Z",
                        "last_bar_source": "fxcm-usddemo02"})
    db = sqlite3.connect(journal.path)
    db.execute("INSERT INTO bars VALUES (?, ?)", (1795737600000000000,
               json.dumps({"time": "2026-11-27T00:00:00Z", "source": "fxcm-usddemo02",
                           "point": 0.00001, "ask_spread_pts": 12,
                           "ask_provenance": "canonical_source_view", "ask_rule": "live_avg",
                           "backfill": False})))
    db.commit()
    db.close()
    _checkpoint(journal)
    (journal.directory / "feed_switches.jsonl").write_text(json.dumps({
        "time": "2026-11-27T00:01:00Z", "recorded_at": "2026-11-27T00:02:00Z",
        "pipeline": "pipe-1", "from": "fxcm-usdreal03", "to": "fxcm-usddemo02",
        "reason": "primary_unavailable"}) + "\n")
    before = journal.path.read_bytes()
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {"XAUUSD": {
        "mode": "failover", "enabled": True, "primary": "fxcm-usdreal03",
        "backup": "fxcm-usddemo02", "grace_seconds": 120}})

    app = _app(tmp_path)
    app.registry = {"sample": SimpleNamespace(title="完整影子策略標題")}
    result = projection_shadow.shadow(app, now="2026-11-27T00:03:00Z")

    assert result["cards"][0]["display_message"] == "系統停機中（admission 關閉）"
    assert result["counts"] == {"waiting": {"count": 1, "ids": ["pipe-1"]}}
    row = result["pipelines"][0]
    assert row["card"]["state"] == "waiting"
    assert row["card"]["reason_code"] == "SHADOW_ADMISSION_CLOSED"
    assert row["last_qualified_m1_at"] == "2026-11-27T00:00:00+00:00"
    assert row["cursor"] == "2026-11-27T00:02:00+00:00"
    assert row["current_source"] is None
    assert row["last_source"] == "fxcm-usddemo02"
    assert row["strategy_title"] == "完整影子策略標題"
    assert row["failover"]["primary"] == "fxcm-usdreal03"
    assert row["failover"]["backup"] == "fxcm-usddemo02"
    assert row["failover"]["state"] == "waiting"
    assert row["failover"]["source_transitions"][0]["reason"] == "primary_unavailable"
    assert row["cost"]["configured_estimate"]["spread_pips"] == 1.2
    assert row["cost"]["measured_quote"]["spread_pips"] == pytest.approx(1.2)
    assert row["cost"]["estimated_quote"] is None
    assert len(result["cards"]) == 1
    assert journal.path.read_bytes() == before


def test_closed_admission_keeps_one_hour_old_market_evidence_in_waiting_count(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-old")
    journal.create({"id": "pipe-old", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    journal.set_status({"state": "current", "as_of": "2026-11-27T00:00:00Z",
                        "last_bar_time": "2026-11-26T23:00:00Z",
                        "last_bar_source": "fxcm-usdreal03"})
    _checkpoint(journal)
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})

    result = projection_shadow.shadow(_app(tmp_path, closed=True), now="2026-11-27T00:00:00Z")

    assert result["counts"] == {"waiting": {"count": 1, "ids": ["pipe-old"]}}
    row = result["pipelines"][0]
    assert row["card"]["state"] == "waiting"
    assert row["card"]["reason_code"] == "SHADOW_ADMISSION_CLOSED"
    assert row["last_qualified_m1_at"] == "2026-11-26T23:00:00+00:00"


def test_bad_route_yaml_isolated_to_source_and_keeps_admission_and_pipelines(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-route")
    journal.create({"id": "pipe-route", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)
    bad_config = tmp_path / "shadow_feed_merge.yaml"
    bad_config.write_text("symbols: [unterminated\n")
    monkeypatch.setattr("fx.shadow.feed.FEED_CONFIG", bad_config)

    result = projection_shadow.shadow(_app(tmp_path, closed=False), now="2026-11-27T00:12:00Z")

    assert result["cards"][0]["entity_id"] == "admission"
    assert len(result["pipelines"]) == 1
    assert result["source_errors"] == [{"source": "shadow_feed_merge.yaml",
                                        "reason_code": "PROJECTION_SOURCE_ERROR"}]


def test_bad_bool_tag_route_yaml_catches_key_error_with_source_class(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-bool")
    journal.create({"id": "pipe-bool", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)
    bad_config = tmp_path / "shadow_feed_merge.yaml"
    bad_config.write_text("schema_version: 1\nsymbols:\n  XAUUSD:\n    enabled: !!bool ture\n")
    monkeypatch.setattr("fx.shadow.feed.FEED_CONFIG", bad_config)

    status, response = get_projection(_app(tmp_path, closed=False), "shadow", now="2026-11-27T00:12:00Z")
    result = response["panels"]["shadow"]

    assert status == 200
    assert result["cards"][0]["entity_id"] == "admission"
    assert len(result["pipelines"]) == 1
    assert result["pipelines"][0]["id"] == "pipe-bool"
    assert result["pipelines"][0]["configured_source"] == "fxcm-usdreal03"
    assert result["cards"][0]["reason_code"] == "ADMISSION_OPEN"
    assert result["source_errors"] == [{"source": "shadow_feed_merge.yaml",
                                        "reason_code": "PROJECTION_SOURCE_ERROR"}]
    assert result["source_details"] == [{"source": "shadow_feed_merge.yaml",
                                         "reason_code": "PROJECTION_SOURCE_ERROR",
                                         "exception_class": "KeyError"}]


def test_runtime_route_loader_error_isolated_with_source_class(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-runtime")
    journal.create({"id": "pipe-runtime", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)

    def fail_routes():
        raise RuntimeError("config loader failed")

    monkeypatch.setattr("fx.shadow.feed.load_routes", fail_routes)
    status, response = get_projection(_app(tmp_path, closed=False), "shadow", now="2026-11-27T00:12:00Z")
    result = response["panels"]["shadow"]

    assert status == 200
    assert result["cards"][0]["entity_id"] == "admission"
    assert len(result["pipelines"]) == 1
    assert result["pipelines"][0]["id"] == "pipe-runtime"
    assert result["pipelines"][0]["configured_source"] == "fxcm-usdreal03"
    assert result["cards"][0]["reason_code"] == "ADMISSION_OPEN"
    assert result["source_errors"] == [{"source": "shadow_feed_merge.yaml",
                                        "reason_code": "PROJECTION_SOURCE_ERROR"}]
    assert result["source_details"] == [{"source": "shadow_feed_merge.yaml",
                                         "reason_code": "PROJECTION_SOURCE_ERROR",
                                         "exception_class": "RuntimeError"}]


def test_bad_admission_and_ledger_keep_healthy_pipeline_and_source_classes(tmp_path, monkeypatch):
    root = tmp_path / "shadow"
    corrupt = root / "pipe-corrupt"
    corrupt.mkdir(parents=True)
    (corrupt / "ledger.sqlite3").write_bytes(b"not a sqlite database")
    healthy = Journal(root / "pipe-healthy")
    healthy.create({"id": "pipe-healthy", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(healthy)
    app = _app(tmp_path, closed=False)
    (app.runs_dir / "_operations" / "admission.json").write_text("{")
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})

    _, response = get_projection(app, "shadow", now="2026-11-27T00:12:00Z")
    result = response["panels"]["shadow"]

    assert result["cards"][0]["reason_code"] == "ADMISSION_READ_ERROR"
    assert {row["id"] for row in result["pipelines"]} == {"pipe-corrupt", "pipe-healthy"}
    assert result["counts"]["unknown"]["ids"] == ["pipe-corrupt"]
    assert result["source_details"] == [
        {"source": "admission.json", "reason_code": "PROJECTION_SOURCE_ERROR",
         "exception_class": "JSONDecodeError"},
        {"source": "ledger.sqlite3", "pipeline_id": "pipe-corrupt",
         "reason_code": "PROJECTION_SOURCE_ERROR", "exception_class": "DatabaseError"},
    ]


def test_switch_read_runtime_error_is_local_source_failure(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-switch-read")
    journal.create({"id": "pipe-switch-read", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)
    log = journal.directory / "feed_switches.jsonl"
    log.write_text("{}\n")
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})
    path_open = Path.open

    def fail_log(self, *args, **kwargs):
        if self == log:
            raise RuntimeError("switch log read failed")
        return path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_log)
    _, response = get_projection(_app(tmp_path, closed=False), "shadow", now="2026-11-27T00:12:00Z")
    result = response["panels"]["shadow"]

    assert len(result["pipelines"]) == 1
    assert result["pipelines"][0]["failover"]["source_transitions"] == []
    assert result["source_details"] == [{"source": "feed_switches.jsonl", "pipeline_id": "pipe-switch-read",
                                         "reason_code": "PROJECTION_SOURCE_ERROR",
                                         "exception_class": "RuntimeError"}]


def test_bad_switch_log_has_local_projection_source_error(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-switch")
    journal.create({"id": "pipe-switch", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)
    (journal.directory / "feed_switches.jsonl").write_text('{bad json}\n')
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})

    result = projection_shadow.shadow(_app(tmp_path, closed=False), now="2026-11-27T00:12:00Z")

    assert len(result["pipelines"]) == 1
    assert result["pipelines"][0]["failover"]["history_error"] == "SHADOW_HISTORY_READ_ERROR"
    assert result["source_errors"] == [{"source": "feed_switches.jsonl", "pipeline_id": "pipe-switch",
                                        "reason_code": "PROJECTION_SOURCE_ERROR"}]


def test_shadow_projection_reports_malformed_switch_history_and_bad_pipeline_separately(tmp_path, monkeypatch):
    root = tmp_path / "shadow"
    journal = Journal(root / "pipe-2")
    journal.create({"id": "pipe-2", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)
    (journal.directory / "feed_switches.jsonl").write_text('{bad json}\n')
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {"XAUUSD": {
        "mode": "failover", "enabled": True, "primary": "fxcm-usdreal03",
        "backup": "fxcm-usddemo02", "grace_seconds": 120}})

    result = projection_shadow.shadow(_app(tmp_path), now="2026-11-27T00:03:00Z")

    assert len(result["pipelines"]) == 1
    assert result["pipelines"][0]["failover"]["history_error"] == "SHADOW_HISTORY_READ_ERROR"
    assert result["pipelines"][0]["failover"]["source_transitions"] == []
    assert result["counts"]["waiting"]["ids"] == ["pipe-2"]


def test_shadow_projection_marks_reconstructed_backfill_quote_as_estimated(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-4")
    journal.create({"id": "pipe-4", "source": "fxcm-usdreal03", "symbol": "XAUUSD",
                    "spec": {"pip_size": 0.0001}, "cost": {"mode": "variable"}}, b"strategy")
    journal.set_status({"state": "waiting", "as_of": "2026-11-27T00:02:00Z",
                        "last_bar_time": "2026-11-27T00:00:00Z",
                        "last_bar_source": "fxcm-usdreal03"})
    db = sqlite3.connect(journal.path)
    db.execute("INSERT INTO bars VALUES (?, ?)", (1795737600000000000,
               json.dumps({"time": "2026-11-27T00:00:00Z", "source": "fxcm-usdreal03",
                           "point": 0.00001, "ask_spread_pts": 14,
                           "ask_provenance": "frozen_gap_profile_estimated_cost",
                           "ask_rule": "frozen_gap_profile", "backfill": True})))
    db.commit()
    db.close()
    _checkpoint(journal)
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})

    result = projection_shadow.shadow(_app(tmp_path), now="2026-11-27T00:03:00Z")

    cost = result["pipelines"][0]["cost"]
    assert cost["measured_quote"] is None
    assert cost["estimated_quote"]["spread_pips"] == pytest.approx(1.4)
    assert cost["estimated_quote"]["ask_rule"] == "frozen_gap_profile"


def test_shadow_projection_fails_closed_on_uncheckpointed_wal_without_side_effects(tmp_path, monkeypatch):
    root = tmp_path / "shadow"
    journal = Journal(root / "pipe-3")
    journal.create({"id": "pipe-3", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    db = sqlite3.connect(journal.path)
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("UPDATE pipeline SET status = ? WHERE id = 1", (json.dumps({
        "state": "running", "as_of": "2026-11-27T00:02:00Z"}),))
    db.commit()
    wal = journal.path.with_name(journal.path.name + "-wal")
    shm = journal.path.with_name(journal.path.name + "-shm")
    assert wal.stat().st_size > 0
    before = [(path.name, path.stat().st_size, path.stat().st_mtime_ns)
              for path in (journal.path, wal, shm)]
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})

    result = projection_shadow.shadow(_app(tmp_path), now="2026-11-27T00:03:00Z")

    assert result["counts"]["unknown"] == {"count": 1, "ids": ["pipe-3"]}
    assert result["errors"][0]["reason_code"] == "SHADOW_LEDGER_BUSY"
    assert [(path.name, path.stat().st_size, path.stat().st_mtime_ns)
            for path in (journal.path, wal, shm)] == before
    db.close()


def test_route_config_error_keeps_pipeline_row_and_marks_route_unknown(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-5")
    journal.create({"id": "pipe-5", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    _checkpoint(journal)

    def fail_routes():
        raise ValueError("private config path should not leak")

    monkeypatch.setattr("fx.shadow.feed.load_routes", fail_routes)
    result = projection_shadow.shadow(_app(tmp_path), now="2026-11-27T00:03:00Z")

    assert result["counts"]["waiting"]["ids"] == ["pipe-5"]
    assert result["pipelines"][0]["failover"]["state"] == "unknown"
    assert result["errors"] == [{"reason_code": "SHADOW_ROUTE_CONFIG_ERROR"}]


def test_stale_pipeline_counts_id_and_keeps_last_source_historical(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-6")
    journal.create({"id": "pipe-6", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    journal.set_status({"state": "current", "as_of": "2026-11-27T00:11:00Z",
                        "last_bar_time": "2026-11-27T00:01:00Z",
                        "last_bar_source": "fxcm-usdreal03"})
    _checkpoint(journal)
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {"XAUUSD": {
        "mode": "failover", "enabled": True, "primary": "fxcm-usdreal03",
        "backup": "fxcm-usddemo02", "grace_seconds": 120}})

    result = projection_shadow.shadow(_app(tmp_path, closed=False), now="2026-11-27T00:12:00Z")

    assert result["counts"] == {"stale": {"count": 1, "ids": ["pipe-6"]}}
    row = result["pipelines"][0]
    assert row["current_source"] is None
    assert row["last_source"] == "fxcm-usdreal03"
    assert row["failover"]["state"] == "waiting"


def test_current_without_cursor_or_qualified_bar_is_unknown(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-7")
    journal.create({"id": "pipe-7", "source": "fxcm-usdreal03", "symbol": "XAUUSD"}, b"strategy")
    journal.set_status({"state": "current", "as_of": "2026-11-27T00:11:00Z"})
    _checkpoint(journal)
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {})

    result = projection_shadow.shadow(_app(tmp_path, closed=False), now="2026-11-27T00:12:00Z")

    assert result["counts"] == {"unknown": {"count": 1, "ids": ["pipe-7"]}}
    assert result["pipelines"][0]["card"]["reason_code"] == "SHADOW_EVIDENCE_MISSING"
    assert result["pipelines"][0]["current_source"] is None


def test_route_config_error_is_visible_without_pipeline_rows(tmp_path, monkeypatch):
    def fail_routes():
        raise ValueError("private config path should not leak")

    monkeypatch.setattr("fx.shadow.feed.load_routes", fail_routes)

    result = projection_shadow.shadow(_app(tmp_path, closed=False), now="2026-11-27T00:12:00Z")

    assert len(result["cards"]) == 2
    assert result["cards"][1]["state"] == "fault"
    assert result["cards"][1]["reason_code"] == "SHADOW_ROUTE_CONFIG_ERROR"


def test_non_primary_configured_source_disables_failover_projection(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow" / "pipe-8")
    journal.create({"id": "pipe-8", "source": "fxcm-usddemo02", "symbol": "XAUUSD"}, b"strategy")
    journal.set_status({"state": "current", "as_of": "2026-11-27T00:11:00Z",
                        "last_bar_time": "2026-11-27T00:10:00Z",
                        "last_bar_source": "fxcm-usddemo02"})
    _checkpoint(journal)
    monkeypatch.setattr("fx.shadow.feed.load_routes", lambda: {"XAUUSD": {
        "mode": "failover", "enabled": True, "primary": "fxcm-usdreal03",
        "backup": "fxcm-usddemo02", "grace_seconds": 120}})

    result = projection_shadow.shadow(_app(tmp_path, closed=False), now="2026-11-27T00:12:00Z")

    assert result["pipelines"][0]["failover"]["enabled"] is False
    assert result["pipelines"][0]["failover"]["state"] == "disabled"
