"""Conformance coverage for the opt-in incremental shadow execution path."""
from __future__ import annotations

import copy
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from conftest import make_m1, random_walk_m1
from test_shadow import frozen_strategy


def _fixture(tmp_path):
    """Build a normal frozen strategy and its persisted runner configuration."""
    from fx.backtest import CostModel, Sizing
    from fx.data import config as data_config
    from fx.shadow.runner import register

    strategy_dir = frozen_strategy(tmp_path)
    journal = register(
        tmp_path / "shadow", "incremental", strategy_dir, "sim",
        symbols={"EURUSD": data_config.symbol("EURUSD")}, cost=CostModel(),
        sizing=Sizing("fixed", lots=0.1), initial_balance=10_000,
        warmup_days=0, simulated=True, now="2024-03-04T00:00:00Z",
    )
    config = journal.read_snapshot(limit=-1, replay=True)["config"]
    from fx.strategies.loader import load_class
    return config, load_class(strategy_dir)


def _engines(config, strategy_class):
    from fx.shadow.execution import ForwardExecution, make_execution

    reference = ForwardExecution(copy.deepcopy(config), strategy_class())
    incremental = make_execution({**config, "incremental_bars": True}, strategy_class())
    return reference, incremental


def _same(reference, incremental):
    from fx.shadow.journal import encode
    from fx.data.resample import TIMEFRAMES
    import numpy as np

    assert encode(reference.snapshot()) == encode(incremental.snapshot())
    assert reference.cursor == incremental.cursor
    for key in ("trades", "orders", "rejects"):
        assert encode(reference.ledgers()[key]) == encode(incremental.ledgers()[key])
    for name in ("t", "bo", "bh", "bl", "bc", "ao", "ah", "al", "ac"):
        expected, actual = getattr(reference, name), getattr(incremental, name)
        assert expected.dtype == actual.dtype
        assert expected.tobytes() == actual.tobytes()
    for timeframe in ("M1", *TIMEFRAMES):
        expected, expected_close_ns = reference.gate._table(timeframe)
        actual, actual_close_ns = incremental.gate._table(timeframe)
        pd.testing.assert_frame_equal(expected, actual, check_exact=True)
        assert expected_close_ns.dtype == actual_close_ns.dtype
        assert expected_close_ns.tobytes() == actual_close_ns.tobytes()


def _steps(n, rng):
    """Random advancing input partitions, including one-bar and whole-history cases."""
    if n < 1:
        return []
    cuts = sorted(set([0, n, *range(1, min(n, 8) + 1),
                       *rng.integers(0, n + 1, size=min(n, 16)).tolist()]))
    return [b for a, b in zip(cuts, cuts[1:]) if b > a]


@pytest.mark.parametrize("timeframe", ["M1", "M5", "M15", "H1", "H4", "D1"])
def test_incremental_exact_parity_for_advancing_splits_across_sessions(tmp_path, timeframe):
    config, strategy_class = _fixture(tmp_path)
    config["timeframe"] = timeframe
    # NY-session data spans UTC day boundaries and the Friday/Sunday closure.
    market = random_walk_m1(start="2024-03-08T20:50:00Z", days=5, seed=202603,
                            gap_frac=0.015)
    market["time"] = market["time"].dt.as_unit("ns")
    config["start"] = market["time"].iloc[0] - pd.Timedelta(minutes=1)
    rng = np.random.default_rng(991 + len(timeframe))
    reference, incremental = _engines(config, strategy_class)
    for end in _steps(len(market), rng):
        prefix = market.iloc[:end].reset_index(drop=True)
        reference.advance(prefix)
        incremental.advance(prefix)
        _same(reference, incremental)
    assert incremental.n_decisions == reference.n_decisions
    assert reference.n_decisions > 0


