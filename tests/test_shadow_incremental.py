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
    t0 = time.perf_counter()
    for i in range(1, 201):
        reference.advance(all_market.iloc[:len(warm) + i])
    baseline_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    for i in range(1, 201):
        incremental.advance(all_market.iloc[:len(warm) + i])
    incremental_ms = (time.perf_counter() - t0) * 1000
    print(f"20d M1 + 200 rounds: default={baseline_ms:.1f}ms incremental={incremental_ms:.1f}ms "
          f"ratio={incremental_ms / baseline_ms:.3f}")
    assert incremental_ms / baseline_ms < 0.5
    _same(reference, incremental)

