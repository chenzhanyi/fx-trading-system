"""動態行情訂閱從實收的分鐘開始發布；正式歷史、其他來源和後來的回補不能改寫起點。"""
import json
import time
from argparse import Namespace
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.bridge import collection
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.master import cli
from fx.master.adapters import READER_CATCHUP, wrap
from fx.shadow.cli import _advance_served_master
from fx.shadow.runner import BrokerEmpty


FIRST = pd.Timestamp("2026-12-18T09:00Z")
MINUTE = pd.Timedelta(minutes=1)


def bars(symbol, minutes, *, received=None):
    spec = collection.CATALOG_SPECS[symbol]
    rows = []
    for i in minutes:
        at = FIRST + i * MINUTE
        base = 150.00 if spec["quote_currency"] == "JPY" else 0.65
        bid = round(base + i * spec["pip_size"], spec["digits"])
        ask = round(bid + spec["pip_size"], spec["digits"])
        row = {"time": at, "recv_time": received or at + pd.Timedelta(seconds=61),
               "digits": spec["digits"], "point": 10 ** -spec["digits"], "backfill": False}
        for side, price in (("bid", bid), ("ask", ask)):
            for field in ("open", "high", "low", "close"):
                row[f"{side}_{field}"] = price
        rows.append(row)
    return pd.DataFrame(rows)


@pytest.fixture
def market(tmp_path, monkeypatch):
    data = tmp_path / "data"
    master = tmp_path / "master"
    state = tmp_path / "state" / "status.json"
    raw = LiveStore(tmp_path / "live")
    settings = {"data_dir": str(data), "master": {"dir": str(master)}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)
    monkeypatch.setenv("FX_MASTER_DIR", str(master))
    live, empty = wrap(raw, BrokerEmpty(state), raw, config.symbols(), settings=settings)
    live.builder.clock = lambda: FIRST + 6 * MINUTE
    return data, raw, live, empty


@pytest.mark.parametrize("symbol", ["AUDUSD", "USDJPY"])
def test_shadow_automatically_publishes_new_collection_then_observes_disable(market, symbol):
    data, raw, live, empty = market
    original_sha = live.builder.policy_sha_for("EURUSD")
    assert not live.served("windows-office", symbol)

    collection.set_symbol(data, symbol, enabled=True)
    raw.write("unlisted-device", symbol, bars(symbol, [-30]))
    raw.write("windows-office", symbol, bars(symbol, [1, 2]))
    raw.write("windows-mt4", symbol, bars(symbol, [0, 1]))
    assert symbol in _advance_served_master(live)
    status = live.builder.read_status(symbol)
    assert not status["behind"]
    assert pd.Timestamp(status["collection_start"]) == FIRST
    assert pd.Timestamp(status["last_complete_bar"]) == FIRST + 2 * MINUTE
    assert pd.Timestamp(status["waiting"]["minute"]) == FIRST + 3 * MINUTE
    assert live.builder.read_status("EURUSD")["behind"]  # 原品種保留讀者四天上限。
    assert live.builder.policy_sha_for("EURUSD") == original_sha
    assert live.served("windows-office", symbol) and empty.ranges("windows-office", symbol) == []
    published = live.read("windows-office", symbol)
    assert list(published.time) == [FIRST + i * MINUTE for i in range(3)]
    assert list(published.source) == ["windows-mt4", "windows-office", "windows-office"]
    assert live.store.verify_chain(symbol)["rows"] == 3

    collection.set_symbol(data, symbol, enabled=False)
    assert symbol not in _advance_served_master(live)
    assert not live.served("windows-office", symbol) and empty.ranges("windows-office", symbol) is None
    assert live.store.verify_chain(symbol)["ok"]


def test_first_evidence_must_be_observed_and_closed_and_real_backlog_keeps_reader_limit(market):
    data, raw, live, _ = market
    symbol = "AUDUSD"
    collection.set_symbol(data, symbol, enabled=True)
    builder = live.builder
    raw.write("windows-mt4", "EURUSD", bars("EURUSD", [-50]))
    raw.write("windows-mt4", symbol, bars(symbol, [0], received=FIRST + 5 * MINUTE))
    raw.write("windows-office", symbol, bars(symbol, [1], received=FIRST + MINUTE))
    status = builder.advance(symbol, now=FIRST + MINUTE + pd.Timedelta(seconds=30), max_catchup=READER_CATCHUP)
    assert status["frontier"] is None and status["published_last_pass"] == 0
    assert not status["behind"] and "等待首次收到" in status["waiting"]["reason"]

    behind = builder.advance(symbol, now=FIRST + pd.Timedelta(days=7), max_catchup=READER_CATCHUP)
    assert behind["behind"] and pd.Timestamp(behind["collection_start"]) == FIRST
    assert not behind.get("waiting")
    assert live.store.frontier(symbol) is None