def test_incremental_accepts_late_backfill_and_preserves_journal_equality(tmp_path):
    from fx.shadow.journal import encode

    config, strategy_class = _fixture(tmp_path)
    times = pd.date_range("2024-07-10T10:00:00Z", periods=20, freq="min")
    market = make_m1(times)
    market["time"] = market["time"].dt.as_unit("ns")
    market["backfill"] = False
    market.loc[5, "backfill"] = True
    reference, incremental = _engines(config, strategy_class)
    for end in [1, 4, 9, 10, 20]:
        prefix = market.iloc[:end].reset_index(drop=True)
        reference.advance(prefix)
        incremental.advance(prefix)
        assert encode(reference.ledgers()) == encode(incremental.ledgers())
        _same(reference, incremental)


def test_audit_frequency_skips_replay_and_runs_on_every_nth_live_advance(tmp_path):
    from fx.shadow.execution import IncrementalAuditError, make_execution

    config, strategy_class = _fixture(tmp_path)
    config.update(incremental_bars=True, incremental_bars_audit_every=2)
    market = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=5, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    execution = make_execution(config, strategy_class())
    execution.advance(market.iloc[:3], replay=True)
    assert execution._audit_advances == 0
    execution.advance(market.iloc[:4])
    assert execution._audit_advances == 1
    execution.bc[0] += 0.01234
    with pytest.raises(IncrementalAuditError, match="incremental_bars_audit_mismatch"):
        execution.advance(market)
    assert execution._audit_advances == 2


def test_shadow_run_once_persists_audit_phase_and_stops_on_corruption(tmp_path, monkeypatch):
    """Exercise three CLI one-shot runs, including a forced audit after restart."""
    import argparse
    from fx.backtest import CostModel, Sizing
    from fx.bridge.livestore import LiveStore
    from fx.data import config as data_config
    from fx.shadow.incremental import IncrementalExecution
    from fx.shadow import feed
    from fx.shadow.runner import Pipeline, register
    from fx.shadow import cli
    from fx.shadow.journal import encode

    strategy_dir = frozen_strategy(tmp_path)
    root = tmp_path / "pipeline"
    live_dir = tmp_path / "live"
    settings = {
        "shadow": {"directory": str(root), "incremental_bars": True,
                   "incremental_bars_audit_every": 2},
        "bridge": {"live_max_delay_s": 0},
        "runs_dir": str(tmp_path / "runs"),
    }
    monkeypatch.setenv("FX_SHADOW_DIR", str(root))
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr(cli, "config", data_config)
    monkeypatch.setattr(cli, "paths_from_settings", lambda *_: (live_dir, tmp_path / "bridge-status.json"))
    monkeypatch.setattr(feed, "load_routes", lambda: {})
    monkeypatch.setattr(feed.GapSpreadReleaseGate, "protected_symbols", ())
    monkeypatch.setattr(cli, "load_hosts", lambda *_: {})
    journal = register(
        root, "once_audit", strategy_dir, "sim",
        symbols={"EURUSD": data_config.symbol("EURUSD")}, cost=CostModel(),
        sizing=Sizing("fixed", lots=0.1), initial_balance=10_000,
        warmup_days=0, simulated=True, now="2024-07-10T09:59:00Z",
    )
    live = LiveStore(live_dir)
    data = make_m1(pd.date_range("2024-07-10T09:59:00Z", periods=5, freq="min"))
    data["time"] = data["time"].dt.as_unit("ns")
    stream = data.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream.iloc[:2])

    audits = []
    original_audit = IncrementalExecution._audit

    def counted_audit(self, *args, **kwargs):
        audits.append(self._audit_advances)
        return original_audit(self, *args, **kwargs)

    monkeypatch.setattr(IncrementalExecution, "_audit", counted_audit)
    original_tick = Pipeline.tick
    runs = 0

    def tick_once(self, now=None, **kwargs):
        nonlocal runs
        runs += 1
        if runs == 3:
            self.execution.cursor += 1
        tick_time = {1: "2024-07-10T10:05:00Z", 2: "2024-07-10T10:06:00Z",
                     3: "2024-07-10T10:07:00Z"}[runs]
        return original_tick(self, now=tick_time, **kwargs)

    monkeypatch.setattr(Pipeline, "tick", tick_once)
    parser = argparse.ArgumentParser()
    cli.add_args(parser)
    args = parser.parse_args(["run", "--once"])
    args.func(args)
    status = journal.read_snapshot(limit=-1, replay=True)["status"]
    assert status["incremental_bars_audit_rounds"] == 1

    live.write("sim", "EURUSD", stream.iloc[[2]])
    args.func(args)
    before_third = journal.read_snapshot(limit=-1, replay=True)
    assert before_third["status"]["incremental_bars_audit_rounds"] == 2

    live.write("sim", "EURUSD", stream.iloc[[3]])
    with pytest.raises(SystemExit) as exit_info:
        args.func(args)
    assert exit_info.value.code == 1
    failed = journal.read_snapshot(limit=-1, replay=True)["status"]
    after_failure = journal.read_snapshot(limit=-1, replay=True)
    assert failed["incremental_bars_audit_rounds"] == 2
    assert failed["state"] == "error"
    assert "incremental_bars_audit_mismatch" in failed["error"]
    assert failed.get("as_of") == before_third["status"].get("as_of")
    assert len(after_failure["market"]) == len(before_third["market"])
    for ledger in ("trades", "orders", "rejects"):
        assert encode(after_failure[ledger]) == encode(before_third[ledger])
    assert audits == [1, 2, 3]


