import hashlib
import json
import os
from pathlib import Path
import signal
import threading
import time

import pandas as pd
import yaml

from fx.bridge import hourly_spread
from fx.shadow import cli
from fx.shadow.feed import GapSpreadReleaseGate
from fx.shadow.journal import Journal


def _policy(path):
    policy = {
        "schema_version": 1,
        "source": "fxcm-usdreal03",
        "symbols": ["XAUUSD", "EURUSD"],
        "gap_start_utc": "2026-11-17T06:00:00Z",
        "gap_end_exclusive_utc": "2026-11-17T07:00:00Z",
        "observations_start_utc": "2026-11-17T07:00:00Z",
        "bucket_timezone": "UTC",
        "bucket": "weekday_hour",
        "minimum_unique_live_minutes": 30,
        "statistic": "median_spread_avg_points",
        "sample_selection": "first_qualifying_minutes_in_time_order",
        "release": "all_required_buckets_for_both_symbols",
    }
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")


class FakeLive:
    def __init__(self):
        t0 = pd.Timestamp("2026-11-24T06:00:00Z")
        times = [t0 + pd.Timedelta(minutes=i) for i in range(30)]
        self.rows = {
            "XAUUSD": pd.DataFrame({"time": times, "backfill": [False] * 30,
                                    "spread_avg": [30.0 + i for i in range(30)], "spread_n": [60] * 30,
                                    "ask_rule": ["live_avg"] * 30, "point": [0.01] * 30, "digits": [2] * 30}),
            "EURUSD": pd.DataFrame({"time": times[:29], "backfill": [False] * 29,
                                    "spread_avg": [12.0 + i for i in range(29)], "spread_n": [60] * 29,
                                    "ask_rule": ["live_avg"] * 29, "point": [0.00001] * 29,
                                    "digits": [5] * 29}),
        }

    def read(self, source, symbol, start=None, end=None):
        rows = self.rows[symbol].copy()
        if start is not None:
            rows = rows.loc[rows.time >= start]
        if end is not None:
            rows = rows.loc[rows.time < end]
        return rows.reset_index(drop=True)


SYMBOL_SPECS = {
    symbol: {"session": {"week_open": "Sun 00:00", "week_close": "Sat 00:00"}}
    for symbol in ("XAUUSD", "EURUSD")
}


def test_release_gate_requires_all_buckets_for_both_symbols(tmp_path, monkeypatch):
    path = tmp_path / "real03_gap_spread.yaml"
    _policy(path)
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "profile-cache")
    live = FakeLive()
    gate = GapSpreadReleaseGate(live, SYMBOL_SPECS, path)

    report = gate.evaluate(now="2026-11-24T06:30:00Z")
    assert report["ready"] is False
    assert report["symbols"]["XAUUSD"]["ready"] is True
    assert report["symbols"]["EURUSD"]["missing_buckets"] == ["Tue/06"]
    assert not list((tmp_path / "profile-cache").glob("*.json"))

    live.rows["EURUSD"] = pd.concat([live.rows["EURUSD"], pd.DataFrame({
        "time": [pd.Timestamp("2026-11-24T06:29:00Z")], "backfill": [False], "spread_avg": [42.0],
        "spread_n": [60], "ask_rule": ["live_avg"], "point": [0.00001], "digits": [5]})],
        ignore_index=True)
    ready = gate.evaluate(now="2026-11-24T06:30:00Z")
    assert ready["ready"] is True and ready["frozen"] is True
    assert len(list((tmp_path / "profile-cache").glob("*.json"))) == 1


