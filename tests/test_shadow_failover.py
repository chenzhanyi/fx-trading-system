"""Raw M1 failover routing: deterministic whole-bar selection and route validation."""
import numpy as np
import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import PRICE_COLS, LiveStore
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


def test_failover_interval_reads_match_full_frame_slices(tmp_path, m1_factory):
    import numpy as np

    live = LiveStore(tmp_path / "live")
    rng = np.random.default_rng(73129)
    minutes = np.arange(30)
    primary_minutes = minutes[rng.random(len(minutes)) < 0.38]
    backup_minutes = minutes[rng.random(len(minutes)) < 0.82]
    live.write(PRIMARY, SYMBOL, bars(m1_factory, primary_minutes, 1.1, PRIMARY))
    live.write(BACKUP, SYMBOL, bars(m1_factory, backup_minutes, 1.2, BACKUP))
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())
    end = START + pd.Timedelta(minutes=30)
    now = START + pd.Timedelta(minutes=18)
    full = feed.read(PRIMARY, SYMBOL, start=START, end=end, now=now)

    # Partition the same range several ways and require concatenated interval reads
    # to reconstruct the full-frame selection exactly.
    for _ in range(6):
        cuts = np.sort(np.concatenate(([0, 30], rng.integers(0, 31, size=12))))
        parts = []
        for left, right in zip(cuts, cuts[1:]):
            begin = START + pd.Timedelta(minutes=int(left))
            finish = START + pd.Timedelta(minutes=int(right))
            parts.append(feed.read(PRIMARY, SYMBOL, start=begin, end=finish, now=now))
        partitioned = pd.concat(parts, ignore_index=True)
        pd.testing.assert_frame_equal(partitioned, full.reset_index(drop=True))


def test_narrow_failover_range_uses_later_closed_primary_for_backup_release(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    live.write(BACKUP, SYMBOL, bars(m1_factory, [0], 1.2, BACKUP))
    live.write(PRIMARY, SYMBOL, bars(m1_factory, [1], 1.1, PRIMARY))
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())
    # The 10:01 primary bar is closed at 10:02; the 10:00 backup bar has only
    # one minute of grace elapsed (the configured grace is two minutes).
    now = START + pd.Timedelta(minutes=2)
    narrow = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=1), now=now)
    assert list(narrow.time) == [START]
    assert list(narrow.source) == [BACKUP]


def test_invalid_later_primary_does_not_release_young_backup(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    live.write(BACKUP, SYMBOL, bars(m1_factory, [0], 1.2, BACKUP))
    invalid_primary = bars(m1_factory, [1], 1.1, PRIMARY)
    invalid_primary.loc[:, "ask_close"] = float("inf")
    live.write(PRIMARY, SYMBOL, invalid_primary)
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())

    got = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=2),
                    now=START + pd.Timedelta(minutes=2))
    assert START not in set(got["time"])
    assert BACKUP not in set(got["source"])


def test_unclosed_later_primary_does_not_release_young_backup(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    live.write(BACKUP, SYMBOL, bars(m1_factory, [0], 1.2, BACKUP))
    live.write(PRIMARY, SYMBOL, bars(m1_factory, [1], 1.1, PRIMARY))
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())

    # At 10:01:30 the later primary minute is still forming and cannot release
    # the 10:00 backup bar; only 30 seconds of its two-minute grace have elapsed.
    got = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=2),
                    now=START + pd.Timedelta(minutes=1, seconds=30))
    assert START not in set(got["time"])
    assert BACKUP not in set(got["source"])


def test_nonfinite_quote_bars_are_excluded(tmp_path, m1_factory):
    live = LiveStore(tmp_path / "live")
    invalid = bars(m1_factory, [0, 1], 1.2, BACKUP)
    invalid.loc[1, "ask_close"] = float("inf")
    live.write(BACKUP, SYMBOL, invalid)
    feed = ContinuousLiveStore(live, {SYMBOL: {"session": {}}}, route())

    got = feed.read(PRIMARY, SYMBOL, start=START, end=START + pd.Timedelta(minutes=2), now=None)
    finite = np.isfinite(got.loc[:, list(PRICE_COLS)].to_numpy(dtype=float)).all(axis=1)
    # Only the finite bar is selectable; the non-finite minute is returned solely as
    # blocking evidence (the runner filters it into missing_quote_bars, never trades it).
    assert list(got.loc[finite, "time"]) == [START]
    assert list(got.loc[finite, "source"]) == [BACKUP]
    assert list(got.loc[~finite, "time"]) == [START + pd.Timedelta(minutes=1)]