@pytest.mark.parametrize("strategy_name,timeframe", [("cz1", "M5"), ("ma_cross_demo", "M15")])
def test_incremental_actual_frozen_strategy_exercises_real_bar_decisions(
    tmp_path, strategy_name, timeframe
):
    from fx.shadow.journal import encode
    from fx.strategies.loader import load_class

    strategy_dir = Path(__file__).resolve().parents[1] / "strategies" / strategy_name
    config, _ = _fixture(tmp_path)
    config["timeframe"] = timeframe
    assert config["timeframe"] == timeframe
    # Volatile walk is deterministic and crosses multiple decisions on either TF.
    market = random_walk_m1(start="2024-03-04", days=12, seed=1441, gap_frac=0.01)
    market["time"] = market["time"].dt.as_unit("ns")
    config["start"] = market["time"].iloc[0] - pd.Timedelta(minutes=1)
    cls = load_class(strategy_dir)
    baseline, incremental = _engines(config, cls)
    for end in _steps(len(market), np.random.default_rng(455)):
        prefix = market.iloc[:end].reset_index(drop=True)
        baseline.advance(prefix)
        incremental.advance(prefix)
        _same(baseline, incremental)
    assert incremental.n_decisions > 10
    assert encode(baseline.ledgers()) == encode(incremental.ledgers())


def test_audit_detects_real_market_mutation_and_latches_pipeline_error(tmp_path):
    from fx.backtest import CostModel, Sizing
    from fx.data import config as data_config
    from fx.shadow.journal import encode
    from fx.shadow.runner import Pipeline, register
    from fx.bridge.livestore import LiveStore

    _config, _ = _fixture(tmp_path)
    strategy_dir = tmp_path / "shadow_fixture"
    journal = register(
        tmp_path / "pipeline", "audited", strategy_dir, "sim",
        symbols={"EURUSD": data_config.symbol("EURUSD")}, cost=CostModel(),
        sizing=Sizing("fixed", lots=0.1), initial_balance=10_000,
        warmup_days=0, simulated=True, now="2024-07-10T09:59:00Z",
    )
    live = LiveStore(tmp_path / "live")
    data = make_m1(pd.date_range("2024-07-10T09:59:00Z", periods=8, freq="min"))
    data["time"] = data["time"].dt.as_unit("ns")
    stream = data.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream.iloc[:4])
    pipeline = Pipeline(journal, live, incremental_bars=True, incremental_bars_audit_every=1)
    pipeline.tick(now="2024-07-10T10:10:00Z")
    before = journal.read_snapshot(limit=-1, replay=True)
    # Corrupt an already consumed OHLC field in the incremental price cache.
    execution = pipeline.execution
    candidates = ["bc", "bo", "bh", "bl", "ac", "ao", "ah", "al"]
    field = next(name for name in candidates if hasattr(execution, name))
    values = getattr(execution, field)
    values[0] = values[0] + 0.01234
    live.write("sim", "EURUSD", stream.iloc[[4]])
    with pytest.raises(Exception, match="incremental_bars_audit_mismatch"):
        pipeline.tick(now="2024-07-10T10:12:00Z")
    failed = journal.read_snapshot(limit=-1, replay=True)
    assert encode(before["trades"]) == encode(failed["trades"])
    assert encode(before["orders"]) == encode(failed["orders"])
    assert encode(before["rejects"]) == encode(failed["rejects"])
    assert "incremental_bars_audit_mismatch" in str(failed["status"].get("error", ""))
    assert failed["status"]["state"] == "error"
    assert failed["status"].get("as_of") == before["status"].get("as_of")
    assert len(failed["market"]) == len(before["market"])
    assert failed["status"]["execution"]["n_decisions"] == before["status"]["execution"]["n_decisions"]
    with pytest.raises(Exception, match="incremental_bars_audit_mismatch"):
        Pipeline(journal, live, incremental_bars=True, incremental_bars_audit_every=1).tick(
            now="2024-07-10T10:13:00Z")


