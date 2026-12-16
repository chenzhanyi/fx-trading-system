"""Forward-only settlement, outage recovery and agreement with the shared backtest."""
import json
import sys
from argparse import Namespace
from pathlib import Path

import pandas as pd
import pytest

from fx.backtest import CostModel, Open, Sizing, run_backtest
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.shadow.execution import ForwardExecution
from fx.shadow import cli
from fx.shadow.journal import encode
from fx.shadow.runner import Pipeline, _prefix, _source_digits, load_closures, reconcile, register
from fx.stratgen.sheet import file_sha256, sheet_sha256

from conftest import SYNTH_SEGMENTS
from test_bt_fills import m1


def frozen_strategy(root: Path, symbol="EURUSD"):
    strategy = root / "shadow_fixture"
    strategy.mkdir()
    sheet = strategy / "規則單.md"
    sheet.write_text("# Shadow fixture\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n"
                     f"| 品種 | {symbol} |\n| 判定週期 | M1 |\n")
    code = strategy / "strategy.py"
    code.write_text("""from fx.backtest import Open, Close
DEFAULTS = {}
class Strategy:
    def __init__(self):
        self.decisions = 0

    def on_bar(self, ctx):
        self.decisions += 1
        if self.decisions == 1:
            return Open("long", stop=1.09)
        if self.decisions == 2:
            return Close("partial", fraction=0.5)
        if self.decisions == 3:
            return Close("flat")
        if self.decisions == 4 and len(ctx.closed_trades) == 1:
            return Open("short", stop=1.11)
""")
    (strategy / "凍結.json").write_text(json.dumps({"current": {
        "version": 1, "frozen_at": "2024-07-10T09:59:00Z",
        "sheet_sha256": sheet_sha256(sheet), "code_sha256": file_sha256(code),
    }}))
    return strategy