def test_runner_pauses_both_symbols_without_modifying_ledger_status(tmp_path, monkeypatch):
    ledger_root = tmp_path / "shadow"
    ledger_root.mkdir()
    dbs = []
    for name, symbol in (("gold", "XAUUSD"), ("eur", "EURUSD")):
        journal = Journal(ledger_root / name)
        journal.create({"id": name, "symbol": symbol, "source": "fxcm-usddemo02"}, b"{}")
        dbs.append(journal.path)
    hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in dbs}

    class ClosedGate:
        protected_symbols = ("XAUUSD", "EURUSD")

        @staticmethod
        def evaluate():
            return {"ready": False, "symbols": {symbol: {"ready": False} for symbol in ClosedGate.protected_symbols}}

    def should_not_start(*args, **kwargs):
        raise AssertionError("Pipeline was instantiated while the shared gate was closed")

    monkeypatch.setattr(cli, "Pipeline", should_not_start)
    routes = {symbol: {"mode": "merged", "enabled": True, "only_local": True}
              for symbol in ClosedGate.protected_symbols}
    result = cli._run(ledger_root, object(), once=True, poll_seconds=1, closures={}, delay_s=0,
                      routes=routes, gap_release_gate=ClosedGate())

    assert result == 0
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in dbs} == hashes


def test_closed_sample_gate_records_safe_inspection_without_claiming_full_pass(tmp_path, monkeypatch):
    ledger_root = tmp_path / "shadow"
    ledger_root.mkdir()
    journal = Journal(ledger_root / "gold")
    journal.create({"id": "gold", "symbol": "XAUUSD", "source": "fxcm-usddemo02"}, b"{}")
    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "path", lambda _key: tmp_path / "runs")
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "shadow"}})

    class ClosedGate:
        protected_symbols = ("XAUUSD", "EURUSD")

        @staticmethod
        def evaluate():
            return {"ready": False, "symbols": {
                "XAUUSD": {"ready": False, "missing_buckets": ["Tue/06"]},
                "EURUSD": {"ready": True, "missing_buckets": []}}}

    monkeypatch.setattr(cli, "Pipeline", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("closed gate must not tick the protected journal")))
    result = cli._run(ledger_root, object(), once=True, poll_seconds=1, closures={}, delay_s=0,
                      routes={"XAUUSD": {"mode": "merged", "enabled": True, "only_local": True}},
                      gap_release_gate=ClosedGate())

    receipt = json.loads((tmp_path / ".cache/service-manager/services/shadow-work.json").read_text())
    assert result == 0
    assert receipt["inspection_state"] == "waiting"
    assert receipt["last_inspection_utc"]
    assert receipt.get("last_complete_pass_utc") is None
    assert any("XAUUSD 缺 Tue/06" in reason for reason in receipt["pending_reasons"])


def test_incomplete_inspection_preserves_last_full_pass_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "shadow"}})
    cli._record_shadow_pass(tmp_path / "shadow", complete=True, pending_reasons=[])
    path = tmp_path / ".cache/service-manager/services/shadow-work.json"
    complete = json.loads(path.read_text())

    cli._record_shadow_pass(tmp_path / "shadow", complete=False,
                            pending_reasons=["等待 Real03 點差樣本：XAUUSD 缺 Tue/06"])
    waiting = json.loads(path.read_text())
    assert waiting["last_inspection_utc"] >= complete["last_inspection_utc"]
    assert waiting["last_complete_pass_utc"] == complete["last_complete_pass_utc"]


def test_shadow_pass_from_nonconfigured_ledger_never_writes_manager_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "official-shadow"}})
    official_receipt = tmp_path / ".cache/service-manager/services/shadow-work.json"

    assert cli._record_shadow_pass(tmp_path / "isolated-shadow", complete=True, pending_reasons=[]) is None
    assert not official_receipt.exists()


def test_shadow_receipt_rejects_unbound_legacy_timestamp(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot

    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "official-shadow"}})
    receipt_path = tmp_path / ".cache/service-manager/services/shadow-work.json"
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text(json.dumps({
        "last_complete_pass_utc": "2026-11-20T10:56:15Z",
    }), encoding="utf-8")
    monkeypatch.setattr(manager_snapshot, "system_settings",
                        lambda: {"shadow": {"directory": "official-shadow"}})
    rows = [{"id": "shadow", "state": "running"}]

    manager_snapshot._attach_success_receipts(tmp_path, rows, {})

    assert rows[0]["last_complete_pass_utc"] is None
    assert rows[0]["last_success_utc"] is None
    assert rows[0]["success_meaning"] == "尚無可確認的影子巡檢紀錄"