def test_remote_worker_audit_error_is_typed_and_never_falls_back_to_mac(tmp_path, monkeypatch):
    from fx.backtest import CostModel, Sizing
    from fx.bridge.livestore import LiveStore
    from fx.data import config as data_config
    from fx.shadow import worker
    from fx.shadow.execution import IncrementalAuditError
    from fx.shadow.journal import encode
    from fx.shadow.remote import RemoteError
    from fx.shadow.runner import Pipeline, register

    _fixture(tmp_path)
    journal = register(
        tmp_path / "pipeline", "remote_audit", tmp_path / "shadow_fixture", "sim",
        symbols={"EURUSD": data_config.symbol("EURUSD")}, cost=CostModel(),
        sizing=Sizing("fixed", lots=0.1), initial_balance=10_000,
        warmup_days=0, simulated=True, now="2024-07-10T09:59:00Z",
    )

    class InProcessWorker:
        id = "local-test-worker"
        def __init__(self, host):
            self.host = host
            self.ready = False
        def initialize(self, config, strategy, market):
            self.config = config
            result = worker._init_compute({"config": config, "strategy": strategy, "market": market})
            self.ready = True
            return result
        def advance(self, name, market):
            try:
                return worker._advance_compute({"name": name, "market": market})
            except Exception as exc:
                # Match worker.main's JSONL error envelope and RemoteWorker decoding.
                raise RemoteError(f"{type(exc).__name__}: {exc}") from exc
        def close(self):
            self.ready = False
            worker._execution = worker._market = worker._name = None
            worker._cot_binding = worker._cot_config = None

    monkeypatch.setattr("fx.shadow.runner.RemoteWorker", InProcessWorker)
    monkeypatch.setattr("fx.shadow.runner._new_execution",
                        lambda *args, **kwargs: pytest.fail("remote audit fell back to Mac"))
    live = LiveStore(tmp_path / "live")
    data = make_m1(pd.date_range("2024-07-10T09:59:00Z", periods=8, freq="min"))
    data["time"] = data["time"].dt.as_unit("ns")
    stream = data.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream.iloc[:4])
    pipeline = Pipeline(journal, live, host=type("TestHost", (), {"id": "local-test-worker"})(),
                        incremental_bars=True,
                        incremental_bars_audit_every=1)
    pipeline.tick(now="2024-07-10T10:10:00Z")
    before = journal.read_snapshot(limit=-1, replay=True)
    assert pipeline.remote.config["incremental_bars"] is True
    assert pipeline.remote.config["incremental_bars_audit_every"] == 1
    assert "incremental_bars" not in before["config"]
    assert "incremental_bars_audit_every" not in before["config"]
    assert before["status"]["executor"] == "local-test-worker"
    worker._execution.bc[0] += 0.01234
    live.write("sim", "EURUSD", stream.iloc[[4]])
    with pytest.raises(IncrementalAuditError, match="incremental_bars_audit_mismatch"):
        pipeline.tick(now="2024-07-10T10:12:00Z")
    failed = journal.read_snapshot(limit=-1, replay=True)
    assert failed["status"]["state"] == "error"
    assert failed["status"].get("as_of") == before["status"].get("as_of")
    assert len(failed["market"]) == len(before["market"])
    assert encode(failed["trades"]) == encode(before["trades"])
    assert "incremental_bars_audit_mismatch" in failed["status"]["error"]
    with pytest.raises(IncrementalAuditError, match="incremental_bars_audit_mismatch"):
        Pipeline(journal, live, host=type("TestHost", (), {"id": "local-test-worker"})(),
                 incremental_bars=True, incremental_bars_audit_every=1)


