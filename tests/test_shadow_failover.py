"""Raw M1 failover routing: deterministic whole-bar selection and route validation."""
import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import LiveStore
from fx.shadow.feed import ContinuousLiveStore, load_routes


PRIMARY = "fxcm-usdreal03"
BACKUP = "fxcm-usddemo02"
SYMBOL = "EURUSD"
START = pd.Timestamp("2026-11-23T10:00:00Z")


def route(**changes):
    return {SYMBOL: {"mode": "failover", "enabled": True, "primary": PRIMARY,
                     "backup": BACKUP, "grace_seconds": 120, "only_local": True,
                     **changes}}


def bars(m1_factory, minutes, price, source):
    frame = m1_factory([START + pd.Timedelta(minutes=i) for i in minutes],
                       mids=[price + i * 0.0001 for i in range(len(minutes))], source=source)
    frame["ticks"] = frame.pop("volume")
    frame["backfill"] = False
    frame["recv_time"] = frame["time"] + pd.Timedelta(minutes=1)
    return frame


def test_primary_continuity_and_source_registration_are_strict(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    live.write(PRIMARY, SYMBOL, bars(m1_factory, range(4), 1.1, PRIMARY))
    live.write(BACKUP, SYMBOL, bars(m1_factory, range(4), 1.2, BACKUP))
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())

    got = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=4),
                    now=START + pd.Timedelta(minutes=5))
    assert list(got.time) == [START + pd.Timedelta(minutes=i) for i in range(4)]
    assert list(got.source) == [PRIMARY] * 4
    assert got.bid_open.iloc[0] == pytest.approx(1.0999)
    # An unrelated caller cannot use the route to read either registered feed.
    untouched = feed.read("another-source", SYMBOL)
    assert untouched.empty


def test_backup_waits_grace_but_later_primary_bar_releases_it(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    backup = bars(m1_factory, [0, 1, 2], 1.2, BACKUP)
    live.write(BACKUP, SYMBOL, backup)
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())
    end = START + pd.Timedelta(minutes=3)

    pending = feed.read(PRIMARY, SYMBOL, start=START, end=end,
                        now=START + pd.Timedelta(minutes=2))
    assert pending.empty
    # At 10:05 the 10:00, 10:01 and 10:02 backup bars passed grace (120 s + one M1 close).
    ready = feed.read(PRIMARY, SYMBOL, start=START, end=end,
                      now=START + pd.Timedelta(minutes=5))
    assert list(ready.time) == [START + pd.Timedelta(minutes=i) for i in range(3)]
    assert list(ready.source) == [BACKUP] * 3

    # A newer primary minute makes an otherwise too-young backup bar eligible immediately.
    live.write(PRIMARY, SYMBOL, bars(m1_factory, [3], 1.1, PRIMARY))
    bypass = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=4),
                       now=START + pd.Timedelta(minutes=4))
    assert list(bypass.time) == [START + pd.Timedelta(minutes=i) for i in range(4)]
    assert list(bypass.source) == [BACKUP, BACKUP, BACKUP, PRIMARY]


def test_backup_then_primary_recovery_prefers_primary_per_whole_bar(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    live.write(BACKUP, SYMBOL, bars(m1_factory, range(5), 1.2, BACKUP))
    live.write(PRIMARY, SYMBOL, bars(m1_factory, [3, 4, 5], 1.1, PRIMARY))
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())

    got = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=6), now=None)
    assert list(got.time) == [START + pd.Timedelta(minutes=i) for i in range(6)]
    assert list(got.source) == [BACKUP, BACKUP, BACKUP, PRIMARY, PRIMARY, PRIMARY]
    assert got.loc[3, "bid_open"] == pytest.approx(1.0999)
    assert got.loc[2, "ask_open"] - got.loc[2, "bid_open"] == pytest.approx(0.0002)


def test_nonfinite_quote_bars_are_excluded(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    invalid = bars(m1_factory, [0, 1], 1.2, BACKUP)
    invalid.loc[1, "ask_close"] = float("inf")
    live.write(BACKUP, SYMBOL, invalid)
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())

    got = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=2), now=None)
    assert list(got.time) == [START]
    assert list(got.source) == [BACKUP]


def test_repo_routes_have_the_approved_primary_backup_pair():
    routes = load_routes()
    assert routes["XAUUSD"] == {
        "mode": "failover", "enabled": True, "primary": PRIMARY, "backup": BACKUP,
        "grace_seconds": 120, "only_local": True,
    }
    assert routes["EURUSD"] == routes["XAUUSD"]