def test_manager_accepts_current_receipt_for_configured_ledger_only(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot

    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "official-shadow"}})
    monkeypatch.setattr(manager_snapshot, "system_settings",
                        lambda: {"shadow": {"directory": "official-shadow"}})
    assert cli._record_shadow_pass(tmp_path / "official-shadow", complete=True,
                                   pending_reasons=[]) is None
    rows = [{"id": "shadow", "state": "running"}]

    manager_snapshot._attach_success_receipts(tmp_path, rows, {})

    assert rows[0]["last_complete_pass_utc"]
    assert rows[0]["last_success_utc"] == rows[0]["last_complete_pass_utc"]


def test_tick_error_journal_update_reacquires_write_lease_and_skips_success_receipt(tmp_path, monkeypatch):
    from contextlib import contextmanager

    ledger_root = tmp_path / "shadow"
    ledger_root.mkdir()
    active = {"value": False}

    class FakeJournal:
        directory = ledger_root / "one"
        def info(self): return ({"symbol": "EURUSD", "start": "2020-01-01T00:00:00Z", "warmup_days": 0},
                                {"state": "ready"})
        def set_status(self, _status):
            assert active["value"] is True

    class BrokenWorker:
        host = None
        def __init__(self, *_a, **_kw): pass
        def tick(self): raise RuntimeError("fixture tick failure")
        def close(self): pass

    @contextmanager
    def lease(_owner, _ledger_root=None):
        assert not active["value"]
        active["value"] = True
        try: yield
        finally: active["value"] = False

    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "path", lambda _key: tmp_path / "runs")
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "shadow"}})
    monkeypatch.setattr(cli, "journals", lambda _root: [FakeJournal()])
    monkeypatch.setattr(cli, "Pipeline", BrokenWorker)
    monkeypatch.setattr(cli, "_shadow_write_lease", lease)

    result = cli._run(ledger_root, object(), once=True, poll_seconds=1, closures={}, delay_s=0,
                      routes={}, gap_release_gate=None)

    assert result == 1
    receipt = tmp_path / ".cache/service-manager/services/shadow-work.json"
    assert not receipt.exists()