def test_default_runner_does_not_use_incremental_execution(tmp_path, monkeypatch):
    from fx.shadow.execution import ForwardExecution, make_execution
    from fx.shadow.runner import Pipeline, register
    from fx.bridge.livestore import LiveStore
    from fx.backtest import CostModel, Sizing
    from fx.data import config as data_config

    config, _ = _fixture(tmp_path)
    journal = register(
        tmp_path / "pipeline", "default", tmp_path / "shadow_fixture", "sim",
        symbols={"EURUSD": data_config.symbol("EURUSD")}, cost=CostModel(),
        sizing=Sizing("fixed", lots=0.1), initial_balance=10_000,
        warmup_days=0, simulated=True, now="2024-07-10T09:59:00Z",
    )
    calls = []
    original_set_market = ForwardExecution._set_market
    def counted(self, *args, **kwargs):
        calls.append(1)
        return original_set_market(self, *args, **kwargs)
    monkeypatch.setattr(ForwardExecution, "_set_market", counted)
    assert not config.get("incremental_bars", False)
    live = LiveStore(tmp_path / "live")
    bars = make_m1(pd.date_range("2024-07-10T09:59:00Z", periods=4, freq="min"))
    bars["time"] = bars["time"].dt.as_unit("ns")
    live.write("sim", "EURUSD", bars.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=bars["time"] + pd.Timedelta(minutes=1)))
    pipeline = Pipeline(journal, live)
    assert type(pipeline.execution) is ForwardExecution
    pipeline.tick(now="2024-07-10T10:05:00Z")
    assert len(calls) == 1
    more = make_m1(pd.date_range("2024-07-10T10:03:00Z", periods=1, freq="min"))
    more["time"] = more["time"].dt.as_unit("ns")
    live.write("sim", "EURUSD", more.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=more["time"] + pd.Timedelta(minutes=1)))
    pipeline.tick(now="2024-07-10T10:06:00Z")
    assert len(calls) == 2


def test_incremental_benchmark_20_days_plus_200_appends(tmp_path):
    config, strategy_class = _fixture(tmp_path)
    warm = make_m1(pd.date_range("2024-03-04", periods=20 * 1440, freq="min", tz="UTC"))
    warm["time"] = warm["time"].dt.as_unit("ns")
    config["start"] = warm["time"].iloc[0] - pd.Timedelta(minutes=1)
    tail = make_m1(pd.date_range(warm.time.iloc[-1] + pd.Timedelta(minutes=1), periods=200,
                                 freq="min"), mids=np.full(200, 1.12))
    tail["time"] = tail["time"].dt.as_unit("ns")
    reference, incremental = _engines(config, strategy_class)
    reference.advance(warm)
    incremental.advance(warm)
    all_market = pd.concat([warm, tail], ignore_index=True)
    # This is synchronous, in-process work. Wall time includes scheduler and
    # unrelated-machine load, which can swamp the relatively short benchmark.
    # Process CPU time measures the work performed by these two engines.
    t0 = time.process_time()
    for i in range(1, 201):
        reference.advance(all_market.iloc[:len(warm) + i])
    baseline_ms = (time.process_time() - t0) * 1000
    t0 = time.process_time()
    for i in range(1, 201):
        incremental.advance(all_market.iloc[:len(warm) + i])
    incremental_ms = (time.process_time() - t0) * 1000
    print(f"20d M1 + 200 rounds CPU: default={baseline_ms:.1f}ms incremental={incremental_ms:.1f}ms "
          f"ratio={incremental_ms / baseline_ms:.3f}")
    assert incremental_ms / baseline_ms < 0.5
    _same(reference, incremental)


