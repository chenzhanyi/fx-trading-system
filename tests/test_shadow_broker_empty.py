"""Missing minutes the receiver confirmed as broker-empty are passed over, recorded and replayed."""
import json
import sqlite3
import sys
import threading
from argparse import Namespace

import pandas as pd
import pytest

from fx.backtest import CostModel, Sizing, run_backtest
from fx.bridge.livestore import LiveStore
from fx.bridge.receiver import STATE_VERSION, atomic_write_text
from fx.data import config
from fx.shadow import cli
from fx.shadow.journal import encode
from fx.shadow.runner import BrokerEmpty, Pipeline, load_closures, reconcile, register

from conftest import SYNTH_SEGMENTS
from test_bt_fills import m1
from test_shadow import frozen_strategy

SOURCE = "fxcm-usddemo02"
START = pd.Timestamp("2026-11-13T21:50:00Z")          # Friday; EST, so week close 17:00 NY = 22:00 UTC
NOW = pd.Timestamp("2026-11-15T22:11:00Z")            # Sunday, after the 22:00 UTC open
# The real case: Friday bars stop at 21:54; Sunday bars from 22:02 with 22:03–22:05 missing.
PRESENT = ([START + pd.Timedelta(minutes=k) for k in range(5)]
           + [pd.Timestamp("2026-11-15T22:02:00Z")]
           + [pd.Timestamp("2026-11-15T22:06:00Z") + pd.Timedelta(minutes=k) for k in range(5)])
REAL_RANGE = [int(pd.Timestamp("2026-11-11T06:03:00Z").timestamp()), int(pd.Timestamp("2026-11-15T22:28:00Z").timestamp())]
EXPECTED_SKIPS = [("2026-11-13T21:55:00+00:00", "2026-11-13T22:00:00+00:00", 5),
                  ("2026-11-15T22:00:00+00:00", "2026-11-15T22:02:00+00:00", 2),
                  ("2026-11-15T22:03:00+00:00", "2026-11-15T22:06:00+00:00", 3)]


def bars(times, backfill=False):
    rows = []
    for t in times:
        frame = m1(n=1, start=t.isoformat())
        rows.append(frame)
    data = pd.concat(rows, ignore_index=True)
    return data.rename(columns={"volume": "ticks"}).assign(backfill=backfill, recv_time=data["time"] + pd.Timedelta(minutes=1))


def write_state(path, ranges, *, source=SOURCE, symbol="EURUSD", version=STATE_VERSION):
    state = {"version": version, "sources": {source: {"symbols": {symbol: {"source_empty": ranges}}}}}
    atomic_write_text(path, json.dumps(state))


def setup(tmp_path, name="eur", host=None, ranges=(REAL_RANGE,), closures=None):
    strategy = tmp_path / "shadow_fixture"
    if not strategy.exists():
        frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", name, strategy, SOURCE, symbols={"EURUSD": config.symbol("EURUSD")},
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000, warmup_days=0,
                       now=START, simulated=True)
    live = LiveStore(tmp_path / "live")
    live.write(SOURCE, "EURUSD", bars(PRESENT))
    state = tmp_path / "bridge" / "status.json"
    if ranges is not None:
        write_state(state, [list(r) for r in ranges])
    pipeline = Pipeline(journal, live, host=host, broker_empty=BrokerEmpty(state), closures=closures)
    return journal, live, state, pipeline


def skips_of(journal):
    return [(row["start"], row["end"], row["minutes"]) for row in journal.read_snapshot(limit=-1)["skips"]]