def test_quiesce_between_tick_failure_and_error_write_does_not_mutate_journal(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from fx.operations.admission import AdmissionClosed

    ledger_root = tmp_path / "shadow"
    ledger_root.mkdir()
    owners = []

    class FakeJournal:
        directory = ledger_root / "one"
        def info(self): return ({"symbol": "EURUSD", "start": "2020-01-01T00:00:00Z", "warmup_days": 0},
                                {"state": "ready"})
        def set_status(self, _status): raise AssertionError("quiesced error path must not mutate journal")

    class BrokenWorker:
        host = None
        def __init__(self, *_a, **_kw): pass
        def tick(self): raise RuntimeError("tick failed before quiesce")
        def close(self): pass

    @contextmanager
    def lease(owner, _ledger_root=None):
        owners.append(owner)
        if owner.startswith("shadow-error:"):
            raise AdmissionClosed("fixture quiesce")
        yield

    monkeypatch.setattr(cli.config, "ROOT", tmp_path)
    monkeypatch.setattr(cli.config, "path", lambda _key: tmp_path / "runs")
    monkeypatch.setattr(cli.config, "settings", lambda: {"shadow": {"directory": "shadow"}})
    monkeypatch.setattr(cli, "journals", lambda _root: [FakeJournal()])
    monkeypatch.setattr(cli, "Pipeline", BrokenWorker)
    monkeypatch.setattr(cli, "_shadow_write_lease", lease)

    result = cli._run(ledger_root, object(), once=True, poll_seconds=1, closures={}, delay_s=0,
                      routes={}, gap_release_gate=None)

    assert result == 1
    assert owners == ["shadow-tick:one", "shadow-error:one"]
    assert not (tmp_path / ".cache/service-manager/services/shadow-work.json").exists()


def test_sigterm_waits_for_complete_shadow_tick_before_exit(tmp_path, monkeypatch):
    ledger_root = tmp_path / "shadow"
    ledger_root.mkdir()
    marker = tmp_path / "tick-finished"
    started = threading.Event()

    class Journal:
        directory = ledger_root / "one"
        def info(self): return ({"symbol": "EURUSD", "start": "2020-01-01T00:00:00Z", "warmup_days": 0}, {"state": "ready"})
        def set_status(self, _): raise AssertionError("stop path must not publish an interrupted error")

    class Worker:
        host = None
        def __init__(self, *_a, **_kw): pass
        def tick(self):
            started.set()
            time.sleep(.25)
            marker.write_text("complete", encoding="utf-8")
        def close(self): pass

    monkeypatch.setattr(cli, "journals", lambda _root: [Journal()])
    monkeypatch.setattr(cli, "Pipeline", Worker)
    monkeypatch.setattr(cli.config, "path", lambda _key: tmp_path / "runs")
    timer = threading.Thread(target=lambda: (started.wait(3), os.kill(os.getpid(), signal.SIGTERM)), daemon=True)
    timer.start()
    result = cli._run(ledger_root, object(), once=False, poll_seconds=5, closures={}, delay_s=0,
                      routes={}, gap_release_gate=None)
    timer.join(timeout=2)
    assert result is None
    assert marker.read_text(encoding="utf-8") == "complete"
    from fx.operations.admission import AdmissionGate
    assert AdmissionGate(tmp_path / "runs" / "_operations").status()["active_count"] == 0


def test_gap_gate_uses_startup_and_warmup_interval(tmp_path):
    from types import SimpleNamespace
    from fx.shadow.cli import _journal_intersects_gap

    gate = SimpleNamespace(config_path=None)
    after_gap = {"symbol": "XAUUSD", "start": "2026-11-19T00:00:00Z", "warmup_days": 0}
    overlapping_warmup = {**after_gap, "warmup_days": 2}
    before_gap = {"symbol": "EURUSD", "start": "2026-11-16T00:00:00Z", "warmup_days": 0}
    now = pd.Timestamp("2026-11-20T00:00:00Z")

    assert not _journal_intersects_gap(after_gap, gate, now)
    assert _journal_intersects_gap(overlapping_warmup, gate, now)
    assert _journal_intersects_gap(before_gap, gate, now)


def test_closed_gap_gate_allows_new_post_gap_pipeline_without_gap_warmup(tmp_path, monkeypatch):
    from types import SimpleNamespace

    ledger_root = tmp_path / "shadow"
    ledger_root.mkdir()
    journal = Journal(ledger_root / "new-post-gap")
    journal.create({"id": "new-post-gap", "symbol": "XAUUSD", "source": "fxcm-usddemo02",
                    "start": "2026-11-19T00:00:00Z", "warmup_days": 0}, b"{}")
    target = Journal(ledger_root / "fxcm-xau-ma")
    target.create({"id": "fxcm-xau-ma", "symbol": "XAUUSD", "source": "fxcm-usddemo02",
                   "start": "2026-11-19T00:00:00Z", "warmup_days": 0}, b"{}")

    class ClosedGate:
        protected_symbols = ("XAUUSD", "EURUSD")
        config_path = None

        @staticmethod
        def evaluate():
            return {"ready": False, "symbols": {symbol: {"ready": False}
                                                 for symbol in ClosedGate.protected_symbols}}

    calls = []

    class Worker:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self):
            calls.append("tick")

        def close(self):
            pass

    monkeypatch.setattr(cli, "Pipeline", Worker)
    result = cli._run(ledger_root, object(), once=True, poll_seconds=1, closures={}, delay_s=0,
                      routes={"XAUUSD": {"mode": "merged", "enabled": True, "only_local": True}},
                      gap_release_gate=ClosedGate())

    assert result == 0
    assert calls == ["tick"]
