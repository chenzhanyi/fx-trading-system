import json
import sqlite3

import pandas as pd

from fx.bridge import hourly_spread
from fx.shadow import continuation
from fx.shadow.journal import Journal
from fx.shadow.execution import BAR_COLUMNS
from fx.shadow.runner import Pipeline, register
from fx.bridge.livestore import LiveStore
from fx.backtest import CostModel, Sizing
from fx.data import config as data_config
from test_shadow import frozen_strategy
from test_bt_fills import m1


TARGETS = continuation.GapReplayRelease.target_pipeline_ids


def make_ledgers(root, names=TARGETS):
    for index, name in enumerate(names):
        symbol = "EURUSD" if "eur" in name else "XAUUSD"
        journal = Journal(root / name)
        journal.create({"id": name, "symbol": symbol, "source": "fxcm-usddemo02"}, b"fixture strategy")


class FakePipeline:
    calls = []

    def __init__(self, journal, live, **kwargs):
        self.journal = journal
        self.status = journal.info()[1]

    def tick(self, now=None, *, market_end=None):
        self.calls.append((self.journal.directory.name, pd.Timestamp(now), pd.Timestamp(market_end)))
        self.status = {**self.status, "state": "current", "as_of": pd.Timestamp(market_end).isoformat(),
                       "gap": None, "last_attempt_at": pd.Timestamp(now).isoformat()}
        self.journal.set_status(self.status)


def setup_release(tmp_path, monkeypatch, *, compare_pass=True):
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "persistent-state")
    monkeypatch.setattr(continuation, "Pipeline", FakePipeline)
    monkeypatch.setattr(continuation.GapReplayRelease, "_compare_all",
                        staticmethod(lambda current, closures: (
                            compare_pass,
                            {journal.directory.name: {"passed": compare_pass} for journal in current})))
    root = tmp_path / "shadow"
    root.mkdir()
    make_ledgers(root)
    release = continuation.GapReplayRelease("a" * 64)
    return root, release


def test_release_compares_backs_up_replays_once_to_fixed_cutoff_and_records_manifest(tmp_path, monkeypatch):
    FakePipeline.calls = []
    root, release = setup_release(tmp_path, monkeypatch)
    workers = {}
    cutoff = pd.Timestamp("2026-11-18T08:29:00Z")

    state = release.advance(root, object(), workers, closures={}, delay_s=180,
                            broker_empty=None, attempt_at=cutoff)

    assert state["state"] == "complete", state
    assert state["cutoff_utc"] == "2026-11-18T05:14:00+00:00"
    assert set(state["before_compare"]) == set(TARGETS)
    assert set(state["after_compare"]) == set(TARGETS)
    assert {item[0] for item in FakePipeline.calls} == set(TARGETS)
    assert all(item[1] == cutoff and item[2] == pd.Timestamp("2026-11-18T05:14:00Z")
               for item in FakePipeline.calls)
    assert all(item["state"] == "caught_up" for item in state["pipelines"].values())
    backup = state["backup"]
    assert (tmp_path / "persistent-state" / "backups" / ("a" * 64) / "manifest.json").is_file()
    manifest = json.loads((tmp_path / "persistent-state" / "backups" / ("a" * 64) / "manifest.json").read_text())
    assert set(manifest["files"]) >= {f"{name}/ledger.sqlite3" for name in TARGETS}
    assert backup["manifest_sha256"]

    # Repeated runner polls and a restart after completion never replay or back up again.
    restarted = continuation.GapReplayRelease("a" * 64)
    state_again = restarted.advance(root, object(), workers, closures={}, delay_s=180,
                                    broker_empty=None, attempt_at=cutoff + pd.Timedelta(minutes=1))
    assert state_again["state"] == "complete"
    assert len(FakePipeline.calls) == 4