def test_incremental_int8_volume_aggregate_keeps_actual_entry_parity(tmp_path):
    """A widened sum in the final M5 bucket must not be narrowed back to int8."""
    from fx.backtest import Open
    from fx.shadow.journal import encode
    from fx.shadow.execution import ForwardExecution, make_execution

    config, _ = _fixture(tmp_path)
    config["timeframe"] = "M5"
    config["start"] = pd.Timestamp("2024-07-10T09:59:00Z")

    class VolumeThreshold:
        def on_bar(self, ctx):
            bucket = ctx.bars("M5", 1).iloc[-1]
            if bucket["volume"] > 250 and ctx.position is None:
                return Open("long", stop=float(bucket["bid_close"]) - 0.01)

    market = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=6, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    market["volume"] = np.full(6, 60, dtype=np.int8)
    reference = ForwardExecution(copy.deepcopy(config), VolumeThreshold())
    incremental = make_execution({**config, "incremental_bars": True}, VolumeThreshold())
    for end in (1, 5, 6):
        prefix = market.iloc[:end].reset_index(drop=True)
        reference.advance(prefix)
        incremental.advance(prefix)
    _same(reference, incremental)
    assert reference.n_decisions == incremental.n_decisions == 1
    assert reference.pos is not None and incremental.pos is not None
    assert reference.pos.dir == incremental.pos.dir == 1
    assert reference.pos.entry_time == incremental.pos.entry_time == pd.Timestamp("2024-07-10T10:05:00Z")
    assert encode(reference.ledgers()) == encode(incremental.ledgers())
    table, _ = reference.gate._table("M5")
    first_bucket = pd.Timestamp("2024-07-10T10:00:00Z")
    assert table.loc[table["open_time"] == first_bucket, "volume"].iloc[0] == 300


def test_incremental_old_bar_revision_then_append_matches_full_rebuild(tmp_path, caplog):
    from fx.shadow.journal import encode

    config, strategy_class = _fixture(tmp_path)
    config["timeframe"] = "M5"
    config["start"] = pd.Timestamp("2024-07-10T09:59:00Z")
    market = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=12, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    reference, incremental = _engines(config, strategy_class)
    initial = market.iloc[:6].reset_index(drop=True)
    reference.advance(initial)
    incremental.advance(initial)
    revised = initial.copy()
    revised.loc[4, "bid_close"] = 1.10099
    revised = pd.concat([revised, market.iloc[6:11]], ignore_index=True)
    reference.advance(revised)
    incremental.advance(revised)
    assert "previous input tail changed" in caplog.text
    _same(reference, incremental)
    assert encode(reference.ledgers()) == encode(incremental.ledgers())
    ref_table, _ = reference.gate._table("M5")
    inc_table, _ = incremental.gate._table("M5")
    revised_bucket = pd.Timestamp("2024-07-10T10:00:00Z")
    ref_close = ref_table.loc[ref_table["open_time"] == revised_bucket, "bid_close"].iloc[0]
    inc_close = inc_table.loc[inc_table["open_time"] == revised_bucket, "bid_close"].iloc[0]
    assert ref_close == inc_close == 1.10099

    further_append = pd.concat([revised, market.iloc[11:12]], ignore_index=True)
    reference.advance(further_append)
    incremental.advance(further_append)
    _same(reference, incremental)
    assert encode(reference.ledgers()) == encode(incremental.ledgers())


def test_incremental_duplicate_out_of_order_append_matches_full_rebuild(tmp_path, caplog):
    from fx.shadow.journal import encode

    config, strategy_class = _fixture(tmp_path)
    config["timeframe"] = "M5"
    config["start"] = pd.Timestamp("2024-07-10T09:59:00Z")
    market = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=11, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    duplicate = market.iloc[[3]].copy()
    duplicate["bid_close"] = 1.10099
    reference, incremental = _engines(config, strategy_class)
    first = market.iloc[:6].reset_index(drop=True)
    reference.advance(first)
    incremental.advance(first)
    appended = pd.concat([first, duplicate, market.iloc[[10]]], ignore_index=True)
    reference.advance(appended)
    incremental.advance(appended)
    assert "input time ordering changed" in caplog.text
    _same(reference, incremental)
    assert encode(reference.ledgers()) == encode(incremental.ledgers())
    assert reference.n_decisions == incremental.n_decisions
    assert reference.n_decisions == 2