def test_repo_routes_have_the_approved_primary_backup_pair():
    routes = load_routes()
    assert routes["XAUUSD"] == {
        "mode": "failover", "enabled": True, "primary": PRIMARY, "backup": BACKUP,
        "grace_seconds": 120, "backup_stale_seconds": 1800, "only_local": True,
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


@pytest.mark.parametrize("ready", [False, True])
def test_mixed_merged_and_failover_gate_only_blocks_merged_symbol(tmp_path, monkeypatch, ready):
    from fx.shadow import cli, continuation
    from fx.shadow import feed
    from fx.bridge import hourly_spread
    from fx.shadow.journal import Journal
    from types import SimpleNamespace

    root = tmp_path / "shadow"
    root.mkdir()
    for name, symbol, source in (("fxcm-eur-cz1", "EURUSD", PRIMARY),
                                 ("fxcm-xau-ma", "XAUUSD", BACKUP)):
        Journal(root / name).create({"id": name, "symbol": symbol, "source": source,
                                     "start": START.isoformat(), "warmup_days": 0}, b"{}")

    class Gate:
        protected_symbols = ("XAUUSD", "EURUSD")

        def __init__(self, *_args):
            pass

        @staticmethod
        def evaluate():
            return {"ready": ready, "profile_sha256": "a" * 64,
                    "symbols": {"XAUUSD": {"ready": ready, "missing_buckets": ["Tue/06"] if not ready else []},
                                "EURUSD": {"ready": True, "missing_buckets": []}}}

    replayed = []
    ticked = []
    settings = {"shadow": {"directory": str(root)},
                "bridge": {"live_dir": str(tmp_path / "live"), "state_file": str(tmp_path / "state.json")}}
    settings["shadow"]["directory"] = str(tmp_path / "configured-ledger-root")
    monkeypatch.setattr(cli.config, "settings", lambda: settings)
    monkeypatch.setattr(cli.config, "symbols", lambda: {"EURUSD": {}, "XAUUSD": {}})
    monkeypatch.setattr(cli, "journal_root", lambda _settings: root)
    monkeypatch.setattr(cli, "paths_from_settings", lambda *_args: (tmp_path / "live", tmp_path / "state.json"))
    monkeypatch.setattr(cli, "load_hosts", lambda _settings: {})
    monkeypatch.setattr(feed, "load_routes", lambda: {
        **route(), "XAUUSD": {"mode": "merged", "enabled": True}})
    monkeypatch.setattr(feed, "GapSpreadReleaseGate", Gate)
    monkeypatch.setattr(cli, "_journal_intersects_gap", lambda *_args: True)
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "profile-cache")
    monkeypatch.setattr(continuation, "load_profile_config", lambda: (
        {"gap_end_exclusive_utc": "2026-11-18T05:14:00Z"}, "b" * 64))
    monkeypatch.setattr(cli, "_record_shadow_pass", lambda *_args, **_kwargs: None)

    def capture_advance(self, *_args, **_kwargs):
        replayed.extend(self.target_pipeline_ids)
        return {"state": "pending", "pipelines": {name: {"state": "pending"}
                                                      for name in self.target_pipeline_ids}}

    monkeypatch.setattr(continuation.GapReplayRelease, "advance", capture_advance)

    monkeypatch.setattr(cli, "Pipeline", lambda journal, *_a, **_k: type(
        "Worker", (), {"tick": lambda self: ticked.append(journal.directory.name), "close": lambda self: None})())
    cli.command(SimpleNamespace(shadow_action="run", once=True, poll_seconds=1))
    assert ticked == ["fxcm-eur-cz1"]
    if ready:
        assert set(replayed) == {"fxcm-xau-ma", "auto-yt-b60b-zn-3ne-639d-i01-v1-xauusd"}
    else:
        assert replayed == []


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


@pytest.mark.parametrize("backup_has_valid_bar", [False, True])
def test_pipeline_invalid_primary_minute_is_not_skipped_on_broker_empty_proof(
        tmp_path, m1_factory, backup_has_valid_bar):
    import json

    from fx.backtest import CostModel, Sizing
    from fx.bridge.receiver import STATE_VERSION
    from fx.data import config
    from fx.shadow.runner import BrokerEmpty, Pipeline, register
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", "invalid-proof", strategy, PRIMARY,
                       symbols={SYMBOL: config.symbol(SYMBOL)}, cost=CostModel(),
                       sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, now=START, simulated=True)
    live_store = LiveStore(tmp_path / "live")
    feed = ContinuousLiveStore(live_store, {SYMBOL: {"session": config.symbol(SYMBOL)["session"]}}, route())
    invalid = bars(m1_factory, [2], 1.1, PRIMARY)
    invalid.loc[:, "ask_close"] = float("inf")
    live_store.write(PRIMARY, SYMBOL,
                     pd.concat([bars(m1_factory, [0, 1, 3, 4, 5], 1.1, PRIMARY), invalid],
                               ignore_index=True))
    if backup_has_valid_bar:
        live_store.write(BACKUP, SYMBOL, bars(m1_factory, [2], 1.2, BACKUP))
    state = tmp_path / "bridge.json"
    missing = int((START + pd.Timedelta(minutes=2)).timestamp())
    state.write_text(json.dumps({"version": STATE_VERSION, "sources": {
        PRIMARY: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}},
        BACKUP: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}},
    }}), encoding="utf-8")
    pipeline = Pipeline(journal, feed, delay_s=0, broker_empty=BrokerEmpty(state))
    try:
        pipeline.tick(now=START + pd.Timedelta(minutes=6))
        snapshot = journal.read_snapshot(limit=-1, replay=True)
        if backup_has_valid_bar:
            assert snapshot["status"]["gap"] is None
            assert snapshot["skips"] == []
            recovered = snapshot["market"].loc[snapshot["market"]["time"] == START + pd.Timedelta(minutes=2)]
            assert len(recovered) == 1 and recovered.iloc[0]["source"] == BACKUP
        else:
            assert snapshot["status"]["gap"] == (START + pd.Timedelta(minutes=2)).isoformat()
            assert snapshot["skips"] == []
            assert list(snapshot["market"]["time"]) == [START, START + pd.Timedelta(minutes=1)]
    finally:
        pipeline.close()