def test_shadow_gap_recovery_replay_and_backtest_parity(tmp_path):
    from fx.strategies.loader import load_class

    strategy = frozen_strategy(tmp_path)
    start = pd.Timestamp("2024-07-10T10:02:00Z")
    source = "sim"
    spec = config.symbol("EURUSD")
    live = LiveStore(tmp_path / "live")
    root = tmp_path / "shadow"
    data = m1(n=9, start="2024-07-10T10:00:00", over={5: (1.101, 1.101, 1.101, 1.101)})
    stream = data.rename(columns={"volume": "ticks"}).assign(backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    a, b = [register(root, name, strategy, source, symbols={"EURUSD": spec}, cost=CostModel(),
                     sizing=Sizing("fixed", lots=lots), initial_balance=10000, warmup_days=1, now=start,
                     simulated=True) for name, lots in (("a", 0.1), ("b", 0.2))]
    first, second = Pipeline(a, live), Pipeline(b, live)
    live.write(source, "EURUSD", stream.iloc[[0, 1, 2, 3, 4, 6, 7, 8]])
    first.tick(now="2024-07-10T10:07:00Z")
    gap = a.read_snapshot()
    assert gap["status"]["gap"] == "2024-07-10T10:05:00+00:00"
    assert gap["status"]["warmup_bars"] == 2
    assert gap["status"]["execution"]["position"]["lots"] == 0.05
    assert gap["status"]["execution"]["pending"]["kind"] == "close"
    assert gap["trades"] == []

    # Reopen with a fresh strategy instance. A late revision to an already consumed bar
    # must not change the fill, while the missing bar is admitted on receipt.
    first = Pipeline(a, live)
    correction = stream.iloc[[3]].assign(recv_time=pd.Timestamp("2024-07-10T10:09:00Z"))
    for side in ("bid", "ask"):
        for field in ("open", "high", "low", "close"):
            correction[f"{side}_{field}"] += 0.001
    live.write(source, "EURUSD", correction)
    live.write(source, "EURUSD", stream.iloc[[5]].assign(backfill=True))
    first.tick(now="2024-07-10T10:09:00Z")
    second.tick(now="2024-07-10T10:09:00Z")
    processed = a.read_snapshot()
    first.tick(now="2024-07-10T10:09:00Z")
    assert processed["status"]["state"] == "current" and a.read_snapshot() == processed
    recorded = a.read_snapshot(limit=-1, replay=True)
    actual = recorded["status"]["execution"]
    assert recorded["status"]["backfilled"] == 1 and recorded["status"]["m1_bars"] == 7
    assert actual["position"]["direction"] == "short"  # The final position remains open.
    assert len(recorded["trades"]) == 1
    assert b.read_snapshot()["trades"][0]["lots"] == 0.2
    assert b.read_snapshot()["trades"][0]["entry_price"] > recorded["trades"][0]["entry_price"]
    assert recorded["trades"][0]["entry_price"] == 1.1002
    backtest = run_backtest(recorded["market"], load_class(strategy)(), symbol="EURUSD", spec=spec,
                            timeframe="M1", start=start, segments=SYNTH_SEGMENTS)
    assert encode(backtest.trades[:-1]) == encode(recorded["trades"])
    assert encode(backtest.final_state["position"]) == encode(actual["position"])
    assert reconcile(a)["passed"] is True
    assert reconcile(b)["passed"] is True


def test_remote_worker_replays_and_falls_back_without_duplicate_fills(tmp_path, monkeypatch):
    from fx.shadow import runner

    class LocalWorker:
        id = "test-worker"

        def worker_command(self):
            return [sys.executable, "-u", "-m", "fx.shadow.worker"]

    strategy = frozen_strategy(tmp_path)
    start = pd.Timestamp("2024-07-10T10:02:00Z")
    live = LiveStore(tmp_path / "live")
    journal = register(tmp_path / "shadow", "remote", strategy, "sim", symbols={"EURUSD": config.symbol("EURUSD")},
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=1, now=start, simulated=True)
    data = m1(n=9, start="2024-07-10T10:00:00")
    stream = data.rename(columns={"volume": "ticks"}).assign(backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream)
    local_execution = runner._new_execution

    def local_forbidden(*args):
        pytest.fail("Remote execution also ran on the Mac")

    remote = Pipeline(journal, live, host=LocalWorker())
    try:
        monkeypatch.setattr(runner, "_new_execution", local_forbidden)
        remote.tick(now="2024-07-10T10:05:00Z")
        assert journal.info()[1]["executor"] == "test-worker"
        assert remote.execution is None
        remote.close()
        remote = Pipeline(journal, live, host=LocalWorker())
        remote.tick(now="2024-07-10T10:07:00Z")
        assert journal.info()[1]["executor"] == "test-worker"
        remote.remote.process.kill()
        remote.remote.process.wait()
        monkeypatch.setattr(runner, "_new_execution", local_execution)
        remote.tick(now="2024-07-10T10:09:00Z")
        assert journal.info()[1]["executor"] == "mac"
        assert reconcile(journal)["passed"]
        assert len(journal.read_snapshot(replay=True)["market"]) == 9
    finally:
        remote.close()


def test_source_specific_digits_are_copied_and_validated():
    specs = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}
    effective = _source_digits(specs, "fxcm-usddemo02", {"fxcm-usddemo02": {"XAUUSD": 2}})
    assert effective["XAUUSD"]["digits"] == 2
    assert effective["EURUSD"]["digits"] == 5
    assert specs["XAUUSD"]["digits"] == 3
    assert _source_digits(specs, "other-source", {"fxcm-usddemo02": {"XAUUSD": 2}})["XAUUSD"]["digits"] == 3
    for invalid in ([], {"fxcm-usddemo02": []}, {"fxcm-usddemo02": {"XAUUSD": 9}},
                    {"fxcm-usddemo02": {"XAUUSD": True}}, {"fxcm-usddemo02": {"NOPE": 2}}):
        with pytest.raises(ValueError, match="shadow.source_digits"):
            _source_digits(specs, "fxcm-usddemo02", invalid)