def test_release_stops_with_missing_target_name_without_backup_or_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "persistent-state")
    root = tmp_path / "shadow"
    root.mkdir()
    make_ledgers(root, TARGETS[:-1])
    release = continuation.GapReplayRelease("b" * 64)

    state = release.advance(root, object(), {}, closures={}, delay_s=180,
                            broker_empty=None, attempt_at=pd.Timestamp("2026-11-18T08:29Z"))

    assert state["state"] == "missing_ledgers"
    assert state["missing_pipeline_ids"] == [TARGETS[-1]]
    assert not (tmp_path / "persistent-state" / "backups").exists()
    assert state.get("pipelines", {}) == {}


def test_postcompare_failure_halts_and_never_replays_again(tmp_path, monkeypatch):
    FakePipeline.calls = []
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "persistent-state")
    monkeypatch.setattr(continuation, "Pipeline", FakePipeline)
    compare_calls = []

    def compare(current, closures):
        compare_calls.append(1)
        passed = len(compare_calls) == 1
        return passed, {journal.directory.name: {"passed": passed} for journal in current}

    monkeypatch.setattr(continuation.GapReplayRelease, "_compare_all", staticmethod(compare))
    root = tmp_path / "shadow"
    root.mkdir()
    make_ledgers(root)
    release = continuation.GapReplayRelease("c" * 64)
    args = dict(root=root, live=object(), workers={}, closures={}, delay_s=180,
                broker_empty=None, attempt_at=pd.Timestamp("2026-11-18T08:29Z"))

    state = release.advance(**args)
    assert state["state"] == "postcompare_failed", state
    first_calls = len(FakePipeline.calls)
    stopped = release.advance(**args)
    assert stopped["state"] == "postcompare_failed"
    assert len(FakePipeline.calls) == first_calls == 4


def test_pipeline_replay_uses_fixed_market_end_and_real_attempt_clock(tmp_path):
    strategy = frozen_strategy(tmp_path)
    start = pd.Timestamp("2026-11-18T05:12:00Z")
    spec = data_config.symbol("EURUSD")
    journal = register(tmp_path / "shadow", "fxcm-eur-cz1", strategy, "sim",
                       symbols={"EURUSD": spec}, cost=CostModel(),
                       sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=1, now=start, simulated=True)
    live = LiveStore(tmp_path / "live")
    bars = m1(n=5, start="2026-11-18T05:12:00")
    stream = bars.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=bars["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream)

    attempt = pd.Timestamp("2026-11-18T08:29:43Z")
    cutoff = pd.Timestamp("2026-11-18T05:14:00Z")
    Pipeline(journal, live).tick(now=attempt, market_end=cutoff)

    saved = journal.read_snapshot(limit=-1, replay=True)
    assert list(saved["market"]["time"]) == list(pd.date_range(start, periods=2, freq="min"))
    assert saved["status"]["as_of"] == cutoff.isoformat()
    # The market is frozen at cutoff even though the processing attempt is later.
    assert saved["status"]["stale_since"] == "2026-11-18T05:14:00+00:00"


def test_journal_market_reads_mixed_iso_precision_and_offsets(tmp_path):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE bars (time INTEGER PRIMARY KEY, row TEXT NOT NULL)")
    rows = []
    for seq, time_s, recv_s in (
        (1, "2026-11-18T05:00:00.123456+00:00", "2026-11-18T13:00:58.654321+08:00"),
        (2, "2026-11-18T05:01:00+00:00", "2026-11-18T05:01:58+00:00"),
    ):
        row = {name: None for name in BAR_COLUMNS}
        row.update(time=time_s, recv_time=recv_s)
        rows.append((seq, json.dumps(row)))
    db.executemany("INSERT INTO bars VALUES (?, ?)", rows)

    market = Journal._market(db)
    assert market["time"].iloc[0] == pd.Timestamp("2026-11-18T05:00:00.123456Z")
    assert market["recv_time"].iloc[0] == pd.Timestamp("2026-11-18T05:00:58.654321Z")
    assert market["time"].iloc[1] == pd.Timestamp("2026-11-18T05:01:00Z")
    assert market["recv_time"].iloc[1] == pd.Timestamp("2026-11-18T05:01:58Z")