def test_pipeline_grace_edge_does_not_skip_invalid_minute_after_pending_backup(tmp_path, m1_factory):
    import json

    from fx.backtest import CostModel, Sizing
    from fx.bridge.receiver import STATE_VERSION
    from fx.data import config
    from fx.shadow.runner import BrokerEmpty, Pipeline, register
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", "grace-empty-proof", strategy, PRIMARY,
                       symbols={SYMBOL: config.symbol(SYMBOL)}, cost=CostModel(),
                       sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, now=START, simulated=True)
    live_store = LiveStore(tmp_path / "live")
    feed = ContinuousLiveStore(live_store, {SYMBOL: {"session": config.symbol(SYMBOL)["session"]}}, route())
    invalid = bars(m1_factory, [1], 1.1, PRIMARY)
    invalid.loc[:, "ask_close"] = float("inf")
    live_store.write(PRIMARY, SYMBOL, invalid)
    live_store.write(BACKUP, SYMBOL, bars(m1_factory, [0], 1.2, BACKUP))

    missing = int((START + pd.Timedelta(minutes=1)).timestamp())
    state = tmp_path / "bridge.json"
    state.write_text(json.dumps({"version": STATE_VERSION, "sources": {
        PRIMARY: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}},
        BACKUP: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}},
    }}), encoding="utf-8")
    pipeline = Pipeline(journal, feed, delay_s=0, broker_empty=BrokerEmpty(state))
    try:
        pipeline.tick(now=START + pd.Timedelta(minutes=2))
        pending = journal.read_snapshot(limit=-1, replay=True)
        assert pending["status"]["state"] == "waiting"
        assert pending["status"]["gap"] is None
        assert any(row["time"] == (START + pd.Timedelta(minutes=1)).isoformat()
                   for row in pending["status"].get("missing_quote_bars", []))
        assert pending["market"].empty
        assert pending["skips"] == []

        pipeline.tick(now=START + pd.Timedelta(minutes=3))
        resolved = journal.read_snapshot(limit=-1, replay=True)
        assert resolved["status"]["gap"] == (START + pd.Timedelta(minutes=1)).isoformat()
        assert resolved["skips"] == []
        assert list(resolved["market"]["time"]) == [START]
        assert list(resolved["market"]["source"]) == [BACKUP]
    finally:
        pipeline.close()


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


def test_pipeline_invalid_backup_only_minute_is_not_skipped_on_broker_empty_proof(tmp_path, m1_factory):
    """Primary misses minute 2, backup sends an invalid bar there, both sources claim source_empty:
    the pipeline must stop at minute 2 (gap) and never skip it."""
    import json

    from fx.backtest import CostModel, Sizing
    from fx.bridge.receiver import STATE_VERSION
    from fx.data import config
    from fx.shadow.runner import BrokerEmpty, Pipeline, register
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", "invalid-backup-proof", strategy, PRIMARY,
                       symbols={SYMBOL: config.symbol(SYMBOL)}, cost=CostModel(),
                       sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, now=START, simulated=True)
    live_store = LiveStore(tmp_path / "live")
    feed = ContinuousLiveStore(live_store, {SYMBOL: {"session": config.symbol(SYMBOL)["session"]}}, route())
    live_store.write(PRIMARY, SYMBOL, bars(m1_factory, [0, 1, 3, 4, 5], 1.1, PRIMARY))
    invalid = bars(m1_factory, [2], 1.2, BACKUP)
    invalid.loc[:, "ask_close"] = float("inf")
    live_store.write(BACKUP, SYMBOL, invalid)
    state = tmp_path / "bridge.json"
    missing = int((START + pd.Timedelta(minutes=2)).timestamp())
    state.write_text(json.dumps({"version": STATE_VERSION, "sources": {
        PRIMARY: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}},
        BACKUP: {"symbols": {SYMBOL: {"source_empty": [[missing, missing + 60]]}}},
    }}), encoding="utf-8")
    pipeline = Pipeline(journal, feed, delay_s=0, broker_empty=BrokerEmpty(state))
    try:
        pipeline.tick(now=START + pd.Timedelta(minutes=6))
        snapshot = journal.read_snapshot(limit=-1, replay=True)
        assert snapshot["status"]["gap"] == (START + pd.Timedelta(minutes=2)).isoformat()
        assert snapshot["skips"] == []
        assert list(snapshot["market"]["time"]) == [START, START + pd.Timedelta(minutes=1)]
    finally:
        pipeline.close()