def test_shadow_registration_persists_source_specific_non_eurusd_precision(tmp_path):
    specs = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}
    strategy = frozen_strategy(tmp_path, "XAUUSD")
    kwargs = dict(symbols=specs, cost=CostModel(), sizing=Sizing("fixed", lots=0.1),
                  initial_balance=10000, warmup_days=0, simulated=True, now="2026-11-12T20:00:00Z")
    overridden = register(tmp_path / "shadow", "gold", strategy, "fxcm-usddemo02",
                          source_digits={"fxcm-usddemo02": {"XAUUSD": 2}}, **kwargs)
    untouched = register(tmp_path / "shadow", "gold-default", strategy, "other-source", **kwargs)
    assert overridden.info()[0]["spec"]["digits"] == 2
    assert untouched.info()[0]["spec"]["digits"] == 3
    assert specs["XAUUSD"]["digits"] == 3


def test_shadow_add_cli_passes_source_digits_to_registration(tmp_path, monkeypatch, capsys):
    strategy = frozen_strategy(tmp_path, "XAUUSD")
    from fx.strategies import loader

    monkeypatch.setattr(loader, "STRATEGIES_DIR", tmp_path)
    settings = {"backtest": {"sizing": "fixed", "lots": 0.1, "risk_pct": 1.0,
                             "initial_balance": 10000, "warmup_days": 0, "cost_model": "data",
                             "spread_pips": None, "slippage_pips": 0.0},
                "shadow": {"directory": str(tmp_path / "shadow"),
                           "source_digits": {"fxcm-usddemo02": {"XAUUSD": 2}}}}
    settings["runs_dir"] = str(tmp_path / "runs")  # CLI manual and automatic registration share a work lease.
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(cli, "journal_root", lambda _settings: tmp_path / "shadow")
    args = Namespace(shadow_action="add", name="gold-cli", strategy=strategy.name, source="fxcm-usddemo02",
                     simulated=False, balance=None, slippage=None, warmup_days=None, lots=None, risk=None)
    cli.command(args)
    from fx.shadow.runner import journal_for
    assert journal_for(tmp_path / "shadow", "gold-cli").info()[0]["spec"]["digits"] == 2
    assert "gold-cli 已啟用" in capsys.readouterr().out


def test_new_symbol_alias_flows_from_receiver_to_shadow_replay(tmp_path):
    start = pd.Timestamp("2024-07-10T10:00:00Z")
    source = "broker-demo01"
    specs = {"GBPUSD": config.symbol("EURUSD")}
    now = start + pd.Timedelta(minutes=2)
    receiver = Receiver(BridgeConfig(symbol_map={"GBPUSD.m": "GBPUSD"}, history_check=False), specs,
                        tmp_path / "live", tmp_path / "bridge-state.json", now=lambda: now.timestamp())
    ts = int(start.timestamp())
    point = 1e-5
    packet = {"proto": 1, "ea": "1.0", "source": {"server": "Broker-Demo01", "company": "Broker Ltd"},
              "times": {"server": int(now.timestamp()) + 7200, "gmt": int(now.timestamp()),
                        "local": int(now.timestamp())},
              "sym": "GBPUSD.m", "digits": 5, "point": point, "spread_now": 2,
              "range": {"from": ts + 7200, "to": ts + 7200},
              "bars": [{"t": ts + 7200, "o": 1.25000, "h": 1.25020, "l": 1.24990, "c": 1.25010,
                        "v": 12, "bf": 0, "off": 7200,
                        "sp": {"c": 2, "max": 3, "avg": 2.0, "n": 60}}]}
    status, result = receiver.handle("/bridge/v1/bars", json.dumps(packet).encode())
    assert status == 200 and result["added"] == 1
    stored = LiveStore(tmp_path / "live").read(source, "GBPUSD")
    assert len(stored) == 1 and stored.iloc[0]["digits"] == 5

    strategy = frozen_strategy(tmp_path, "GBPUSD")
    journal = register(tmp_path / "shadow", "gbp-alias", strategy, source, symbols=specs,
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, simulated=True, now=start)
    pipeline = Pipeline(journal, LiveStore(tmp_path / "live"))
    pipeline.tick(now=start + pd.Timedelta(minutes=1))
    snapshot = journal.read_snapshot(limit=-1, replay=True)
    assert len(snapshot["market"]) == 1 and snapshot["market"].iloc[0]["source"] == source
    assert reconcile(journal)["passed"] is True