def test_late_older_rows_and_midstream_gap_keep_published_origin_on_restart_and_replay(market, capsys):
    data, raw, live, empty = market
    symbol = "AUDUSD"
    collection.set_symbol(data, symbol, enabled=True)
    raw.write("windows-mt4", symbol, bars(symbol, [0, 2]))
    first_pass = live.builder.advance(symbol, max_catchup=READER_CATCHUP)
    assert first_pass["published_last_pass"] == 1
    assert pd.Timestamp(first_pass["waiting"]["minute"]) == FIRST + MINUTE
    first_chain = live.store.frontier(symbol)[2]

    raw.write("windows-mt4", symbol, bars(symbol, [-1, 1], received=FIRST + 5 * MINUTE))
    args = dict(live_dir=str(raw.root), master_dir=str(live.store.root), state_file=str(empty.path),
                policy=None, symbol=[symbol])
    cli.command(Namespace(**args, master_action="build", now=(FIRST + 6 * MINUTE).isoformat(),
                          loop=False, poll_seconds=5))
    capsys.readouterr()
    rows = live.store.read(symbol, kinds=None)
    assert list(rows.time) == [FIRST + i * MINUTE for i in range(3)]
    assert rows.master_chain.iloc[0] == first_chain

    collection.set_symbol(data, symbol, enabled=False)
    cli.command(Namespace(**args, master_action="verify", replay=True))
    result = json.loads(capsys.readouterr().out)[symbol]
    assert result["chain"]["ok"] and result["chain"]["rows"] == 3
    assert result["replay"]["only_published"] == result["replay"]["only_replayed"] == 0
    assert all(d["count"] == 0 for d in result["replay"]["differences"].values())


def test_rejected_first_quote_keeps_its_minute_pending(market):
    data, raw, live, _ = market
    symbol = "AUDUSD"
    collection.set_symbol(data, symbol, enabled=True)
    records = bars(symbol, [0, 1])
    records.loc[0, "ask_close"] = records.loc[0, "bid_close"] - 0.01
    raw.write("windows-mt4", symbol, records)
    status = live.builder.advance(symbol, max_catchup=READER_CATCHUP)
    assert status["frontier"] is None and pd.Timestamp(status["collection_start"]) == FIRST
    assert pd.Timestamp(status["waiting"]["minute"]) == FIRST
    assert status["waiting"]["evidence"]["sources"]["windows-mt4"]["state"] == "rejected"


def test_master_loop_follows_new_subscriptions_and_stops_on_disable(market, monkeypatch, capsys):
    data, raw, live, empty = market
    symbol = "AUDUSD"
    raw.write("windows-mt4", symbol, bars(symbol, [0, 1]))

    class EndOfTestLoop(Exception):
        pass

    changes = iter((True, False))

    def between_passes(_seconds):
        enabled = next(changes, None)
        if enabled is None:
            raise EndOfTestLoop
        collection.set_symbol(data, symbol, enabled=enabled)
        if not enabled:
            raw.write("windows-mt4", symbol, bars(symbol, [2]))

    monkeypatch.setattr(cli, "time", SimpleNamespace(perf_counter=time.perf_counter, sleep=between_passes))
    args = Namespace(live_dir=str(raw.root), master_dir=str(live.store.root), state_file=str(empty.path),
                     policy=None, symbol=None, master_action="build", now=(FIRST + 6 * MINUTE).isoformat(),
                     loop=True, poll_seconds=5)
    with pytest.raises(EndOfTestLoop):
        cli.command(args)
    assert capsys.readouterr().out.count("AUDUSD 前沿") == 1
    assert live.store.verify_chain(symbol)["rows"] == 2


def test_edge_snapshot_takes_priority_and_unreadable_change_keeps_last_valid_policy(market):
    data, _, live, empty = market
    collection.set_symbol(data, "AUDUSD", enabled=True)
    assert live.served("windows-office", "AUDUSD")
    edge = empty.path.parent / "live_collection.json"
    collection.set_symbol(data, "USDJPY", enabled=True, path=edge)
    assert live.served("windows-office", "USDJPY") and not live.served("windows-office", "AUDUSD")

    edge.write_text("{", encoding="utf-8")
    assert live.served("windows-office", "USDJPY")
    edge.unlink()
    assert live.served("windows-office", "AUDUSD") and not live.served("windows-office", "USDJPY")