@pytest.mark.parametrize("revised_index", [4, 0], ids=["seventh_from_last", "earliest"])
def test_incremental_old_prefix_revision_rebuilds_all_ledgers_and_snapshot(tmp_path, revised_index):
    """A revised committed M1 row must rebuild its old aggregate bucket before trading."""
    from fx.backtest import Open
    from fx.shadow.execution import ForwardExecution, make_execution

    config, _ = _fixture(tmp_path)
    config.update(timeframe="M5", start=pd.Timestamp("2024-07-10T09:59:00Z"))

    class OldestBucketVolume:
        def on_bar(self, ctx):
            bars = ctx.bars("M5", 3)
            if len(bars) == 3 and bars.iloc[0]["volume"] > 20 and ctx.position is None:
                return Open("long", stop=float(bars.iloc[-1]["bid_close"]) - 0.01)

    market = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=16, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    market["volume"] = 1
    first = market.iloc[:11].copy().reset_index(drop=True)
    revised = first.copy()
    revised.loc[revised_index, "volume"] = 50
    revised = pd.concat([revised, market.iloc[11:]], ignore_index=True)
    full = ForwardExecution(copy.deepcopy(config), OldestBucketVolume())
    inc = make_execution({**config, "incremental_bars": True}, OldestBucketVolume())
    full.advance(first)
    inc.advance(first)
    assert full.pos is None and inc.pos is None
    full.advance(revised)
    inc.advance(revised)

    _same(full, inc)
    assert full.pos is not None and inc.pos is not None
    assert full.pos.entry_time == inc.pos.entry_time == pd.Timestamp("2024-07-10T10:15:00Z")


def test_due_clean_tail_revision_fallback_keeps_1005_fill_time(tmp_path, caplog):
    """The audited round-two fallback and ordinary rebuild fill on the same minute."""
    from fx.shadow.execution import ForwardExecution, make_execution

    config, strategy_class = _fixture(tmp_path)
    config.update(timeframe="M5", start=pd.Timestamp("2024-07-10T09:59:00Z"),
                  incremental_bars_audit_every=2)

    market = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=7, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    first = market.iloc[:5].copy().reset_index(drop=True)
    revised = first.copy()
    revised.loc[4, "volume"] += 1
    revised = pd.concat([revised, market.iloc[5:]], ignore_index=True)
    full = ForwardExecution(copy.deepcopy(config), strategy_class())
    inc = make_execution({**config, "incremental_bars": True}, strategy_class())
    full.advance(first)
    inc.advance(first)
    assert full.snapshot()["pending"] is not None and inc.snapshot()["pending"] is not None
    full.advance(revised)
    inc.advance(revised)
    assert "previous input tail changed" in caplog.text
    _same(full, inc)
    assert full.pos is not None and inc.pos is not None
    assert full.pos.entry_time == inc.pos.entry_time == pd.Timestamp("2024-07-10T10:05:00Z")


def test_first_round_fallback_audits_nonzero_warmup_cursor(tmp_path, caplog, monkeypatch):
    """A first-round full fallback audits correctly when the market includes warmup bars."""
    from fx.shadow.execution import make_execution
    from fx.shadow.incremental import IncrementalExecution

    config, strategy_class = _fixture(tmp_path)
    config.update(incremental_bars=True, incremental_bars_audit_every=2,
                  start=pd.Timestamp("2024-07-10T10:00:00Z"))
    market = make_m1(pd.date_range("2024-07-10T09:58:00Z", periods=4, freq="min"))
    market["time"] = market["time"].dt.as_unit("ns")
    market.index = [0, 2, 1, 3]  # Monotonic timestamps, malformed input index triggers fallback.
    audited_cursors = []
    original_audit = IncrementalExecution._audit

    def witness(self, *args, **kwargs):
        audited_cursors.append(self.cursor)
        return original_audit(self, *args, **kwargs)

    monkeypatch.setattr(IncrementalExecution, "_audit", witness)
    execution = make_execution(config, strategy_class())
    execution.advance(market)
    assert "input index ordering changed" in caplog.text
    assert audited_cursors == [2]
    assert execution.cursor > 0
    assert execution.n_decisions > 0