def test_broker_empty_proof_requires_intersection_of_both_missing_sources(tmp_path):
    import json
    from fx.bridge.receiver import STATE_VERSION
    from fx.shadow.runner import BrokerEmpty

    state = tmp_path / "bridge.json"
    minute = int(START.timestamp())
    payload = {"version": STATE_VERSION, "sources": {
        PRIMARY: {"symbols": {SYMBOL: {"source_empty": [[minute, minute + 180]]}}},
        BACKUP: {"symbols": {SYMBOL: {"source_empty": [[minute + 60, minute + 240]]}}},
    }}
    state.write_text(json.dumps(payload), encoding="utf-8")
    empty = BrokerEmpty(state)
    assert empty.ranges_for_sources((PRIMARY, BACKUP), SYMBOL) == [(minute + 60, minute + 180)]
    # A proof from only one source cannot clear a missing aggregate minute.
    payload["sources"].pop(BACKUP)
    state.write_text(json.dumps(payload), encoding="utf-8")
    assert empty.ranges_for_sources((PRIMARY, BACKUP), SYMBOL) is None


@pytest.mark.parametrize("only_local", [True, False])
def test_pipeline_switches_are_logged_once_and_replay_keeps_committed_bars(
        tmp_path, m1_factory, monkeypatch, only_local):
    import json
    import sys

    from fx.backtest import CostModel, Sizing
    from fx.data import config
    from fx.shadow.runner import Pipeline, register
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", "failover", strategy, PRIMARY,
                       symbols={SYMBOL: config.symbol(SYMBOL)}, cost=CostModel(),
                       sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, now=START, simulated=True)
    live_store = LiveStore(tmp_path / "live")
    feed = ContinuousLiveStore(live_store, {SYMBOL: {"session": config.symbol(SYMBOL)["session"]}},
                               route(only_local=only_local))

    class LocalWorker:
        id = "test-worker"

        def worker_command(self):
            return [sys.executable, "-u", "-m", "fx.shadow.worker"]

    host = None if only_local else LocalWorker()
    pipeline = Pipeline(journal, feed, delay_s=180, host=host)
    live_store.write(PRIMARY, SYMBOL, bars(m1_factory, [0, 1], 1.1, PRIMARY))
    pipeline.tick(now=START + pd.Timedelta(minutes=2))
    events_file = journal.directory / "feed_switches.jsonl"
    assert not events_file.exists()
    assert "last_feed_switch" not in journal.read_snapshot(limit=-1)["status"]

    live_store.write(BACKUP, SYMBOL, bars(m1_factory, [2, 3], 1.2, BACKUP))
    # At +4 minutes the backup bars are present but have not passed grace.
    pipeline.tick(now=START + pd.Timedelta(minutes=4))
    assert not events_file.exists()
    pending_status = journal.read_snapshot(limit=-1)["status"]
    assert pending_status["state"] == "waiting" and pending_status["gap"] is None
    assert pending_status["m1_bars"] == 2
    assert "last_feed_switch" not in pending_status

    live_store.write(PRIMARY, SYMBOL, bars(m1_factory, [4, 5, 6, 7], 1.1, PRIMARY))
    append_switches = Pipeline._append_switches

    def append_with_partial_second_record(self, pending):
        append_switches(self, pending[:1])
        second = (json.dumps(pending[1], ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        with self.switch_log.open("ab") as stream:
            stream.write(second[: max(1, len(second) // 2)])
        raise OSError("injected partial feed switch write")

    monkeypatch.setattr(Pipeline, "_append_switches", append_with_partial_second_record)
    with pytest.raises(OSError, match="injected partial"):
        pipeline.tick(now=START + pd.Timedelta(minutes=10))
    monkeypatch.setattr(Pipeline, "_append_switches", append_switches)
    stage_file = journal.directory / "feed_switches.pending.json"
    assert stage_file.exists()
    committed = journal.read_snapshot(limit=-1, replay=True)
    assert committed["status"]["last_bar_source"] == PRIMARY
    assert committed["status"]["executor"] == ("mac" if only_local else "test-worker")
    assert committed["status"]["last_feed_switch"] == {
        "time": (START + pd.Timedelta(minutes=4)).isoformat(),
        "from": BACKUP, "to": PRIMARY, "reason": "primary_recovered",
    }

    events = json.loads(stage_file.read_text(encoding="utf-8"))["events"]
    assert len(events) == 2
    assert [(event["time"], event["from"], event["to"], event["reason"]) for event in events] == [
        ((START + pd.Timedelta(minutes=2)).isoformat(), PRIMARY, BACKUP, "primary_unavailable"),
        ((START + pd.Timedelta(minutes=4)).isoformat(), BACKUP, PRIMARY, "primary_recovered")]
    assert all(set(event) == {"time", "recorded_at", "pipeline", "symbol", "from", "to", "reason"}
               for event in events)
    assert all(event["recorded_at"] == (START + pd.Timedelta(minutes=10)).isoformat()
               and event["pipeline"] == "failover" and event["symbol"] == SYMBOL for event in events)
    assert committed["status"]["sources_admitted"] == {BACKUP: 2, PRIMARY: 4}
    assert list(committed["market"]["time"]) == [START + pd.Timedelta(minutes=i) for i in range(8)]
    assert list(committed["market"]["source"]) == [PRIMARY, PRIMARY, BACKUP, BACKUP,
                                                   PRIMARY, PRIMARY, PRIMARY, PRIMARY]

    # A later primary backfill must not replace already committed backup minutes.
    corrected = bars(m1_factory, [2], 1.3, PRIMARY)
    corrected["backfill"] = True
    live_store.write(PRIMARY, SYMBOL, corrected)

    pipeline.close()
    reopened = Pipeline(journal, feed, delay_s=180, host=host)
    assert stage_file.exists()  # startup defers reconciliation until the next locked tick
    reopened.tick(now=START + pd.Timedelta(minutes=10))
    assert not stage_file.exists()
    recovered = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert recovered == events
    before = committed["market"].loc[committed["market"]["time"] == START + pd.Timedelta(minutes=2)]
    after = reopened.market.loc[reopened.market["time"] == START + pd.Timedelta(minutes=2)]
    assert before.iloc[0]["source"] == BACKUP
    assert after.iloc[0]["source"] == BACKUP
    assert after.iloc[0]["bid_open"] == before.iloc[0]["bid_open"]

    replayed = journal.read_snapshot(limit=-1, replay=True)
    assert replayed["status"] == committed["status"]
    pd.testing.assert_frame_equal(replayed["market"], committed["market"])
    for ledger in ("trades", "orders", "rejects", "skips"):
        assert replayed[ledger] == committed[ledger]
    assert len(events_file.read_text(encoding="utf-8").splitlines()) == 2
    reopened.close()


def test_pipeline_requires_both_broker_empty_proofs_for_a_missing_minute(tmp_path, m1_factory):
    import json

    from fx.backtest import CostModel, Sizing
    from fx.bridge.receiver import STATE_VERSION
    from fx.data import config
    from fx.shadow.runner import BrokerEmpty, Pipeline, register
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", "empty-proof", strategy, PRIMARY,
                       symbols={SYMBOL: config.symbol(SYMBOL)}, cost=CostModel(),
                       sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, now=START, simulated=True)
    live_store = LiveStore(tmp_path / "live")
    feed = ContinuousLiveStore(live_store, {SYMBOL: {"session": config.symbol(SYMBOL)["session"]}}, route())
    state = tmp_path / "bridge.json"
    missing = int((START + pd.Timedelta(minutes=2)).timestamp())

    def write_state(include_backup):
        sources = {PRIMARY: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}}}
        if include_backup:
            sources[BACKUP] = {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}}
        state.write_text(json.dumps({"version": STATE_VERSION, "sources": sources}), encoding="utf-8")

    live_store.write(PRIMARY, SYMBOL, bars(m1_factory, [0, 1, 3, 4, 5], 1.1, PRIMARY))
    write_state(include_backup=False)
    pipeline = Pipeline(journal, feed, delay_s=0, broker_empty=BrokerEmpty(state))
    now = START + pd.Timedelta(minutes=6)
    pipeline.tick(now=now)
    first = journal.read_snapshot(limit=-1, replay=True)
    assert first["status"]["gap"] == (START + pd.Timedelta(minutes=2)).isoformat()
    assert first["skips"] == []

    write_state(include_backup=True)
    pipeline.tick(now=now)
    second = journal.read_snapshot(limit=-1, replay=True)
    assert [(skip["start"], skip["end"], skip["minutes"]) for skip in second["skips"]] == [
        ((START + pd.Timedelta(minutes=2)).isoformat(),
         (START + pd.Timedelta(minutes=3)).isoformat(), 1)]
    assert list(second["market"]["time"]) == [START + pd.Timedelta(minutes=i) for i in (0, 1, 3, 4, 5)]


@pytest.mark.parametrize("bad", [True, -1, float("nan"), float("inf"), "120", None,
                                  pytest.param(10**1000, id="oversized-integer")])
def test_failover_route_rejects_invalid_grace(tmp_path, bad):
    payload = {"schema_version": 1, "symbols": {SYMBOL: {
        "mode": "failover", "enabled": True, "primary": PRIMARY, "backup": BACKUP,
        "grace_seconds": bad, "only_local": True,
    }}}
    config = tmp_path / "routes.yaml"
    config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="grace_seconds"):
        load_routes(config)


@pytest.mark.parametrize("change, error", [
    ({"primary": BACKUP}, "differ"),
    ({"backup": "../escape"}, "backup"),
    ({"primary": "BadSource"}, "primary"),
    ({"only_local": 1}, "only_local"),
])
def test_failover_route_validates_source_identity_and_local_policy(tmp_path, change, error):
    fields = {"mode": "failover", "enabled": True, "primary": PRIMARY, "backup": BACKUP,
              "grace_seconds": 0, "only_local": True, **change}
    config = tmp_path / "routes.yaml"
    config.write_text(yaml.safe_dump({"schema_version": 1, "symbols": {SYMBOL: fields}}), encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_routes(config)