def test_shadow_m5_waits_for_close_and_crosses_scheduled_weekend():
    start = pd.Timestamp("2024-07-12T20:55:00Z")
    spec = config.symbol("EURUSD")
    friday = m1(n=5, start=start.isoformat())
    sunday = m1(n=2, start="2024-07-14T21:00:00Z")
    market = pd.concat([friday, sunday], ignore_index=True)
    market["time"] = market["time"].dt.as_unit("ns")
    accepted, gap = _prefix(market, start, spec["session"])
    assert gap is None and len(accepted) == len(market)

    class EnterAtClose:
        def on_bar(self, ctx):
            assert ctx.bars("M5", 1).iloc[-1]["close_time"] == ctx.now
            return Open("long", stop=1.09)

    settings = {"symbol": "EURUSD", "spec": spec, "timeframe": "M5", "start": start,
                "cost": {}, "sizing": {}, "initial_balance": 10000}
    forward = ForwardExecution(settings, EnterAtClose())
    forward.advance(accepted.iloc[:4])
    assert forward.snapshot()["n_decisions"] == 0
    forward.advance(accepted.iloc[:5])
    assert forward.snapshot()["pending"]["kind"] == "open"
    forward.advance(accepted)
    assert forward.snapshot()["position"]["entry_time"] == sunday.iloc[0]["time"]


def test_shadow_closure_stale_gap_and_recovery(tmp_path):
    strategy = frozen_strategy(tmp_path)
    live = LiveStore(tmp_path / "live")
    journal = register(tmp_path / "shadow", "scheduled", strategy, "sim", symbols=config.symbols(),
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=0, simulated=True, now="2024-07-10T10:00:00Z")
    entry = {"source": "sim", "symbol": "EURUSD", "start": "2024-07-10T06:02:00-04:00",
             "end": "2024-07-10T10:10:00Z"}
    closures = load_closures([entry])
    pipeline = Pipeline(journal, live, closures=closures)
    other = Pipeline(journal, live, closures=load_closures([{**entry, "source": "other"}]))
    assert not other.closures
    data = m1(n=12, start="2024-07-10T10:00:00Z")
    stream = data.rename(columns={"volume": "ticks"}).assign(backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    live.write("sim", "EURUSD", stream.iloc[:2])
    pipeline.tick(now="2024-07-10T10:09:00Z")
    assert journal.info()[1]["state"] == "closed"
    pipeline.tick(now="2024-07-10T10:13:59Z")
    assert journal.info()[1]["state"] == "current"
    pipeline.tick(now="2024-07-10T10:14:00Z")
    status = journal.info()[1]
    assert status["state"] == "stale" and status["stale_since"] == "2024-07-10T10:10:00+00:00"
    live.write("sim", "EURUSD", stream.iloc[[11]])
    pipeline = Pipeline(journal, live, closures=closures)
    pipeline.tick(now="2024-07-10T10:14:00Z")
    status = journal.info()[1]
    assert status["state"] == "gap" and status["gap"] == "2024-07-10T10:10:00+00:00"
    assert "stale_since" not in status
    live.write("sim", "EURUSD", stream.iloc[[10]].assign(backfill=True))
    pipeline.tick(now="2024-07-10T10:14:00Z")
    status = journal.info()[1]
    assert status["state"] == "current" and status["gap"] is None
    assert status["m1_bars"] == 4 and status["backfilled"] == 1
    assert reconcile(journal)["passed"] is True


@pytest.mark.parametrize("start", [None, "2024-07-10T10:00:00", "2024-07-10T10:00:01Z", "2024-07-10T11:00:00Z"])
def test_shadow_rejects_invalid_closure_times(start):
    with pytest.raises(ValueError, match=r"shadow\.closures 第 1 項"):
        load_closures([{"source": "sim", "symbol": "EURUSD", "start": start, "end": "2024-07-10T11:00:00Z"}])