def test_due_audit_is_not_skipped_when_tail_revision_forces_rebuild(tmp_path, caplog, monkeypatch):
    """A round-two fallback is audited, latches error, and never commits its candidate."""
    import json
    from fx.backtest import CostModel, Sizing
    from fx.bridge.livestore import LiveStore
    from fx.data import config as data_config
    from fx.shadow.execution import IncrementalAuditError
    from fx.shadow.journal import encode
    from fx.shadow.runner import Pipeline, register

    strategy_dir = frozen_strategy(tmp_path)
    # The existing frozen Open action leaves an M5 pending order for the next round.
    sheet = strategy_dir / "規則單.md"
    sheet.write_text(sheet.read_text().replace("| 判定週期 | M1 |", "| 判定週期 | M5 |"))
    from fx.stratgen.sheet import sheet_sha256
    frozen_path = strategy_dir / "凍結.json"
    frozen = json.loads(frozen_path.read_text())
    frozen["current"]["sheet_sha256"] = sheet_sha256(sheet)
    frozen_path.write_text(json.dumps(frozen))
    journal = register(
        tmp_path / "pipeline", "fallback_audit", strategy_dir, "sim",
        symbols={"EURUSD": data_config.symbol("EURUSD")}, cost=CostModel(),
        sizing=Sizing("fixed", lots=0.1), initial_balance=10_000,
        warmup_days=0, simulated=True, now="2024-07-10T10:00:00Z",
    )
    live = LiveStore(tmp_path / "live")
    data = make_m1(pd.date_range("2024-07-10T10:00:00Z", periods=7, freq="min"))
    data["time"] = data["time"].dt.as_unit("ns")
    stream = data.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream.iloc[:5])
    pipeline = Pipeline(journal, live, incremental_bars=True, incremental_bars_audit_every=2)
    pipeline.tick(now="2024-07-10T10:10:00Z")
    before = journal.read_snapshot(limit=-1, replay=True)
    assert before["status"]["incremental_bars_audit_rounds"] == 1, before["status"]
    assert before["status"]["execution"]["pending"] is not None

    live.write("sim", "EURUSD", stream.iloc[5:7])
    original_candidate = Pipeline._candidate_advance

    def revise_and_corrupt(self, execution, combined):
        # Pipeline normally adopts only new bars. Inject the reported corrected committed row
        # into the candidate to exercise this fallback through the real tick/journal path.
        candidate = combined.copy()
        candidate.loc[4, "volume"] += 1
        execution.cursor += 1
        return original_candidate(self, execution, candidate)

    monkeypatch.setattr(Pipeline, "_candidate_advance", revise_and_corrupt)
    with pytest.raises(IncrementalAuditError, match="incremental_bars_audit_mismatch"):
        pipeline.tick(now="2024-07-10T10:12:00Z")
    assert "previous input tail changed" in caplog.text
    failed = journal.read_snapshot(limit=-1, replay=True)
    assert failed["status"]["state"] == "error"
    assert "incremental_bars_audit_mismatch" in failed["status"]["error"]
    assert failed["status"]["as_of"] == before["status"]["as_of"]
    assert failed["status"]["incremental_bars_audit_rounds"] == 1
    assert encode(failed["market"].to_dict("records")) == encode(before["market"].to_dict("records"))
    assert encode(failed["status"]["execution"]) == encode(before["status"]["execution"])
    for ledger in ("trades", "orders", "rejects"):
        assert encode(failed[ledger]) == encode(before[ledger])
    with pytest.raises(IncrementalAuditError, match="incremental_bars_audit_mismatch"):
        Pipeline(journal, live, incremental_bars=True, incremental_bars_audit_every=2)