def test_real_case_confirmed_gaps_are_skipped_recorded_and_replay_without_receiver(tmp_path):
    journal, live, state, pipeline = setup(tmp_path)
    pipeline.tick(now=NOW)
    snap = journal.read_snapshot(limit=-1, replay=True)
    status = snap["status"]
    assert status["state"] == "current" and status["gap"] is None
    assert status["as_of"] == "2026-11-15T22:11:00+00:00" and status["m1_bars"] == len(PRESENT)
    assert status["broker_empty"]["ranges"] == 3 and status["broker_empty"]["minutes"] == 10
    assert skips_of(journal) == EXPECTED_SKIPS  # weekend minutes are not "skipped": they were never expected
    assert all(row["basis"] == "source_empty" and row["confirmed"] == ["2026-11-11T06:03:00+00:00",
                                                                      "2026-11-15T22:28:00+00:00"]
               for row in snap["skips"])
    assert list(snap["market"]["time"]) == PRESENT

    # Replay, reopen and compare consult only the ledger.
    state.unlink()
    result = reconcile(journal)
    assert result["passed"] is True and result["checks"]["skips"] is True
    assert result["broker_empty"] == {"ranges": 3, "minutes": 10} and result["unrecorded_holes"] == 0
    reopened = Pipeline(journal, live, broker_empty=BrokerEmpty(state))
    reopened.tick(now=NOW)
    assert journal.read_snapshot(limit=-1)["skips"] == snap["skips"]

    # Same trades as a backtest over the same bars with the same holes.
    from fx.strategies.loader import load_class
    backtest = run_backtest(snap["market"], load_class(tmp_path / "shadow_fixture")(), symbol="EURUSD",
                            spec=journal.info()[0]["spec"], timeframe="M1", start=START, segments=SYNTH_SEGMENTS)
    assert snap["trades"] and encode(backtest.trades[:len(snap["trades"])]) == encode(snap["trades"])
    assert encode(backtest.final_state["position"]) == encode(status["execution"]["position"])


@pytest.mark.parametrize("variant", ["missing", "corrupt", "half", "version", "other_source", "not_covering",
                                     "malformed", "empty", "no_reader"])
def test_unconfirmed_gap_still_blocks(tmp_path, variant):
    journal, live, state, pipeline = setup(tmp_path, ranges=None)
    state.parent.mkdir(parents=True, exist_ok=True)
    if variant == "corrupt":
        state.write_text("{not json")
    elif variant == "half":
        state.write_text(json.dumps({"version": STATE_VERSION, "sources": {}})[:-3])
    elif variant == "version":
        write_state(state, [REAL_RANGE], version=STATE_VERSION + 1)
    elif variant == "other_source":
        write_state(state, [REAL_RANGE], source="other-source")
    elif variant == "not_covering":
        write_state(state, [[REAL_RANGE[0], int(pd.Timestamp("2026-11-13T21:55:00Z").timestamp())]])  # ends right before the hole
    elif variant == "malformed":
        write_state(state, [REAL_RANGE, ["x", 3]])
    elif variant == "empty":
        write_state(state, [])
    elif variant == "no_reader":
        write_state(state, [REAL_RANGE])
        pipeline = Pipeline(journal, live)
    pipeline.tick(now=NOW)
    status = journal.info()[1]
    assert status["state"] == "gap" and status["gap"] == "2026-11-13T21:55:00+00:00"
    assert status["as_of"] == "2026-11-13T21:55:00+00:00" and "broker_empty" not in status
    assert skips_of(journal) == []


def test_cutover_route_uses_only_the_selected_source_proof_on_each_side(tmp_path):
    broker = BrokerEmpty(tmp_path / "unused.json")
    cutover = pd.Timestamp("2026-11-17T06:45:00Z")
    c = int(cutover.timestamp())
    p0, p1, p2 = c - 120, c, c + 120
    broker.ranges = lambda source, symbol: {
        SOURCE: [(p0, p2)],
        "fxcm-usdreal03": [(p0 + 30, p2)],
    }[source]

    assert broker.ranges_for_route(SOURCE, "fxcm-usdreal03", "EURUSD", cutover) == [
        (p0, c), (c, p2)]


def test_partially_confirmed_run_advances_only_through_confirmed_part(tmp_path):
    # Confirmed through Sunday 22:03 (exclusive): 21:55–21:59 and 22:00–22:01 pass, 22:03 blocks.
    partial = [REAL_RANGE[0], int(pd.Timestamp("2026-11-15T22:03:00Z").timestamp())]
    journal, live, state, pipeline = setup(tmp_path, ranges=[partial])
    pipeline.tick(now=NOW)
    status = journal.info()[1]
    assert status["state"] == "gap" and status["gap"] == "2026-11-15T22:03:00+00:00"
    assert status["as_of"] == "2026-11-15T22:03:00+00:00"
    assert skips_of(journal) == EXPECTED_SKIPS[:2]
    pipeline.tick(now=NOW)
    assert skips_of(journal) == EXPECTED_SKIPS[:2]  # no duplicate records while blocked

    # Only one minute of the next run confirmed: still blocks at 22:04, nothing recorded for 22:03.
    write_state(state, [[REAL_RANGE[0], int(pd.Timestamp("2026-11-15T22:04:00Z").timestamp())]])
    pipeline.tick(now=NOW)
    assert journal.info()[1]["gap"] == "2026-11-15T22:04:00+00:00" and skips_of(journal) == EXPECTED_SKIPS[:2]

    write_state(state, [REAL_RANGE])
    pipeline.tick(now=NOW)
    assert journal.info()[1]["state"] == "current" and skips_of(journal) == EXPECTED_SKIPS
    state.unlink()
    assert reconcile(journal)["passed"] is True


def test_trailing_confirmed_minutes_wait_for_a_later_bar(tmp_path):
    # Only Friday bars so far: the confirmed 21:55–21:59 is not recorded until a later bar is adopted.
    journal, live, state, pipeline = setup(tmp_path)
    friday_only = Pipeline(journal, LiveStore(tmp_path / "friday"), broker_empty=BrokerEmpty(state))
    LiveStore(tmp_path / "friday").write(SOURCE, "EURUSD", bars(PRESENT[:5]))
    friday_only.tick(now="2026-11-13T22:30:00Z")
    status = journal.info()[1]
    assert status["state"] == "stale" and status["stale_since"] == "2026-11-13T21:55:00+00:00"
    assert skips_of(journal) == []


def test_old_format_ledger_opens_runs_and_migrates_on_first_skip(tmp_path):
    journal, live, state, _ = setup(tmp_path)
    with sqlite3.connect(journal.path) as db:  # the pre-change schema had no skips table
        db.execute("DROP TABLE skips")
    def tables():
        with sqlite3.connect(journal.path) as db:
            return {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables() == {"pipeline", "bars", "ledger"}
    assert journal.read_snapshot()["skips"] == []

    blocked = Pipeline(journal, live)  # receiver state not wired: old behaviour, no migration
    blocked.tick(now=NOW)
    assert journal.info()[1]["gap"] == "2026-11-13T21:55:00+00:00" and tables() == {"pipeline", "bars", "ledger"}
    assert reconcile(journal)["passed"] is True

    Pipeline(journal, live, broker_empty=BrokerEmpty(state)).tick(now=NOW)
    assert "skips" in tables() and skips_of(journal) == EXPECTED_SKIPS
    assert reconcile(journal)["passed"] is True


def test_late_bar_for_skipped_minute_is_flagged_not_adopted(tmp_path, capsys):
    journal, live, state, pipeline = setup(tmp_path)
    pipeline.tick(now=NOW)
    before = journal.read_snapshot(limit=-1, replay=True)
    live.write(SOURCE, "EURUSD", bars([pd.Timestamp("2026-11-15T22:00:00Z")], backfill=True))
    later = NOW + pd.Timedelta(minutes=1)
    live.write(SOURCE, "EURUSD", bars([NOW]))
    pipeline.tick(now=later + pd.Timedelta(seconds=1))
    after = journal.read_snapshot(limit=-1, replay=True)
    assert after["status"]["broker_empty"]["late_count"] == 1
    assert after["status"]["broker_empty"]["late"] == ["2026-11-15T22:00:00+00:00"]
    assert "2026-11-15T22:00:00+00:00" in capsys.readouterr().err
    # The adopted sequence is not rewritten: 22:00 stays absent, the skip record stays, the new bar is appended.
    assert pd.Timestamp("2026-11-15T22:00:00Z") not in set(after["market"]["time"])
    assert after["skips"] == before["skips"] and len(after["market"]) == len(before["market"]) + 1
    pipeline.tick(now=later + pd.Timedelta(minutes=1))
    assert journal.info()[1]["broker_empty"]["late_count"] == 1  # flagged once
    reopened = Pipeline(journal, live, broker_empty=BrokerEmpty(state))
    reopened.tick(now=later + pd.Timedelta(minutes=2))
    assert journal.info()[1]["broker_empty"]["late_count"] == 1
    assert reconcile(journal)["passed"] is True


def test_closure_minutes_are_not_recorded_as_broker_empty(tmp_path):
    closures = load_closures([{"source": SOURCE, "symbol": "EURUSD", "start": "2026-11-15T22:00:00Z",
                               "end": "2026-11-15T22:06:00Z"}])
    journal, live, state, pipeline = setup(tmp_path, closures=closures)
    pipeline.tick(now=NOW)
    assert journal.info()[1]["state"] == "current"
    assert skips_of(journal) == EXPECTED_SKIPS[:1]  # Friday tail only; Sunday holes are a configured closure


def test_delegated_pipeline_skips_on_the_mac_and_worker_replays(tmp_path, monkeypatch):
    from fx.shadow import runner

    class LocalWorker:
        id = "test-worker"

        def worker_command(self):
            return [sys.executable, "-u", "-m", "fx.shadow.worker"]

    journal, live, state, pipeline = setup(tmp_path, host=LocalWorker())
    local = runner._new_execution
    monkeypatch.setattr(runner, "_new_execution", lambda *a: pytest.fail("Remote execution also ran on the Mac"))
    try:
        pipeline.tick(now=NOW)
        status = journal.info()[1]
        assert status["executor"] == "test-worker" and status["state"] == "current"
        assert skips_of(journal) == EXPECTED_SKIPS
        # A fresh worker session is initialised from the holey ledger and must agree with it.
        pipeline.close()
        pipeline = Pipeline(journal, live, host=LocalWorker(), broker_empty=BrokerEmpty(state))
        live.write(SOURCE, "EURUSD", bars([NOW]))
        pipeline.tick(now=NOW + pd.Timedelta(minutes=1, seconds=1))
        assert journal.info()[1]["executor"] == "test-worker"
    finally:
        pipeline.close()
    monkeypatch.setattr(runner, "_new_execution", local)
    state.unlink()
    assert reconcile(journal)["passed"] is True


def test_reader_tolerates_concurrent_atomic_rewrites(tmp_path):
    path = tmp_path / "status.json"
    write_state(path, [REAL_RANGE])
    reader, stop, seen = BrokerEmpty(path), threading.Event(), []

    def rewrite():
        k = 0
        while not stop.is_set():
            k += 1
            write_state(path, [REAL_RANGE, [REAL_RANGE[1] + 60 * k, REAL_RANGE[1] + 60 * k + 60]])

    thread = threading.Thread(target=rewrite)
    thread.start()
    try:
        for _ in range(300):
            seen.append(reader.ranges(SOURCE, "EURUSD"))
    finally:
        stop.set()
        thread.join()
    assert all(r is not None and r[0] == tuple(REAL_RANGE) for r in seen)


def test_run_command_reads_bridge_state_path_from_settings(tmp_path, monkeypatch):
    seen = {}
    settings = {"bridge": {"state_file": str(tmp_path / "elsewhere" / "state.json"), "live_dir": str(tmp_path / "live")},
                "shadow": {"directory": str(tmp_path / "shadow")}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(cli, "journal_root", lambda _settings: tmp_path / "shadow")
    monkeypatch.setattr(cli, "load_hosts", lambda _settings: {})
    monkeypatch.delenv("FX_BRIDGE_STATE", raising=False)
    monkeypatch.setattr(cli, "_run", lambda *a, **kw: seen.update(kw) or 0)
    cli.command(Namespace(shadow_action="run", once=True, poll_seconds=5))
    assert seen["broker_empty"].path == tmp_path / "elsewhere" / "state.json"
    monkeypatch.setenv("FX_BRIDGE_STATE", str(tmp_path / "env.json"))
    cli.command(Namespace(shadow_action="run", once=True, poll_seconds=5))
    assert seen["broker_empty"].path == tmp_path / "env.json"


@pytest.mark.parametrize("tamper", ["covers_adopted_bar", "outside_confirmed"])
def test_compare_rejects_inconsistent_skip_records(tmp_path, tamper):
    journal, live, state, pipeline = setup(tmp_path)
    pipeline.tick(now=NOW)
    row = {"start": "2026-11-15T22:02:00+00:00", "end": "2026-11-15T22:03:00+00:00", "minutes": 1,
           "confirmed": ["2026-11-11T06:03:00+00:00", "2026-11-15T22:28:00+00:00"], "basis": "source_empty",
           "recorded_at": NOW.isoformat()}
    if tamper == "outside_confirmed":
        row = {**row, "start": "2026-11-15T22:30:00+00:00", "end": "2026-11-15T22:31:00+00:00"}
    with sqlite3.connect(journal.path) as db:
        db.execute("INSERT INTO skips VALUES (?, ?, ?)",
                   (pd.Timestamp(row["start"]).value, pd.Timestamp(row["end"]).value, json.dumps(row)))
    result = reconcile(journal)
    assert result["passed"] is False and result["checks"]["skips"] is False
