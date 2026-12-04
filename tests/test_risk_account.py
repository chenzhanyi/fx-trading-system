"""Source adapter contract tests for portfolio risk observations."""
from __future__ import annotations

import json
import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from argparse import Namespace
from pathlib import Path

import pandas as pd
import pytest

from fx.shadow.journal import Journal, encode
from fx.risk.source import read_pipeline
from fx.risk.config import Config
from fx.risk.rules import Holding, Intent, Market, RiskState, decide
from fx.risk.account import Account


def _journal(path):
    journal = Journal(path)
    cfg = {
        "id": "paper", "symbol": "EURUSD", "timeframe": "M5", "start": "2026-11-25T00:00:00Z",
        "warmup_days": 2, "initial_balance": 10000.0,
        "sizing": {"mode": "risk", "lots": 0.1, "risk_pct": 1.0},
        "spec": {"pip_size": 0.0001, "contract_size": 100000, "min_lot": 0.01,
                 "lot_step": 0.01, "quote_currency": "USD"},
    }
    journal.create(cfg, b"")
    with journal.connect(write=True) as db:
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode({
            "state": "running", "as_of": "2026-11-26T00:07:00Z", "execution": {
                "balance": 10000.0, "position": None, "order": None, "pending": None,
            }}),))
        for minute in range(5):
            stamp = pd.Timestamp("2026-11-26T00:00:00Z") + pd.Timedelta(minutes=minute)
            bar = {"time": stamp.isoformat(), "recv_time": (stamp + pd.Timedelta(seconds=2)).isoformat(),
                   "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1,
                   "bid_close": 1.1, "ask_close": 1.1001,
                   "source": "test", "backfill": False, "reliable": True}
            db.execute("INSERT INTO bars VALUES (?,?)", (stamp.value, encode(bar)))
        trade = {
            "trade_id": 7, "symbol": "EURUSD", "direction": "long", "signal_time": "2026-11-26T00:00:00Z",
            "entry_time": "2026-11-26T00:01:00Z", "entry_price": 1.1, "lots": 0.15,
            "initial_stop": 1.099, "initial_target": 1.102, "stop": 1.099,
            "exit_time": "2026-11-26T00:04:00Z", "exit_price": 1.101,
            "exit_reason": "signal_close", "exit_signal_time": "2026-11-26T00:03:00Z",
            "pnl_usd": 13.0, "balance_after": 10013.0, "exit_lots": 0.1,
            "partial_exits": [{"time": "2026-11-26T00:02:00Z", "signal_time": "2026-11-26T00:01:00Z",
                                "lots": 0.05, "lots_after": 0.1, "price": 1.1005, "pnl_usd": 2.5}],
            "modifications": [{"time": "2026-11-26T00:03:00Z", "signal_time": "2026-11-26T00:02:00Z",
                               "field": "stop", "old": 1.099, "new": 1.1}],
        }
        order = {"order_id": 2, "kind": "limit", "direction": "short", "price": 1.102,
                 "stop": 1.103, "target": 1.1, "size_factor": 1.0,
                 "signal_time": "2026-11-25T23:59:00Z", "placed_time": "2026-11-26T00:00:00Z",
                 "expire_at": None, "expire_bars": 5, "status": "cancelled",
                 "end_time": "2026-11-26T00:03:00Z", "end_signal_time": "2026-11-26T00:02:00Z",
                 "note": "cancel", "trade_id": None}
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade),))
        db.execute("INSERT INTO ledger VALUES('orders',0,?)", (encode(order),))
        db.execute("INSERT INTO ledger VALUES('rejects',0,?)", (encode({
            "signal_time": "2026-11-26T00:02:00Z", "bar_time": "2026-11-26T00:03:00Z",
            "kind": "open", "direction": "long", "reason": "fixture evidence"}),))
        db.execute("INSERT INTO skips VALUES(?,?,?)", (pd.Timestamp("2026-11-26T00:05:00Z").value,
                    pd.Timestamp("2026-11-26T00:06:00Z").value,
                    encode({"start": "2026-11-26T00:05:00Z", "end": "2026-11-26T00:06:00Z",
                            "reason": "source_empty"})))
    return journal


def _link_order_fill(journal):
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade["entry_order"] = {"order_id": 2, "kind": "limit", "price": 1.102,
                                "signal_time": "2026-11-25T23:59:00Z",
                                "placed_time": "2026-11-26T00:00:00Z"}
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
        order = json.loads(db.execute("SELECT row FROM ledger WHERE kind='orders' AND seq=0").fetchone()[0])
        order.update(status="filled", end_time="2026-11-26T00:01:00Z", trade_id=7)
        db.execute("UPDATE ledger SET row=? WHERE kind='orders' AND seq=0", (encode(order),))


def _open_journal(path, channel, symbol, direction, price, stop, lots, contract, pip):
    journal = _journal(path)
    with journal.connect(write=True) as db:
        config = json.loads(db.execute("SELECT config FROM pipeline WHERE id=1").fetchone()[0])
        config["id"], config["symbol"] = channel, symbol
        config["spec"] = {"pip_size": pip, "contract_size": contract, "min_lot": 0.01,
                          "lot_step": 0.01, "quote_currency": "USD"}
        db.execute("UPDATE pipeline SET config=? WHERE id=1", (encode(config),))
        for time, raw in db.execute("SELECT time,row FROM bars").fetchall():
            bar = json.loads(raw)
            bar.update(open=price, high=price + pip, low=price - pip, close=price,
                       bid_close=price, ask_close=price + pip)
            db.execute("UPDATE bars SET row=? WHERE time=?", (encode(bar), time))
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row.update(symbol=symbol, direction=direction, entry_price=price, lots=lots,
                   initial_stop=stop, initial_target=None, stop=stop, target=None,
                   partial_exits=[], modifications=[])
        for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "exit_lots",
                      "pnl_usd", "balance_after"):
            row.pop(field, None)
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
        db.execute("DELETE FROM ledger WHERE kind IN ('orders','rejects')")
    return journal


def _append_bar_and_advance(journal, time, *, confirmed_through=None):
    stamp = pd.Timestamp(time)
    with journal.connect(write=True) as db:
        row = {"time": stamp.isoformat(), "recv_time": (stamp + pd.Timedelta(seconds=2)).isoformat(),
               "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1,
               "bid_close": 1.1, "ask_close": 1.1001, "source": "test",
               "backfill": False, "reliable": True}
        db.execute("INSERT INTO bars VALUES (?,?)", (stamp.value, encode(row)))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = (pd.Timestamp(confirmed_through) if confirmed_through is not None
                            else stamp + pd.Timedelta(minutes=1)).isoformat()
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))


def _set_pipeline_as_of(journal, time):
    with journal.connect(write=True) as db:
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = time
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))


def _run_gap_event_case(root, kind, pipeline_count, backlog_minutes, deferred):
    target = _open_journal(root / "target", "target", "EURUSD", "long", 1.1, 1.09,
                           0.05, 100000, 0.0001)
    with target.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind IN ('trades','orders','rejects')")
    journals = [target]
    for index in range(1, pipeline_count - 1):
        dummy = _open_journal(root / f"dummy-{index}", f"dummy-{index}", "EURUSD", "short",
                              1.1, 1.11, 0.05, 100000, 0.0001)
        with dummy.connect(write=True) as db:
            db.execute("DELETE FROM ledger WHERE kind IN ('trades','orders','rejects')")
        journals.append(dummy)
    waiter = _open_journal(root / "waiter", "waiter", "EURUSD", "short", 1.1, 1.11,
                           0.05, 100000, 0.0001)
    with waiter.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind IN ('trades','orders','rejects')")
    journals.append(waiter)
    for journal in journals:
        with journal.connect(write=True) as db:
            db.execute("DELETE FROM skips")
    order = {"order_id": 2, "kind": "limit", "direction": "short", "price": 1.102,
             "stop": 1.103, "target": 1.1, "size_factor": 1.0,
             "signal_time": "2026-11-26T00:01:00Z", "placed_time": "2026-11-26T00:01:00Z",
             "expire_at": None, "expire_bars": 5, "status": None, "trade_id": None}
    def stage(journal, minute, *, position_marker=False, order_marker=False, terminal=False):
        with journal.connect(write=True) as db:
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            execution = status.setdefault("execution", {})
            if position_marker:
                execution["position"] = {"trade_id": 7, "symbol": "EURUSD", "direction": "long",
                                         "entry_time": "2026-11-26T00:01:00Z", "entry_price": 1.1,
                                         "lots": 0.05, "initial_stop": 1.09, "stop": 1.09}
            if order_marker:
                execution["order"] = dict(order)
            if terminal and kind == "exit":
                execution["position"] = None
            if terminal and kind == "order_release":
                execution["order"] = None
            status["as_of"] = f"2026-11-26T00:{minute:02d}:00Z"
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_positions": 4,
                            "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "max_usd_notional_x": 100, "stale_minutes": 60,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0}})
    for journal in journals:
        _set_pipeline_as_of(journal, "2026-11-26T00:01:00Z")
    account = Account(cfg, root / "account.sqlite3", journals)
    initial = account.advance(now="2026-11-26T00:01:00Z")

    # The target's open position or order first exists at the 00:02 close.
    if kind == "order_release":
        stage(target, 2, order_marker=True)
    else:
        stage(target, 2, position_marker=True)
    for journal in journals:
        if journal is waiter and deferred:
            continue
        _set_pipeline_as_of(journal, "2026-11-26T00:02:00Z")
    placed = account.advance(now="2026-11-26T00:02:00Z")
    if deferred:
        assert not any(row[2] in ("trade:7:entry", "order:2:place") for row in placed["decisions"])
        assert placed["state"]["positions"] == initial["state"]["positions"]
        assert placed["state"]["orders"] == initial["state"]["orders"]
        assert placed["state"]["equity"] == initial["state"]["equity"]
        assert placed["fills"] == initial["fills"]
        assert placed["reservations"] == initial["reservations"]
    elif kind == "order_release":
        assert any(row[2] == "order:2:place" and row[5] == "accepted" for row in placed["decisions"])
        assert placed["state"]["orders"]
    else:
        assert len(placed["state"]["positions"]) == 1

    # Reveal the dependent event at 00:03 and append a new source sequence.
    stamp = "2026-11-26T00:02:00Z"
    with target.connect(write=True) as db:
        if kind == "modify":
            trade = {"trade_id": 7, "symbol": "EURUSD", "direction": "long", "entry_time": "2026-11-26T00:01:00Z",
                     "signal_time": "2026-11-26T00:01:00Z", "entry_price": 1.1, "lots": 0.05,
                     "initial_stop": 1.09, "stop": 1.09,
                     "modifications": [{"time": stamp, "signal_time": stamp, "field": "stop", "old": 1.09, "new": 1.095}]}
            db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade),))
        elif kind == "partial":
            trade = {"trade_id": 7, "symbol": "EURUSD", "direction": "long", "entry_time": "2026-11-26T00:01:00Z",
                     "signal_time": "2026-11-26T00:01:00Z", "entry_price": 1.1, "lots": 0.05,
                     "initial_stop": 1.09, "stop": 1.09,
                     "partial_exits": [{"time": stamp, "signal_time": stamp, "lots": 0.01,
                                        "lots_after": 0.04, "price": 1.1, "pnl_usd": 0.0}]}
            db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade),))
        elif kind == "exit":
            trade = {"trade_id": 7, "symbol": "EURUSD", "direction": "long", "entry_time": "2026-11-26T00:01:00Z",
                     "signal_time": "2026-11-26T00:01:00Z", "entry_price": 1.1, "lots": 0.05,
                     "initial_stop": 1.09, "stop": 1.09, "exit_time": stamp, "exit_signal_time": stamp,
                     "exit_price": 1.1, "exit_reason": "signal_close", "exit_lots": 0.05, "pnl_usd": 0.0}
            db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade),))
        elif kind == "order_release":
            terminal_order = dict(order, status="cancelled", end_time=stamp,
                                  end_signal_time=stamp, note="test terminal")
            db.execute("INSERT INTO ledger VALUES('orders',0,?)", (encode(terminal_order),))
    stage(target, 3, terminal=True)

    dependent_id = {"modify": "trade:7:modify:1", "partial": "trade:7:partial:1",
                    "exit": "trade:7:exit", "order_release": "order:2:release"}[kind]
    wait_until = 5 if backlog_minutes == 3 else 3
    for minute in range(3, wait_until + 1):
        for journal in journals:
            if journal is waiter and deferred and minute < wait_until:
                continue
            _set_pipeline_as_of(journal, f"2026-11-26T00:{minute:02d}:00Z")
        if deferred and minute == wait_until == 3:
            _set_pipeline_as_of(waiter, "2026-11-26T00:02:00Z")
            current = account.advance(now=f"2026-11-26T00:{minute:02d}:00Z")
            assert not any(row[2] == dependent_id for row in current["decisions"])
            assert current["state"]["positions"] == placed["state"]["positions"]
            assert current["state"]["orders"] == placed["state"]["orders"]
            assert current["state"]["equity"] == placed["state"]["equity"]
            assert current["fills"] == placed["fills"]
            assert current["reservations"] == placed["reservations"]
            _set_pipeline_as_of(waiter, "2026-11-26T00:03:00Z")
            account.advance(now=f"2026-11-26T00:{minute:02d}:00Z")
        else:
            current = account.advance(now=f"2026-11-26T00:{minute:02d}:00Z")
            if deferred and minute < wait_until:
                assert not any(row[2] == dependent_id for row in current["decisions"])
                assert current["state"]["positions"] == placed["state"]["positions"]
                assert current["state"]["orders"] == placed["state"]["orders"]
                assert current["state"]["equity"] == placed["state"]["equity"]
                assert current["fills"] == placed["fills"]
                assert current["reservations"] == placed["reservations"]
    snapshot = account.status()
    assert any(row[2] == dependent_id and row[5] == "accepted" for row in snapshot["decisions"]), snapshot
    if kind == "modify":
        assert snapshot["state"]["positions"]["target:7"]["stop"] == pytest.approx(1.095)
    elif kind == "partial":
        assert snapshot["state"]["positions"]["target:7"]["lots"] == pytest.approx(0.04)
    elif kind == "exit":
        assert not snapshot["state"]["positions"]
    else:
        assert not snapshot["state"]["orders"]
    with sqlite3.connect(root / "account.sqlite3") as db:
        decisions = db.execute("SELECT channel,signal_id,pre_risk,post_risk,first_reason,reasons,phase "
                               "FROM decisions ORDER BY event_ns,channel,signal_id").fetchall()
        reservations = [(channel, signal_id, state, json.loads(payload)) for channel, signal_id, state, payload
                        in db.execute("SELECT channel,signal_id,state,payload FROM reservations ORDER BY channel,signal_id")]
        reservations = [(channel, signal_id, state,
                         {key: value for key, value in payload.items() if key != "decision_ns"})
                        for channel, signal_id, state, payload in reservations]
        fills = [(channel, trade_id, kind_name, event_ns) for channel, trade_id, kind_name, event_ns
                 in db.execute("SELECT channel,trade_id,kind,event_ns FROM fills ORDER BY event_ns,channel,trade_id,kind")]
    return {"decisions": decisions, "reservations": reservations, "fills": fills,
            "positions": snapshot["state"]["positions"], "orders": snapshot["state"]["orders"],
            "equity": snapshot["state"]["equity"]}


@pytest.mark.parametrize("kind", ["modify", "partial", "exit", "order_release"])
@pytest.mark.parametrize("backlog_minutes", [1, 3], ids=["short-gap", "long-gap"])
@pytest.mark.parametrize("pipeline_count", [2, 4], ids=["two-pipelines", "four-pipelines"])
def test_same_event_results_match_across_backlog_and_pipeline_count(tmp_path, kind, backlog_minutes,
                                                                    pipeline_count):
    sync = _run_gap_event_case(tmp_path / "sync", kind, pipeline_count, backlog_minutes, False)
    deferred = _run_gap_event_case(tmp_path / "deferred", kind, pipeline_count, backlog_minutes, True)
    assert deferred == sync


def test_source_reads_seq_zero_and_normalizes_events(tmp_path):
    journal = _journal(tmp_path / "paper")
    obs = read_pipeline(journal)
    assert obs["id"] == "paper"
    assert obs["cursor"] == {"trades": 0, "orders": 0, "rejects": 0,
                              "bars": pd.Timestamp("2026-11-26T00:04:00Z").value,
                              "skips": pd.Timestamp("2026-11-26T00:05:00Z").value}
    signals = {s["id"]: s for s in obs["signals"]}
    assert signals["trade:7:entry"]["event_ns"] == pd.Timestamp("2026-11-26T00:02:00Z").value
    assert signals["trade:7:partial:1"]["lots_after"] == 0.1
    assert signals["trade:7:exit"]["pnl_usd"] == 10.5
    assert signals["trade:7:exit"]["lots"] == 0.1
    assert signals["trade:7:modify:1"]["new"] == 1.1
    assert signals["order:2:place"]["lots"] is not None
    assert signals["order:2:release"]["event_ns"] == pd.Timestamp("2026-11-26T00:04:00Z").value
    assert signals["reject:0"]["kind"] == "reject_evidence"
    assert obs["bars"][-1]["close_ns"] == pd.Timestamp("2026-11-26T00:05:00Z").value
    assert obs["skips"][0]["reason"] == "source_empty"


def test_source_cursor_is_incremental_and_includes_appended_sequence(tmp_path):
    journal = _journal(tmp_path / "paper")
    first = read_pipeline(journal)
    with journal.connect(write=True) as db:
        db.execute("INSERT INTO ledger VALUES('rejects',1,?)", (encode({
            "signal_time": "2026-11-26T00:05:00Z", "bar_time": "2026-11-26T00:05:00Z",
            "kind": "close", "direction": None, "reason": "later evidence"}),))
    second = read_pipeline(journal, first["cursor"])
    assert [s["id"] for s in second["signals"]] == ["reject:1"]
    assert second["cursor"]["rejects"] == 1
    assert second["bars"] == []


def test_expired_order_releases_at_its_own_aligned_timestamp(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        order = json.loads(db.execute("SELECT row FROM ledger WHERE kind='orders' AND seq=0").fetchone()[0])
        order.update(status="expired", end_time="2026-11-26T00:03:00Z", expire_at="2026-11-26T00:03:00Z")
        db.execute("UPDATE ledger SET row=? WHERE kind='orders' AND seq=0", (encode(order),))
    obs = read_pipeline(journal)
    release = next(s for s in obs["signals"] if s["kind"] == "order_release")
    assert release["event_ns"] == pd.Timestamp("2026-11-26T00:03:00Z").value
    assert release["reason"] == "expired"


@pytest.mark.parametrize(("terminal", "end_time"), [("expired", "2026-11-26T00:06:00Z"),
                                                       ("cancelled", "2026-11-26T00:05:00Z")])
def test_terminal_order_releases_account_reservation_and_position_slot(tmp_path, terminal, end_time):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        order = json.loads(db.execute("SELECT row FROM ledger WHERE kind='orders' AND seq=0").fetchone()[0])
        order.pop("end_time", None)
        order.pop("end_signal_time", None)
        order.pop("note", None)
        order["status"] = None
        db.execute("UPDATE ledger SET row=? WHERE kind='orders' AND seq=0", (encode(order),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_positions": 1,
                            "max_trade_risk_pct": 1, "max_open_risk_pct": 1,
                            "max_usd_notional_x": 100,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    reserved = account.advance(now="2026-11-26T00:07:00Z")
    place = next(r for r in reserved["decisions"] if r[2] == "order:2:place")
    assert place[5] == "accepted"
    reservation = next(r for r in reserved["reservations"] if r[2] == "order:2:place")
    assert reservation[3] == "open"
    original_signal = json.loads(reservation[4])["signal"]
    original_risk = json.loads(reservation[4])["risk_usd"]
    _append_bar_and_advance(journal, "2026-11-26T00:05:00Z", confirmed_through="2026-11-26T00:08:00Z")
    with journal.connect(write=True) as db:
        terminal_order = dict(order, status=terminal, end_time=end_time, end_signal_time="2026-11-26T00:05:00Z",
                              expire_at=end_time if terminal == "expired" else None, note=terminal)
        db.execute("INSERT INTO ledger VALUES('orders',1,?)", (encode(terminal_order),))
        new_trade = {"trade_id": 99, "symbol": "EURUSD", "direction": original_signal["direction"],
                     "signal_time": "2026-11-26T00:06:00Z", "entry_time": "2026-11-26T00:05:00Z",
                     "entry_price": original_signal["entry"], "lots": original_signal["lots"],
                     "initial_stop": original_signal["stop"], "stop": original_signal["stop"]}
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(new_trade),))
    status = account.advance(now="2026-11-26T00:08:00Z")
    released = next(r for r in status["reservations"] if r[2] == "order:2:place")
    assert released[3] == "released"
    assert not status["state"].get("orders")
    replacement = next(r for r in status["decisions"] if r[2] == "trade:99:entry")
    assert replacement[5] == "accepted"
    assert json.loads(replacement[7])["risk_usd"] == pytest.approx(original_risk)
    assert any(r[2] == "99" and r[4] == "entry" for r in status["fills"])


def test_active_and_terminal_order_place_have_same_semantic_hash(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='orders' AND seq=0")
        order = {"order_id": 2, "kind": "limit", "direction": "short", "price": 1.102,
                 "stop": 1.103, "target": 1.1, "size_factor": 1.0,
                 "signal_time": "2026-11-25T23:59:00Z", "placed_time": "2026-11-26T00:00:00Z",
                 "expire_at": None, "expire_bars": 5, "bars_left": 4}
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["execution"]["order"] = order
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    live = read_pipeline(journal)
    live_place = next(s for s in live["signals"] if s["id"] == "order:2:place")
    with journal.connect(write=True) as db:
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["execution"]["order"] = None
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
        order.update(status="cancelled", end_time="2026-11-26T00:03:00Z", end_signal_time=None,
                     note="cancel", trade_id=None)
        db.execute("INSERT INTO ledger VALUES('orders',0,?)", (encode(order),))
    terminal = read_pipeline(journal, live["cursor"])
    terminal_place = next(s for s in terminal["signals"] if s["id"] == "order:2:place")
    assert live_place["input_hash"] == terminal_place["input_hash"]


def test_source_refuses_symlinked_journal_file(tmp_path):
    journal = _journal(tmp_path / "real")
    alias = tmp_path / "alias"
    alias.mkdir()
    (alias / "ledger.sqlite3").symlink_to(journal.path)
    with pytest.raises(ValueError, match="symlink"):
        read_pipeline(Journal(alias))


def test_source_reads_real_pipeline_without_changing_reconcile_or_ledger(tmp_path):
    from fx.backtest import CostModel, Sizing
    from fx.bridge.livestore import LiveStore
    from fx.data import config as data_config
    from fx.shadow.runner import Pipeline, reconcile, register
    from test_bt_fills import m1
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    start = pd.Timestamp("2024-07-10T10:02:00Z")
    journal = register(tmp_path / "shadow", "risk-source", strategy, "sim",
                       symbols={"EURUSD": data_config.symbol("EURUSD")},
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1),
                       initial_balance=10000, warmup_days=1, now=start, simulated=True)
    frame = m1(n=6, start="2024-07-10T10:00:00")
    stream = frame.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=frame["time"] + pd.Timedelta(minutes=1))
    LiveStore(tmp_path / "live").write("sim", "EURUSD", stream)
    pipeline = Pipeline(journal, LiveStore(tmp_path / "live"))
    try:
        pipeline.tick(now="2024-07-10T10:07:00Z")
    finally:
        pipeline.close()
    before = journal.read_snapshot(limit=-1, replay=True)
    passed_before = reconcile(journal)["passed"]
    physical_before = _shadow_file_hashes(tmp_path / "shadow")
    obs = read_pipeline(journal)
    ledger_sha = hashlib.sha256(encode({k: before[k] for k in ("trades", "orders", "rejects")}).encode()).hexdigest()
    account_cfg = Config.from_dict({"enabled": True, "effective_from": "2024-07-10T10:00:00Z",
                                    "initial_balance": 10000,
                                    "database": str(tmp_path / "risk-account.sqlite3")})
    account = Account(account_cfg, tmp_path / "risk-account.sqlite3", [journal]).advance(now="2024-07-10T10:07:00Z")
    assert _shadow_file_hashes(tmp_path / "shadow") == physical_before
    account_obj = Account(account_cfg, tmp_path / "risk-account.sqlite3", [journal], read_only=True)
    replay = account_obj.replay(tmp_path / "replay.sqlite3")
    assert replay["state"] == account["state"]
    assert _shadow_file_hashes(tmp_path / "shadow") == physical_before
    assert account_obj.compare(tmp_path / "compare.sqlite3")["equal"]
    assert _shadow_file_hashes(tmp_path / "shadow") == physical_before
    after = journal.read_snapshot(limit=-1, replay=True)
    passed_after = reconcile(journal)["passed"]
    after_ledger_sha = hashlib.sha256(encode({k: after[k] for k in ("trades", "orders", "rejects")}).encode()).hexdigest()
    assert after_ledger_sha == ledger_sha
    assert before["trades"] == after["trades"]
    assert before["orders"] == after["orders"]
    assert before["status"] == after["status"]
    assert passed_before is True and passed_after is True
    assert any(s["kind"] == "entry" for s in obs["signals"])
    assert obs["bars"]


def test_account_uses_linked_order_reservation_for_same_bar_entry(tmp_path):
    journal = _journal(tmp_path / "paper")
    _link_order_fill(journal)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_usd_notional_x": 50,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 53},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    status = account.advance(now="2026-11-26T00:07:00Z")
    decisions = status["decisions"]
    assert decisions
    # A fill's release is paired with its entry. It does not count as a second
    # independent position/release decision at that same M1 close.
    kinds = [json.loads(row[7]).get("signal", {}).get("kind") for row in decisions]
    assert kinds.count("entry") == 1
    assert kinds.count("order_release") == 0
    assert sum(row[2] == "7" and row[4] == "entry" for row in status["fills"]) == 1
    assert not status["state"].get("orders")


def test_account_rejects_entry_when_exact_event_close_mark_is_missing(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        db.execute("DELETE FROM bars WHERE time=?", (pd.Timestamp("2026-11-26T00:01:00Z").value,))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "database": str(tmp_path / "account.sqlite3")})
    status = Account(cfg, tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    entry_rows = [row for row in status["decisions"] if row[2] == "trade:7:entry"]
    assert len(entry_rows) == 1
    assert "market_unavailable" in json.loads(entry_rows[0][6])
    assert not status["state"].get("positions")


def test_account_rejects_entry_with_quote_older_than_three_minutes(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        raw, = db.execute("SELECT row FROM bars WHERE time=?",
                          (pd.Timestamp("2026-11-26T00:01:00Z").value,)).fetchone()
        bar = json.loads(raw)
        bar["recv_time"] = "2026-11-25T23:58:00Z"
        db.execute("UPDATE bars SET row=? WHERE time=?",
                   (encode(bar), pd.Timestamp("2026-11-26T00:01:00Z").value))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "database": str(tmp_path / "account.sqlite3")})
    status = Account(cfg, tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    entry = next(row for row in status["decisions"] if row[2] == "trade:7:entry")
    assert "market_stale" in json.loads(entry[6])


def test_same_close_uses_each_channel_receive_time_and_ttl_strict_boundary(tmp_path):
    a = _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "short", 1.1, 1.11, 0.05, 100000, 0.0001)
    for journal, trade_id, receive_time in ((a, 81, "2026-11-26T00:02:00Z"),
                                             (b, 82, "2026-11-26T00:06:00Z")):
        with journal.connect(write=True) as db:
            trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
            trade.update(trade_id=trade_id, signal_time="2026-11-26T00:01:00Z",
                         entry_time="2026-11-26T00:01:00Z")
            db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
            time_ns = pd.Timestamp("2026-11-26T00:01:00Z").value
            raw, = db.execute("SELECT row FROM bars WHERE time=?", (time_ns,)).fetchone()
            bar = json.loads(raw)
            bar["recv_time"] = receive_time
            db.execute("UPDATE bars SET row=? WHERE time=?", (encode(bar), time_ns))
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            status["as_of"] = "2026-11-26T00:07:00Z"
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "signal_ttl_minutes": 5,
                            "stale_minutes": 3, "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    status = Account(cfg, tmp_path / "account.sqlite3", [a, b]).advance(now="2026-11-26T00:07:00Z")
    results = {row[1]: row for row in status["decisions"] if row[2].endswith(":entry")}
    assert "market_stale" in json.loads(results["a"][6])
    assert results["b"][5] == "accepted"


def test_same_close_mark_to_market_loss_locks_later_candidate_before_entry(tmp_path):
    a = _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.073, 0.15, 100000, 0.0001)
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "short", 1.1, 1.11, 0.05, 100000, 0.0001)
    with a.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade["trade_id"] = 91
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
    with b.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade.update(trade_id=92, signal_time="2026-11-26T00:05:00Z",
                     entry_time="2026-11-26T00:05:00Z")
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "daily_loss_pct": 3,
                            "max_trade_risk_pct": 10, "max_open_risk_pct": 10,
                            "max_usd_notional_x": 100,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [a])
    first = account.advance(now="2026-11-26T00:05:00Z")
    assert next(row for row in first["decisions"] if row[2] == "trade:91:entry")[5] == "accepted"
    for journal, bid, ask in ((a, 1.075, 1.0751), (b, 1.1, 1.1001)):
        stamp = pd.Timestamp("2026-11-26T00:05:00Z")
        with journal.connect(write=True) as db:
            bar = {"time": stamp.isoformat(), "recv_time": "2026-11-26T00:06:00Z",
                   "open": bid, "high": bid + 0.0001, "low": bid - 0.0001, "close": bid,
                   "bid_close": bid, "ask_close": ask, "source": "test",
                   "backfill": False, "reliable": True}
            db.execute("INSERT INTO bars VALUES (?,?)", (stamp.value, encode(bar)))
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            status["as_of"] = "2026-11-26T00:06:00Z"
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    account.journals = [a, b]
    after = account.advance(now="2026-11-26T00:06:00Z")
    candidate = next(row for row in after["decisions"] if row[2] == "trade:92:entry")
    assert candidate[5] == "daily_loss_limit"
    assert after["state"]["equity"] <= after["state"]["day_start_equity"] * 0.97


def test_lagged_channel_retains_then_expires_old_signal_but_accepts_new_signal(tmp_path):
    lagged = _open_journal(tmp_path / "lagged", "lagged", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    live = _open_journal(tmp_path / "live", "live", "EURUSD", "short", 1.1, 1.11, 0.05, 100000, 0.0001)
    with lagged.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row["trade_id"] = 70
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
    with live.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row["trade_id"] = 71
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
        # Future, timely entry observed after recovery.
        row2 = dict(row)
        row2.update(trade_id=72, signal_time="2026-11-26T00:10:00Z",
                    entry_time="2026-11-26T00:10:00Z", entry_price=1.1, lots=0.05,
                    initial_stop=1.11, stop=1.11)
        db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(row2),))
    _set_pipeline_as_of(lagged, "2026-11-26T00:01:00Z")
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_trade_risk_pct": 20,
                            "max_open_risk_pct": 100, "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [lagged, live])
    first = account.advance(now="2026-11-26T00:03:00Z")
    assert first["state"].get("blocked_signals")
    _set_pipeline_as_of(lagged, "2026-11-26T00:12:00Z")
    _append_bar_and_advance(live, "2026-11-26T00:10:00Z", confirmed_through="2026-11-26T00:12:00Z")
    recovered = account.advance(now="2026-11-26T00:12:00Z")
    old = [r for r in recovered["decisions"] if r[2] == "trade:71:entry"]
    assert old and "signal_expired" in json.loads(old[0][6])
    assert any(str(p.get("trade_id")) == "72" for p in recovered["state"]["positions"].values())


def test_cross_channel_recovery_uses_latest_observation_time_for_first_seen_signal(tmp_path):
    a = _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    # A is observed only through 00:01 and B through 00:05 at the first sample.
    # B's 00:06 entry is added only after both channels catch up at 00:12.
    with a.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        db.execute("DELETE FROM skips")
        db.execute("DELETE FROM bars WHERE time >= ?", (pd.Timestamp("2026-11-26T00:01:00Z").value,))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:01:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    with b.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        db.execute("DELETE FROM skips")
        db.execute("DELETE FROM bars WHERE time > ?", (pd.Timestamp("2026-11-26T00:05:00Z").value,))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:05:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "stale_minutes": 3,
                            "signal_ttl_minutes": 5, "max_trade_risk_pct": 20,
                            "max_open_risk_pct": 100, "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [a, b])
    account.advance(now="2026-11-26T00:05:00Z")
    for journal in (a, b):
        for minute in range(5, 12):
            stamp = pd.Timestamp("2026-11-26T00:00:00Z") + pd.Timedelta(minutes=minute)
            _append_bar_and_advance(journal, stamp)
        _set_pipeline_as_of(journal, "2026-11-26T00:12:00Z")
    with b.connect(write=True) as db:
        quote_ns = pd.Timestamp("2026-11-26T00:05:00Z").value
        quote = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (quote_ns,)).fetchone()[0])
        quote["recv_time"] = "2026-11-26T00:06:00Z"
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(quote), quote_ns))
        trade = {
            "trade_id": 88, "symbol": "EURUSD", "direction": "long",
            "signal_time": "2026-11-26T00:06:00Z", "entry_time": "2026-11-26T00:05:00Z",
            "entry_price": 1.1, "lots": 0.05, "initial_stop": 1.09, "stop": 1.09,
        }
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade),))
    recovered = account.advance(now="2026-11-26T00:12:00Z")
    decision = next(row for row in recovered["decisions"] if row[2] == "trade:88:entry")
    assert {"market_stale", "signal_expired"}.issubset(set(json.loads(decision[6])))
    assert json.loads(decision[7])["decision_ns"] == pd.Timestamp("2026-11-26T00:12:00Z").value
    assert not recovered["state"]["positions"]
    assert account.compare(tmp_path / "cross-channel-replay.sqlite3")["equal"] is True


@pytest.mark.parametrize("disappears", [False, True])
def test_recovered_channel_uses_current_time_for_first_seen_old_signal_and_replay(tmp_path, disappears):
    journal = _open_journal(tmp_path / "late", "late", "EURUSD", "long", 1.1, 1.09,
                            0.05, 100000, 0.0001)
    with journal.connect(write=True) as db:
        entry = db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0]
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        quote_time = pd.Timestamp("2026-11-26T00:02:00Z").value
        db.execute("DELETE FROM bars WHERE time=?", (quote_time,))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = ("2026-11-26T00:03:00Z" if disappears else "2026-11-26T00:01:00Z")
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_trade_risk_pct": 20,
                            "max_open_risk_pct": 100, "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    account.advance(now="2026-11-26T00:03:00Z")
    assert not account.status()["state"].get("blocked_signals")
    if disappears:
        account.journals = []
        account.advance(now="2026-11-26T00:07:00Z")
        account.journals = [journal]
    with journal.connect(write=True) as db:
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (entry,))
        stamp = pd.Timestamp("2026-11-26T00:02:00Z")
        quote = {"time": stamp.isoformat(), "recv_time": (stamp + pd.Timedelta(seconds=2)).isoformat(),
                 "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1,
                 "bid_close": 1.1, "ask_close": 1.1001, "source": "test",
                 "backfill": False, "reliable": True}
        db.execute("INSERT INTO bars VALUES (?,?)", (stamp.value, encode(quote)))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:13:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    recovered = account.advance(now="2026-11-26T00:12:30Z")
    late = next(row for row in recovered["decisions"] if row[2] == "trade:7:entry")
    evidence = json.loads(late[7])
    assert late[5] == "market_stale"
    assert "signal_expired" in json.loads(late[6])
    assert evidence["decision_ns"] == pd.Timestamp("2026-11-26T00:12:30Z").value
    assert not recovered["state"]["positions"]
    assert account.compare(tmp_path / "replay.sqlite3")["equal"]


@pytest.mark.parametrize("priority,expected", [
    (["eur-long", "gold-long", "usd-long-short"], {"eur-long", "usd-long-short"}),
    (["gold-long", "eur-long", "usd-long-short"], {"gold-long", "usd-long-short"}),
])
def test_account_prioritizes_cross_pipeline_exposure_and_keeps_other_usd_bucket(
        tmp_path, priority, expected):
    journals = [
        _open_journal(tmp_path / "eur", "eur-long", "EURUSD", "long", 1.1, 1.09, 0.15, 100000, 0.0001),
        _open_journal(tmp_path / "gold", "gold-long", "XAUUSD", "long", 2000, 1990, 0.07, 100, 0.01),
        _open_journal(tmp_path / "short", "usd-long-short", "EURUSD", "short", 1.1, 1.11, 0.1, 100000, 0.0001),
    ]
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "priority": priority,
                            "max_usd_notional_x": 3, "max_trade_risk_pct": 20,
                            "max_open_risk_pct": 100, "max_positions": 5,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    status = Account(cfg, tmp_path / "account.sqlite3", journals).advance(now="2026-11-26T00:07:00Z")
    decisions = {row[1]: row for row in status["decisions"] if row[2].endswith(":entry")}
    accepted = {channel for channel, row in decisions.items() if not json.loads(row[6])}
    assert accepted == expected
    rejected = set(decisions) - expected
    assert len(rejected) == 1
    blocked = decisions[next(iter(rejected))]
    assert "usd_short_exposure" in json.loads(blocked[6])


def test_same_db_concurrent_advances_match_single_run_and_replay(tmp_path):
    channels = [
        _open_journal(tmp_path / "eur", "eur-long", "EURUSD", "long", 1.1, 1.09, 0.15, 100000, 0.0001),
        _open_journal(tmp_path / "gold", "gold-long", "XAUUSD", "long", 2000, 1990, 0.07, 100, 0.01),
        _open_journal(tmp_path / "short", "usd-long-short", "EURUSD", "short", 1.1, 1.11, 0.1, 100000, 0.0001),
    ]
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_usd_notional_x": 3,
                            "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": "shared.sqlite3"})
    now = "2026-11-26T00:07:00Z"
    single = Account(cfg, tmp_path / "single.sqlite3", channels).advance(now=now)
    left = Account(cfg, tmp_path / "shared.sqlite3", channels)
    right = Account(cfg, tmp_path / "shared.sqlite3", list(reversed(channels)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda agent: agent.advance(now=now), (left, right)))
    raced = left.status()
    for field in ("state", "cursors", "decisions", "fills", "reservations"):
        if field == "state":
            for key in ("equity", "positions", "orders", "included", "halted"):
                assert raced[field][key] == single[field][key]
        else:
            assert raced[field] == single[field]
    assert left.compare(tmp_path / "shared-replay.sqlite3")["equal"] is True


def test_channel_exclusion_persists_and_paused_channel_is_not_auto_included(tmp_path):
    excluded = _open_journal(tmp_path / "excluded", "excluded", "EURUSD", "long", 1.1, 1.09,
                             0.05, 100000, 0.0001)
    paused = _open_journal(tmp_path / "paused", "paused", "EURUSD", "short", 1.1, 1.11,
                           0.05, 100000, 0.0001)
    _set_pipeline_as_of(paused, "2026-11-26T00:06:00Z")
    with paused.connect(write=True) as db:
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["state"] = "paused"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [excluded, paused])
    account.exclude("excluded", now="2026-11-26T00:00:00Z")
    first = account.advance(now="2026-11-26T00:07:00Z")
    assert first["state"]["included"] == {"excluded": False, "paused": False}
    second = account.advance(now="2026-11-26T00:08:00Z")
    assert second["state"]["included"] == {"excluded": False, "paused": False}
    account.include("excluded", now="2026-11-26T00:09:00Z")
    assert account.status()["state"]["included"]["excluded"] is True


def _set_trade_entry(journal, *, entry_time, signal_time, price, stop):
    with journal.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row.update(signal_time=signal_time, entry_time=entry_time, entry_price=price,
                   initial_stop=stop, stop=stop, initial_target=None, target=None)
        for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "exit_lots",
                      "pnl_usd", "balance_after", "partial_exits", "modifications"):
            row.pop(field, None)
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:07:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))


def _set_quote(journal, minute, *, bid, ask):
    stamp = pd.Timestamp(f"2026-11-26T00:{minute:02d}:00Z").value
    with journal.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (stamp,)).fetchone()[0])
        row.update(bid_close=bid, ask_close=ask, reliable=True)
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(row), stamp))


def _set_quote_quality(journal, minute, *, reliable, recv_time=None, bid=None, ask=None):
    """Adjust one source close without changing the rest of its synthetic ledger."""
    stamp = pd.Timestamp(f"2026-11-26T00:{minute:02d}:00Z").value
    with journal.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (stamp,)).fetchone()[0])
        row["reliable"] = reliable
        if recv_time is not None:
            row["recv_time"] = recv_time
        if bid is not None:
            row["bid_close"] = bid
        if ask is not None:
            row["ask_close"] = ask
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(row), stamp))


def _set_trade_entry_with_trade_id(journal, *, trade_id, entry_time, signal_time, price, stop):
    """Append another synthetic entry using the standard fixture's trade schema."""
    with journal.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row.update(trade_id=trade_id, signal_time=signal_time, entry_time=entry_time,
                   entry_price=price, initial_stop=stop, stop=stop, initial_target=None,
                   target=None, exit_lots=None)
        for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "pnl_usd",
                      "balance_after", "partial_exits", "modifications"):
            row.pop(field, None)
        seq = db.execute("SELECT COALESCE(MAX(seq),-1)+1 FROM ledger WHERE kind='trades'").fetchone()[0]
        db.execute("INSERT INTO ledger VALUES('trades',?,?)", (seq, encode(row)))


@pytest.mark.parametrize("eur_ask,equity,gold_entry,expected", [
    (1.1010, 9980, 1983.0, "usd_long_exposure"),
    (1.0990, 10020, 2017.5, "accepted"),
])
def test_cross_symbol_usd_exposure_revalues_existing_short_before_entry(
        tmp_path, eur_ask, equity, gold_entry, expected):
    eur = _open_journal(tmp_path / "eur", "a", "EURUSD", "short", 1.1000, 1.1100,
                        .20, 100000, .0001)
    gold = _open_journal(tmp_path / "gold", "b", "XAUUSD", "short", gold_entry,
                         gold_entry + 10, .04, 100, .1)
    _set_trade_entry(eur, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    _set_trade_entry(gold, entry_time="2026-11-26T00:02:00Z",
                     signal_time="2026-11-26T00:01:00Z", price=gold_entry, stop=gold_entry + 10)
    _set_quote(eur, 2, bid=eur_ask - .0001, ask=eur_ask)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    b_entry = next(row for row in result["decisions"] if row[1] == "b" and row[2] == "trade:7:entry")
    with sqlite3.connect(db_path) as db:
        pre_risk_raw, first_reason, payload_raw = db.execute(
            "SELECT pre_risk,first_reason,payload FROM decisions "
            "WHERE channel='b' AND signal_id='trade:7:entry'").fetchone()
    pre_risk = json.loads(pre_risk_raw)
    assert pre_risk["equity"] == pytest.approx(equity)
    assert pre_risk["holdings"]["usd_long"] == pytest.approx(22020 if eur_ask > 1.1 else 21980)
    assert json.loads(payload_raw)["usd_notional"] == pytest.approx(gold_entry * .04 * 100)
    assert first_reason == expected
    assert b_entry[4] == "acknowledged"
    if expected == "accepted":
        assert any(row[1] == "b" and row[2] == "7" and row[4] == "entry" for row in result["fills"])
    else:
        assert not [row for row in result["fills"] if row[1] == "b" and row[2] == "7"]
    assert account.compare(tmp_path / "replay.sqlite3")["equal"] is True


def test_usd_exposure_revalues_existing_pending_reservation_before_entry(tmp_path):
    eur = _open_journal(tmp_path / "eur-order", "a", "EURUSD", "short", 1.1000, 1.1040,
                        .20, 100000, .0001)
    with eur.connect(write=True) as db:
        db.execute("DELETE FROM ledger")
        config = json.loads(db.execute("SELECT config FROM pipeline WHERE id=1").fetchone()[0])
        config["sizing"] = {"mode": "fixed", "lots": .20}
        db.execute("UPDATE pipeline SET config=? WHERE id=1", (encode(config),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["execution"]["order"] = {
            "order_id": 9, "kind": "limit", "direction": "short", "price": 1.1,
            "stop": 1.104, "signal_time": "2026-11-26T00:00:00Z",
            "placed_time": "2026-11-26T00:01:00Z",
        }
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    _set_quote(eur, 3, bid=1.1009, ask=1.1010)
    gold = _open_journal(tmp_path / "gold-entry", "b", "XAUUSD", "short", 1998, 2008,
                         .04, 100, .1)
    _set_trade_entry(gold, entry_time="2026-11-26T00:03:00Z",
                     signal_time="2026-11-26T00:02:00Z", price=1998, stop=2008)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    with sqlite3.connect(db_path) as db:
        pre_risk_raw, first_reason, payload_raw = db.execute(
            "SELECT pre_risk,first_reason,payload FROM decisions "
            "WHERE channel='b' AND signal_id='trade:7:entry'").fetchone()
    pre_risk = json.loads(pre_risk_raw)
    assert pre_risk["equity"] == pytest.approx(10000)
    assert pre_risk["holdings"]["usd_long"] == pytest.approx(22020)
    assert json.loads(payload_raw)["usd_notional"] == pytest.approx(1998 * .04 * 100)
    assert first_reason == "usd_long_exposure"
    assert any(row[1] == "a" and row[2] == "order:9:place" and row[5] == "accepted"
               for row in result["decisions"])
    assert any(row[2] == "order:9:place" and row[3] == "open" for row in result["reservations"])
    assert not [row for row in result["fills"] if row[1] == "b" and row[2] == "7"]
    assert account.compare(tmp_path / "reservation-replay.sqlite3")["equal"] is True


def test_cli_excludes_durable_missing_member_and_releases_retained_signal(tmp_path, monkeypatch):
    from fx import cli as fx_cli
    from fx.data import config as data_config
    from fx.shadow import runner
    from fx.risk import account as account_module

    shadow_root = tmp_path / "sources"
    shadow_root.mkdir()
    source_a = _open_journal(shadow_root / "a", "a", "EURUSD", "short", 1.1000, 1.1100,
                             .20, 100000, .0001)
    source_b = _open_journal(shadow_root / "b", "b", "XAUUSD", "short", 2000, 2010,
                             .01, 100, .1)
    _set_trade_entry(source_a, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    # Begin with B present but without a candidate signal; both sources reach 00:01.
    with source_b.connect(write=True) as db:
        b_trade = json.loads(db.execute(
            "SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        db.execute("DELETE FROM ledger WHERE kind='trades'")
    for journal in (source_a, source_b):
        with journal.connect(write=True) as db:
            db.execute("DELETE FROM bars WHERE time>?", (pd.Timestamp("2026-11-26T00:01:00Z").value,))
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            status["as_of"] = "2026-11-26T00:02:00Z"
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg_values = {"enabled": True, "initial_balance": 10000,
                  "effective_from": "2026-11-26T00:00:00Z", "max_usd_notional_x": 3,
                  "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                  "database": str(tmp_path / "account.sqlite3")}
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    monkeypatch.setattr(data_config, "settings", lambda: {
        "risk_account": cfg_values, "shadow": {"directory": str(tmp_path / "configured-shadow")}})
    original_now_ns = account_module._now_ns
    monkeypatch.setattr(account_module, "_now_ns", lambda value=None: original_now_ns(
        value if value is not None else "2026-11-26T00:03:01Z"))
    db_path = tmp_path / "account.sqlite3"
    discovered = list(runner.journals(shadow_root))
    account = Account(Config.from_dict(cfg_values), db_path, discovered)
    initial = account.advance(now="2026-11-26T00:02:00Z")
    assert any(row[1] == "a" and row[2] == "7" and row[4] == "entry" for row in initial["fills"])

    # Remove A from discovery and publish B's next valid event at 00:02.
    away = tmp_path / "away-a"
    source_a.directory.rename(away)
    b_trade.update(signal_time="2026-11-26T00:01:00Z", entry_time="2026-11-26T00:02:00Z",
                   entry_price=2000, initial_stop=2010, stop=2010,
                   initial_target=None, target=None)
    for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "exit_lots",
                  "pnl_usd", "balance_after", "partial_exits", "modifications"):
        b_trade.pop(field, None)
    with source_b.connect(write=True) as db:
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(b_trade),))
    with source_b.connect(write=True) as db:
        stamp = pd.Timestamp("2026-11-26T00:02:00Z")
        bar = {"time": stamp.isoformat(), "recv_time": (stamp + pd.Timedelta(seconds=2)).isoformat(),
               "open": 2000, "high": 2001, "low": 1999, "close": 2000,
               "bid_close": 2000, "ask_close": 2000.1, "source": "test",
               "backfill": False, "reliable": True}
        db.execute("INSERT INTO bars VALUES(?,?)", (stamp.value, encode(bar)))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:03:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    sources = list(runner.journals(shadow_root))
    deferred = Account(Config.from_dict(cfg_values), db_path, sources).advance(now="2026-11-26T00:03:00Z")
    assert "b:trade:7:entry" in deferred["state"]["blocked_signals"]

    # The CLI can update durable membership even though A is absent from discovery.
    assert fx_cli.main(["risk", "exclude", "a", "--database", str(db_path),
                        "--shadow-dir", str(shadow_root)]) is None
    # Repeating the membership control is safe, while inclusion still requires a live source.
    assert fx_cli.main(["risk", "exclude", "a", "--database", str(db_path),
                        "--shadow-dir", str(shadow_root)]) is None
    with pytest.raises(SystemExit, match="unknown account channel: a"):
        fx_cli.main(["risk", "include", "a", "--database", str(db_path),
                     "--shadow-dir", str(shadow_root)])
    after_exclude = Account(Config.from_dict(cfg_values), db_path, list(runner.journals(shadow_root))).status()
    assert after_exclude["state"]["included"]["a"] is False
    next_result = Account(Config.from_dict(cfg_values), db_path, list(runner.journals(shadow_root))).advance(
        now="2026-11-26T00:03:30Z")
    retained = next((row for row in next_result["decisions"] if row[1] == "b" and row[2] == "trade:7:entry"), None)
    assert retained is not None, next_result
    assert retained[5] == "accepted"
    assert any(row[1] == "b" and row[2] == "7" and row[4] == "entry" for row in next_result["fills"])
    assert Account(Config.from_dict(cfg_values), db_path, list(runner.journals(shadow_root))).compare(
        tmp_path / "exclude-replay.sqlite3")["equal"] is True


def test_daily_loss_lock_survives_restart_until_next_utc_session(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade["pnl_usd"], trade["balance_after"] = -500.0, 9500.0
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
        db.execute("DELETE FROM ledger WHERE kind='orders'")
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "daily_loss_pct": 3,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    day_status = account.advance(now="2026-11-26T00:07:00Z")
    assert day_status["state"]["daily_locked"] is True
    restarted = Account(cfg, tmp_path / "account.sqlite3", [journal])
    assert restarted.status()["state"]["daily_locked"] is True
    _append_bar_and_advance(journal, "2026-11-29T21:00:00Z", confirmed_through="2026-11-29T21:02:00Z")
    weekend_status = restarted.advance(now="2026-11-29T21:02:00Z")
    assert weekend_status["state"]["day"] == "2026-11-29"
    assert weekend_status["state"]["daily_locked"] is False


def test_drawdown_halt_latches_across_utc_day_restart_allows_reduction_and_needs_resume(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade["pnl_usd"], trade["balance_after"] = -2000.0, 8000.0
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
        # A second open trade remains live after the first trade's realized loss; its
        # later partial close must stay available while the account is halted.
        reduction = dict(trade)
        reduction.update(trade_id=8, signal_time="2026-11-26T00:00:00Z",
                         entry_time="2026-11-26T00:00:00Z", entry_price=1.1, lots=0.05,
                         initial_stop=1.09, stop=1.09, exit_time=None, exit_reason=None,
                         exit_price=None, exit_signal_time=None, pnl_usd=0, balance_after=10000,
                         partial_exits=[{"time": "2026-11-26T00:05:00Z",
                                         "signal_time": "2026-11-26T00:04:00Z", "lots": 0.01,
                                         "lots_after": 0.04, "price": 1.1, "pnl_usd": 0}])
        db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(reduction),))
        db.execute("DELETE FROM ledger WHERE kind='orders'")
        bar_time = pd.Timestamp("2026-11-26T00:05:00Z")
        bar = {"time": bar_time.isoformat(), "recv_time": (bar_time + pd.Timedelta(seconds=2)).isoformat(),
               "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1,
               "bid_close": 1.1, "ask_close": 1.1001, "source": "test", "backfill": False,
               "reliable": True}
        db.execute("INSERT INTO bars VALUES (?,?)", (bar_time.value, encode(bar)))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:07:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "daily_loss_pct": 50,
                            "max_drawdown_pct": 15,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    status = account.advance(now="2026-11-26T00:07:00Z")
    assert status["state"]["halted"] is True
    reduced = next(row for row in status["decisions"] if row[2] == "trade:8:partial:1")
    assert reduced[5] == "accepted"
    restarted = Account(cfg, tmp_path / "account.sqlite3", [journal])
    assert restarted.status()["state"]["halted"] is True
    _append_bar_and_advance(journal, "2026-11-29T21:00:00Z", confirmed_through="2026-11-29T21:02:00Z")
    next_day = restarted.advance(now="2026-11-29T21:02:00Z")
    assert next_day["state"]["halted"] is True
    assert next_day["state"]["day"] == "2026-11-29"
    resumed = restarted.resume(now="2026-11-29T21:03:00Z")
    assert resumed["state"]["halted"] is False


@pytest.mark.parametrize("close_time", ["2026-11-26T00:06:00Z", "2026-11-27T00:00:00Z"])
@pytest.mark.parametrize("include_d", [False, True], ids=["two-channels", "three-channels"])
def test_realized_stop_loss_precedes_same_close_mark_and_allows_other_channel(tmp_path, close_time, include_d):
    a = _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.099, 0.15, 100000, 0.0001)
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "long", 1.1, 1.099, 0.05, 100000, 0.0001)
    journals = [a, b]
    if include_d:
        d = _open_journal(tmp_path / "d", "d", "EURUSD", "long", 1.1, 1.099, 0.05, 100000, 0.0001)
        journals.append(d)
    with b.connect(write=True) as db:
        trade_b = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades'").fetchone()[0])
        db.execute("DELETE FROM ledger WHERE kind='trades'")
    cfg = Config.from_dict({"enabled": True, "effective_from": "2026-11-26T00:00:00Z",
                            "max_positions": 2 if include_d else 1,
                            "daily_loss_pct": 3, "risk_buffer_pips": {"EURUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", list(reversed(journals)))
    initial = account.advance(now="2026-11-26T00:05:00Z")
    assert len(initial["state"]["positions"]) == (2 if include_d else 1)
    close = pd.Timestamp(close_time)
    bar_open = close - pd.Timedelta(minutes=1)
    for journal in journals:
        _append_bar_and_advance(journal, bar_open)
    with a.connect(write=True) as db:
        previous = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        previous.update(exit_time=bar_open.isoformat(), exit_reason="stop",
                        exit_price=1.099, exit_signal_time=bar_open.isoformat(), pnl_usd=-15.0)
        db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(previous),))
        bar = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (bar_open.value,)).fetchone()[0])
        bar.update(bid_close=1.075, ask_close=1.0751, close=1.075)
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(bar), bar_open.value))
    if include_d:
        with d.connect(write=True) as db:
            trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
            trade.update(exit_time=bar_open.isoformat(), exit_reason="stop", exit_price=1.10025,
                         exit_signal_time=bar_open.isoformat(), pnl_usd=0.0, exit_lots=0.04,
                         partial_exits=[{"time": bar_open.isoformat(), "signal_time": bar_open.isoformat(),
                                         "lots": 0.01, "lots_after": 0.04, "price": 1.099, "pnl_usd": -1.0}])
            db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(trade),))
            bar = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (bar_open.value,)).fetchone()[0])
            bar.update(bid_close=1.2, ask_close=1.2001, close=1.2)
            db.execute("UPDATE bars SET row=? WHERE time=?", (encode(bar), bar_open.value))
    with b.connect(write=True) as db:
        trade_b.update(trade_id=9, entry_time=bar_open.isoformat(), signal_time=bar_open.isoformat())
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade_b),))
    result = account.advance(now=close.isoformat())
    stop = next(row for row in result["fills"] if row[2] == "7" and row[4] == "exit")
    candidate = next(row for row in result["decisions"] if row[2] == "trade:9:entry")
    assert stop[4] == "exit"
    assert result["state"]["equity"] == pytest.approx(9985.0)
    assert result["state"]["peak_equity"] == pytest.approx(10000.0)
    assert result["state"]["daily_locked"] is False
    assert candidate[5] == "accepted"
    with sqlite3.connect(tmp_path / "account.sqlite3") as db:
        pre_risk, = db.execute("SELECT pre_risk FROM decisions WHERE channel='b' AND signal_id='trade:9:entry'").fetchone()
    assert json.loads(pre_risk)["equity"] == pytest.approx(9985.0)
    if include_d:
        assert any(row[1] == "d" and row[2] == "7" and row[4] == "partial" for row in result["fills"])
        assert any(row[1] == "d" and row[2] == "7" and row[4] == "exit" for row in result["fills"])
    assert account.compare(tmp_path / "stop-replay.sqlite3")["equal"] is True


@pytest.mark.parametrize("checkpoint", ["before_reservation", "after_reservation", "before_fill",
                                         "after_fill", "before_ack", "after_ack"])
@pytest.mark.parametrize("control", [None, "halt", "resume", "exclude"])
def test_same_bar_entry_take_profit_crash_preserves_peak_and_replays(tmp_path, checkpoint, control):
    journal = _open_journal(tmp_path / "paper", "paper", "EURUSD", "long", 1.1, 1.099,
                            0.1, 100000, 0.0001)
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade.update(entry_time="2026-11-26T00:04:00Z", signal_time="2026-11-26T00:04:00Z",
                     entry_price=1.1, exit_time="2026-11-26T00:04:00Z", exit_price=1.1001,
                     exit_reason="take_profit", exit_signal_time="2026-11-26T00:04:00Z",
                     exit_lots=0.1, pnl_usd=1.0, balance_after=10001.0)
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
        mark = json.loads(db.execute("SELECT row FROM bars WHERE time=?",
                                     (pd.Timestamp("2026-11-26T00:04:00Z").value,)).fetchone()[0])
        mark.update(close=1.101, bid_close=1.101, ask_close=1.1011)
        db.execute("UPDATE bars SET row=? WHERE time=?",
                   (encode(mark), pd.Timestamp("2026-11-26T00:04:00Z").value))
        db.execute("DELETE FROM bars WHERE time != ?", (pd.Timestamp("2026-11-26T00:04:00Z").value,))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_trade_risk_pct": 5,
                            "database": str(tmp_path / "account.sqlite3")})
    did = hashlib.sha256(b"portfolio-1:paper:trade:7:entry").hexdigest()
    fired = False
    def crash(label, decision_id):
        nonlocal fired
        if label == checkpoint and decision_id == did and not fired:
            fired = True
            raise RuntimeError("injected crash")
    account = Account(cfg, tmp_path / "account.sqlite3", [journal], fault=crash)
    with pytest.raises(RuntimeError, match="injected crash"):
        account.advance(now="2026-11-26T00:05:00Z")
    recovered = Account(cfg, tmp_path / "account.sqlite3", [journal])
    if control == "halt":
        recovered.halt(now="2026-11-26T00:05:30Z")
    elif control == "resume":
        recovered.halt(now="2026-11-26T00:05:15Z")
        recovered.resume(now="2026-11-26T00:05:30Z")
    elif control == "exclude":
        recovered.exclude("paper", now="2026-11-26T00:05:30Z")
    current = recovered.advance(now="2026-11-26T00:06:00Z")
    replay = recovered.replay(tmp_path / "replay.sqlite3")
    assert fired
    for snapshot in (current, replay):
        assert snapshot["state"]["equity"] == pytest.approx(10001.0)
        assert snapshot["state"]["peak_equity"] == pytest.approx(10001.0)
        assert snapshot["state"]["drawdown_reference"] == pytest.approx(10001.0)
        assert len([f for f in snapshot["fills"] if f[2] == "7"]) == 2
    assert recovered.compare(tmp_path / "control-compare.sqlite3")["equal"] is True


def test_first_observation_of_lag_blocks_signal_until_catchup_then_rejects_stale(tmp_path):
    a = _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    with a.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        db.execute("DELETE FROM bars WHERE time > ?", (pd.Timestamp("2026-11-26T00:01:00Z").value,))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:00:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    with b.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:00:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "stale_minutes": 3,
                            "signal_ttl_minutes": 5, "max_trade_risk_pct": 20,
                            "max_open_risk_pct": 100, "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [a, b])
    synced = account.advance(now="2026-11-26T00:00:00Z")
    assert not synced["state"].get("account_lagged", False)
    _set_pipeline_as_of(a, "2026-11-26T00:01:00Z")
    with b.connect(write=True) as db:
        trade = {
            "trade_id": 801, "symbol": "EURUSD", "direction": "long",
            "signal_time": "2026-11-26T00:01:00Z", "entry_time": "2026-11-26T00:00:00Z",
            "entry_price": 1.1, "lots": 0.05, "initial_stop": 1.09, "stop": 1.09}
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(trade),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:12:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    first = account.advance(now="2026-11-26T00:12:00Z")
    assert not [r for r in first["decisions"] if r[2] == "trade:801:entry"]
    assert first["state"].get("blocked_signals")
    assert first["state"]["ready"] is False
    with sqlite3.connect(tmp_path / "account.sqlite3") as db:
        logged = [json.loads(payload) for (payload,) in db.execute(
            "SELECT payload FROM account_events WHERE kind='source_observation'").fetchall()]
    assert any(sample.get("account_lagged") is True for sample in logged)
    assert account.compare(tmp_path / "first-lag-blocked-replay.sqlite3")["equal"] is True
    for journal in (a, b):
        for minute in range(5, 13):
            _append_bar_and_advance(journal, pd.Timestamp("2026-11-26T00:00:00Z") + pd.Timedelta(minutes=minute))
        _set_pipeline_as_of(journal, "2026-11-26T00:13:00Z")
    recovered = account.advance(now="2026-11-26T00:13:00Z")
    decision = next(r for r in recovered["decisions"] if r[2] == "trade:801:entry")
    assert {"market_stale", "signal_expired"}.issubset(set(json.loads(decision[6])))
    assert json.loads(decision[7])["decision_ns"] == pd.Timestamp("2026-11-26T00:13:00Z").value
    assert not recovered["state"]["positions"]
    assert account.compare(tmp_path / "first-lag-replay.sqlite3")["equal"] is True


def test_repeated_include_preserves_membership_start_for_young_blocked_signal(tmp_path):
    a = _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "stale_minutes": 3,
                            "signal_ttl_minutes": 5, "max_trade_risk_pct": 20,
                            "max_open_risk_pct": 100, "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [a, b])
    account.include("b", now="2026-11-26T00:01:00Z")
    since_before = account.status()["state"]["membership_since"]["b"]
    with b.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade.update(trade_id=802, signal_time="2026-11-26T00:02:00Z", entry_time="2026-11-26T00:01:00Z")
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:04:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    _set_pipeline_as_of(a, "2026-11-26T00:01:00Z")
    first = account.advance(now="2026-11-26T00:02:00Z")
    assert first["state"].get("blocked_signals")
    account.include("b", now="2026-11-26T00:03:00Z")
    assert account.status()["state"]["membership_since"]["b"] == since_before
    _set_pipeline_as_of(a, "2026-11-26T00:04:00Z")
    recovered = account.advance(now="2026-11-26T00:04:00Z")
    decision = next(r for r in recovered["decisions"] if r[2] == "trade:802:entry")
    assert decision[5] == "accepted"
    assert not json.loads(decision[6])
    assert any(str(p.get("trade_id")) == "802" for p in recovered["state"]["positions"].values())
    assert account.compare(tmp_path / "repeated-include-replay.sqlite3")["equal"] is True


def test_modify_for_rejected_entry_cannot_create_an_account_position(tmp_path):
    """A protective event depends on the accepted entry that created its holding."""
    journal = _open_journal(tmp_path / "rejected-parent", "paper", "EURUSD", "long",
                            1.1, 1.09, 0.1, 100000, 0.0001)
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade["modifications"] = [{"time": "2026-11-26T00:03:00Z",
                                   "signal_time": "2026-11-26T00:02:00Z",
                                   "field": "stop", "old": 1.09, "new": 1.1}]
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_trade_risk_pct": 0.01, "max_open_risk_pct": 100,
                            "max_usd_notional_x": 100,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    result = account.advance(now="2026-11-26T00:07:00Z")
    entry = next(row for row in result["decisions"] if row[2] == "trade:7:entry")
    assert entry[5] == "single_trade_risk"
    protective = next(row for row in result["decisions"] if row[2] == "trade:7:modify:1")
    assert protective[5] == "position_unavailable"
    assert not result["state"]["positions"]
    assert account.compare(tmp_path / "rejected-parent-replay.sqlite3")["equal"]


def test_modify_after_accepted_entry_updates_the_account_stop(tmp_path):
    journal = _open_journal(tmp_path / "accepted-parent", "paper", "EURUSD", "long",
                            1.1, 1.09, 0.1, 100000, 0.0001)
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade["modifications"] = [{"time": "2026-11-26T00:03:00Z",
                                   "signal_time": "2026-11-26T00:02:00Z",
                                   "field": "stop", "old": 1.09, "new": 1.1}]
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "max_usd_notional_x": 100,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal])
    result = account.advance(now="2026-11-26T00:07:00Z")
    assert next(row for row in result["decisions"] if row[2] == "trade:7:entry")[5] == "accepted"
    assert next(row for row in result["decisions"] if row[2] == "trade:7:modify:1")[5] == "accepted"
    holding = result["state"]["positions"]["paper:7"]
    assert holding["stop"] == pytest.approx(1.1)
    assert account.compare(tmp_path / "accepted-parent-replay.sqlite3")["equal"]


@pytest.mark.parametrize("lagged", [False, True], ids=["synchronous", "deferred"])
def test_lagged_stop_modification_is_applied_before_later_entry_decision(tmp_path, lagged):
    # Two pre-existing positions leave $200.60 of stop risk. B's stop update
    # reduces its $100.00 risk to the $0.90 spread buffer before C is decided.
    held = [
        _open_journal(tmp_path / "held-a", "held-a", "EURUSD", "long", 1.1, 1.08022,
                      0.05, 100000, 0.0001),
        _open_journal(tmp_path / "held-d", "held-d", "EURUSD", "long", 1.1, 1.08020,
                      0.05, 100000, 0.0001),
    ]
    b = _open_journal(tmp_path / "b", "b", "EURUSD", "long", 1.1, 1.08018,
                      0.05, 100000, 0.0001)
    c = _open_journal(tmp_path / "c", "c", "EURUSD", "long", 1.1, 1.08038,
                      0.05, 100000, 0.0001)
    lag = _open_journal(tmp_path / "lag", "lag", "EURUSD", "short", 1.1, 1.12,
                        0.01, 100000, 0.0001)
    with lag.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
    # Model runner output as it arrives: entries and modifications first appear
    # in execution.position, then may later be folded into a closed ledger row.
    for journal in (b, c):
        with journal.connect(write=True) as db:
            db.execute("DELETE FROM ledger WHERE kind='trades'")
    for journal in held:
        with journal.connect(write=True) as db:
            row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
            row.update(entry_time="2026-11-26T00:00:00Z", signal_time="2026-11-26T00:00:00Z")
            db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
            for minute in (2, 3):
                stamp = pd.Timestamp(f"2026-11-26T00:0{minute}:00Z")
                bar = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (stamp.value,)).fetchone()[0])
                bar.update(close=1.0949, bid_close=1.0949, ask_close=1.0950)
                db.execute("UPDATE bars SET row=? WHERE time=?", (encode(bar), stamp.value))
    journals = [*held, b, c, lag]
    for journal in journals:
        with journal.connect(write=True) as db:
            db.execute("DELETE FROM skips")
        _set_pipeline_as_of(journal, "2026-11-26T00:01:00Z")
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_trade_risk_pct": 1, "max_open_risk_pct": 4,
                            "max_positions": 4, "max_usd_notional_x": 3,
                            "stale_minutes": 3,
                            "risk_buffer_pips": {"EURUSD": 1.8, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", journals)
    def expose(journal, position, as_of):
        with journal.connect(write=True) as db:
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            execution = status.setdefault("execution", {})
            execution["position"] = position
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
        _set_pipeline_as_of(journal, as_of)

    baseline = account.advance(now="2026-11-26T00:01:00Z")
    assert len(baseline["state"]["positions"]) == 2
    b_position = {"trade_id": 7, "direction": "long", "entry_time": "2026-11-26T00:01:00Z",
                  "entry_price": 1.1, "lots": 0.05, "initial_stop": 1.080180000001,
                  "stop": 1.080180000001, "symbol": "EURUSD", "modifications": []}
    b_modification = {"time": "2026-11-26T00:02:00Z", "signal_time": "2026-11-26T00:02:00Z",
                      "field": "stop", "old": 1.080180000001, "new": 1.1}
    c_position = {"trade_id": 7, "direction": "long", "entry_time": "2026-11-26T00:03:00Z",
                  "entry_price": 1.1, "lots": 0.05, "initial_stop": 1.08038, "stop": 1.08038,
                  "symbol": "EURUSD", "modifications": []}
    recovered = baseline
    for minute in (2, 3, 4):
        current_b = b_position if minute == 2 else {**b_position, "modifications": [b_modification]}
        current_c = c_position if minute == 4 else None
        watermark = f"2026-11-26T00:0{minute}:00Z"
        for journal in journals:
            if lagged and journal is lag and minute < 4:
                observed_through = "2026-11-26T00:01:00Z"
            else:
                observed_through = watermark
            expose(journal, current_b if journal is b else
                   current_c if journal is c else None, observed_through)
        recovered = account.advance(now=watermark)
        if lagged and minute < 4:
            assert not [row for row in recovered["decisions"] if row[1] in ("b", "c")]
            assert len(recovered["state"]["positions"]) == 2
        if not lagged and minute == 2:
            assert next(row for row in recovered["decisions"] if row[1] == "b")[5] == "accepted"
        if not lagged and minute == 3:
            assert next(row for row in recovered["decisions"] if row[2] == "trade:7:modify:1")[5] == "accepted"
        if not lagged and minute == 4:
            assert next(row for row in recovered["decisions"] if row[1] == "c")[5] == "accepted"
    bmod = next(row for row in recovered["decisions"] if row[2] == "trade:7:modify:1")
    candidate = next(row for row in recovered["decisions"] if row[1] == "c" and row[2] == "trade:7:entry")
    assert bmod[5] == "accepted"
    assert candidate[5] == "accepted"
    assert len(recovered["state"]["positions"]) == 4
    assert recovered["state"]["equity"] == pytest.approx(9949.0, abs=0.1)
    with sqlite3.connect(tmp_path / "account.sqlite3") as db:
        pre_risk = json.loads(db.execute(
            "SELECT pre_risk FROM decisions WHERE channel='c' AND signal_id='trade:7:entry'"
        ).fetchone()[0])
    assert pre_risk["equity"] == pytest.approx(9949.0, abs=0.1)
    assert pre_risk["holdings"]["open_risk_usd"] == pytest.approx(200.60, abs=0.1)
    assert account.compare(tmp_path / "lagged-modify-replay.sqlite3")["equal"]


@pytest.mark.parametrize("lagged", [False, True], ids=["synchronous", "deferred"])
def test_later_exit_cannot_free_a_slot_for_an_earlier_deferred_entry(tmp_path, lagged):
    journals = [
        _open_journal(tmp_path / "a", "a", "EURUSD", "long", 1.1, 1.09, 0.05, 100000, 0.0001),
        *[_open_journal(tmp_path / name, name, "EURUSD", "long", 1.1, 1.09,
                        0.05, 100000, 0.0001) for name in ("held-b", "held-c", "held-d")],
        _open_journal(tmp_path / "candidate", "candidate", "EURUSD", "long", 1.1, 1.09,
                      0.05, 100000, 0.0001),
        _open_journal(tmp_path / "lag", "lag", "EURUSD", "short", 1.1, 1.12,
                      0.01, 100000, 0.0001),
    ]
    by_id = {j.path.parent.name: j for j in journals}
    for name in ("a", "held-b", "held-c", "held-d"):
        with by_id[name].connect(write=True) as db:
            trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
            trade.update(entry_time="2026-11-26T00:00:00Z", signal_time="2026-11-26T00:00:00Z")
            db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
    # A is exposed through execution state at t1 and only becomes a finished
    # ledger row at t3, matching the shadow runner's lifecycle.
    with by_id["a"].connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
    for name in ("candidate", "lag"):
        with by_id[name].connect(write=True) as db:
            db.execute("DELETE FROM ledger WHERE kind='trades'")
    lag_journal = by_id["lag"]
    for journal in journals:
        _set_pipeline_as_of(journal, "2026-11-26T00:01:00Z")
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_positions": 4,
                            "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "max_usd_notional_x": 100,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", journals)
    def expose(journal, position, as_of):
        with journal.connect(write=True) as db:
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            execution = status.setdefault("execution", {})
            execution["position"] = position
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
        _set_pipeline_as_of(journal, as_of)

    a_position = {"trade_id": 7, "direction": "long", "entry_time": "2026-11-26T00:00:00Z",
                  "signal_time": "2026-11-26T00:00:00Z", "entry_price": 1.1, "lots": 0.05,
                  "initial_stop": 1.09, "stop": 1.09, "symbol": "EURUSD"}
    expose(by_id["a"], a_position, "2026-11-26T00:01:00Z")
    initial = account.advance(now="2026-11-26T00:01:00Z")
    assert len(initial["state"]["positions"]) == 4
    candidate_position = {"trade_id": 7, "direction": "long", "entry_time": "2026-11-26T00:01:00Z",
                          "signal_time": "2026-11-26T00:01:00Z", "entry_price": 1.1, "lots": 0.05,
                          "initial_stop": 1.09, "stop": 1.09, "symbol": "EURUSD"}
    for journal in journals:
        expose(journal, candidate_position if journal is by_id["candidate"] else
               (a_position if journal is by_id["a"] else None),
               "2026-11-26T00:01:00Z" if lagged and journal is lag_journal else "2026-11-26T00:02:00Z")
    if lagged:
        first = account.advance(now="2026-11-26T00:02:00Z")
        assert len(first["state"]["positions"]) == 4
        assert not any(row[1] == "candidate" for row in first["decisions"])
        assert "candidate:trade:7:entry" in first["state"].get("blocked_signals", {})
    elif not lagged:
        at_two = account.advance(now="2026-11-26T00:02:00Z")
        assert next(row for row in at_two["decisions"] if row[1] == "candidate")[5] == "max_positions"

    finished_a = {**a_position, "exit_time": "2026-11-26T00:02:00Z",
                  "exit_signal_time": "2026-11-26T00:02:00Z", "exit_price": 1.1,
                  "exit_reason": "signal_close", "exit_lots": 0.05, "pnl_usd": 0.0}
    with by_id["a"].connect(write=True) as db:
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(finished_a),))
    for journal in journals:
        expose(journal, candidate_position if journal is by_id["candidate"] else
               (None if journal is by_id["a"] else None),
               "2026-11-26T00:01:00Z" if lagged and journal is lag_journal else "2026-11-26T00:03:00Z")
    if lagged:
        delayed = account.advance(now="2026-11-26T00:03:00Z")
        assert len(delayed["state"]["positions"]) == 4
        expose(lag_journal, None, "2026-11-26T00:04:00Z")
        for journal in journals:
            if journal is not lag_journal:
                _set_pipeline_as_of(journal, "2026-11-26T00:04:00Z")
    else:
        at_three = account.advance(now="2026-11-26T00:03:00Z")
        assert len(at_three["state"]["positions"]) == 3
        for journal in journals:
            _set_pipeline_as_of(journal, "2026-11-26T00:04:00Z")
    recovered = account.advance(now="2026-11-26T00:04:00Z")
    candidate = next(row for row in recovered["decisions"] if row[1] == "candidate")
    close = next(row for row in recovered["fills"] if row[1] == "a" and row[4] == "exit")
    assert candidate[5] == "max_positions"
    assert close[4] == "exit"
    assert len(recovered["state"]["positions"]) == 3
    assert not any(row[1] == "candidate" and row[4] == "entry" for row in recovered["fills"])
    assert account.compare(tmp_path / "slot-order-replay.sqlite3")["equal"]


@pytest.mark.parametrize("checkpoint", ["before_reservation", "after_reservation", "before_fill",
                                         "after_fill", "before_ack", "after_ack"])
@pytest.mark.parametrize("source_available", [True, False], ids=["same-source", "source-absent"])
def test_account_recovers_each_durable_decision_checkpoint(tmp_path, checkpoint, source_available):
    def crash_fixture(path):
        journal = _journal(path)
        # Sole usable quote is the entry close, with a real bid/ask spread.
        with journal.connect(write=True) as db:
            trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
            trade.update(entry_time="2026-11-26T00:04:00Z", entry_price=1.1001)
            trade.pop("entry_order", None)
            for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "exit_lots",
                          "pnl_usd", "balance_after", "partial_exits", "modifications"):
                trade.pop(field, None)
            db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
            db.execute("DELETE FROM ledger WHERE kind='orders'")
            db.execute("DELETE FROM bars WHERE time != ?", (pd.Timestamp("2026-11-26T00:04:00Z").value,))
        return journal

    journal = crash_fixture(tmp_path / "paper")
    readers = [sqlite3.connect(journal.path.resolve().as_uri() + "?mode=ro", uri=True)]
    for reader in readers:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM bars").fetchone()
    before_hashes = _shadow_file_hashes(tmp_path)
    entry_did = hashlib.sha256(b"portfolio-1:paper:trade:7:entry").hexdigest()
    fired = False

    def crash(label, _decision_id):
        nonlocal fired
        if label == checkpoint and _decision_id == entry_did and not fired:
            fired = True
            raise RuntimeError("injected crash")

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_usd_notional_x": 50,
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 53},
                            "database": str(tmp_path / "account.sqlite3")})
    uninterrupted_cfg = cfg
    uninterrupted = Account(uninterrupted_cfg, tmp_path / "uninterrupted.sqlite3", [journal])
    uninterrupted_status = uninterrupted.advance(now="2026-11-26T00:07:00Z")
    if not source_available:
        uninterrupted.journals = []
    uninterrupted_status = uninterrupted.advance(now="2026-11-26T00:08:00Z")
    first = Account(cfg, tmp_path / "account.sqlite3", [journal], fault=crash)
    with pytest.raises(RuntimeError, match="injected crash"):
        first.advance(now="2026-11-26T00:07:00Z")
    assert fired
    assert _shadow_file_hashes(tmp_path) == before_hashes
    recovered = Account(cfg, tmp_path / "account.sqlite3", [journal] if source_available else [])
    status = recovered.advance(now="2026-11-26T00:08:00Z")
    assert _shadow_file_hashes(tmp_path) == before_hashes
    keys = [(row[1], row[2]) for row in status["decisions"]]
    assert len(keys) == len(set(keys))
    entry_fills = [row for row in status["fills"] if row[2] == "7" and row[4] == "entry"]
    assert len(entry_fills) == 1
    entry_decisions = [row for row in status["decisions"] if row[2] == "trade:7:entry"]
    assert len(entry_decisions) == 1 and entry_decisions[0][4] == "acknowledged"
    assert status["state"]["marks"]
    assert status["state"]["equity"] == pytest.approx(9998.5)
    replay_status = recovered.replay(tmp_path / "replay.sqlite3")
    assert status["state"] == uninterrupted_status["state"] == replay_status["state"]
    for snapshot in (status, uninterrupted_status, replay_status):
        assert snapshot["state"]["equity"] == pytest.approx(9998.5)
        assert snapshot["state"]["marks"] == status["state"]["marks"]
        assert snapshot["state"]["positions"] == status["state"]["positions"]
    for reader in readers:
        reader.close()


@pytest.mark.parametrize(("checkpoint", "control"), [
    ("before_reservation", "halt"), ("after_reservation", "halt"), ("before_fill", "halt"),
    ("after_fill", "halt"), ("before_ack", "halt"), ("after_ack", "halt"),
    ("before_reservation", "resume"), ("before_reservation", "exclude"),
])
def test_crash_recovery_control_order_matches_replay(tmp_path, checkpoint, control):
    journal = _open_journal(tmp_path / "paper", "paper", "EURUSD", "long", 1.1, 1.09,
                            0.05, 100000, 0.0001)
    with journal.connect(write=True) as db:
        trade = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        trade.update(entry_time="2026-11-26T00:04:00Z", signal_time="2026-11-26T00:04:00Z")
        for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "exit_lots",
                      "pnl_usd", "balance_after", "partial_exits", "modifications"):
            trade.pop(field, None)
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
    decision_id = hashlib.sha256(b"portfolio-1:paper:trade:7:entry").hexdigest()
    fired = False

    def crash(label, did):
        nonlocal fired
        if label == checkpoint and did == decision_id and not fired:
            fired = True
            raise RuntimeError("injected crash")

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal], fault=crash)
    if control == "resume":
        account.halt(now="2026-11-26T00:06:00Z")
    with pytest.raises(RuntimeError, match="injected crash"):
        account.advance(now="2026-11-26T00:07:00Z")
    assert fired
    interrupted = account.status()
    pending_payload = None
    if checkpoint != "before_reservation":
        matching = [r for r in interrupted["reservations"] if r[1] == "paper" and r[2] == "trade:7:entry"]
        assert len(matching) == 1
        expected_phase = "consumed" if checkpoint == "after_ack" else "unknown"
        assert matching[0][3] == expected_phase
        pending_payload = matching[0][4]
    recovered = Account(cfg, tmp_path / "account.sqlite3", [journal])
    if control == "halt":
        recovered.halt(now="2026-11-26T00:07:30Z")
    elif control == "resume":
        recovered.resume(now="2026-11-26T00:07:30Z")
    else:
        recovered.exclude("paper", now="2026-11-26T00:07:30Z")
    status = recovered.advance(now="2026-11-26T00:08:00Z")
    entry_fills = [r for r in status["fills"] if r[1] == "paper" and r[2] == "7" and r[4] == "entry"]
    assert len(entry_fills) == (0 if control == "resume" else 1)
    entry_decisions = [r for r in status["decisions"] if r[1] == "paper" and r[2] == "trade:7:entry"]
    assert len(entry_decisions) == 1 and entry_decisions[0][0] == decision_id
    assert entry_decisions[0][5] == ("halted" if control == "resume" else "accepted")
    assert entry_decisions[0][4] == "acknowledged"
    if control == "halt":
        assert status["state"]["halted"] is True
    else:
        assert status["state"]["halted"] is False
    if control == "exclude":
        assert status["state"]["included"]["paper"] is False
    if checkpoint != "before_reservation" and control != "resume":
        final_reservation = [r for r in status["reservations"]
                             if r[1] == "paper" and r[2] == "trade:7:entry"]
        assert len(final_reservation) == 1 and final_reservation[0][3] == "consumed"
        assert final_reservation[0][4] == pending_payload
    assert recovered.compare(tmp_path / "control-replay.sqlite3")["equal"] is True


def _rule_cfg(**overrides):
    values = {"enabled": True, "initial_balance": 10000, "max_trade_risk_pct": 100,
              "max_open_risk_pct": 100, "daily_loss_pct": 50, "max_drawdown_pct": 50,
              "max_positions": 10, "max_usd_notional_x": 3,
              "risk_buffer_pips": {"EURUSD": 0.0, "XAUUSD": 0.0}}
    values.update(overrides)
    return Config.from_dict(values)


def _intent(symbol="EURUSD", direction="long", price=1.1, stop=1.099,
            lots=0.1, contract=100000, pip=0.0001, signal_ns=100):
    return Intent("open", symbol, direction, price, stop, lots, contract, pip, signal_ns)


def _market(ns=100, recv=None, reliable=True, ready=True):
    return Market(ns, ns if recv is None else recv, reliable, ready)


def _state(**changes):
    values = dict(equity=10000, day_start_equity=10000, peak_equity=10000,
                  holdings=Holding(), recovery_ready=True)
    values.update(changes)
    return RiskState(**values)


def test_usd_notional_limits_are_bucketed_by_usd_direction():
    cfg = _rule_cfg(max_usd_notional_x=3)
    eur_long = _intent("EURUSD", "long", 1.1, 1.09, 0.15, 100000)
    gold_long = _intent("XAUUSD", "long", 2000, 1990, 0.07, 100)
    short_usd = _intent("EURUSD", "short", 1.1, 1.11, 0.1, 100000)
    first = decide(_state(), eur_long, _market(), cfg)
    combined = decide(_state(holdings=Holding(count=1, usd_short=first.usd_notional)),
                      gold_long, _market(), cfg)
    independent = decide(_state(holdings=Holding(count=1, usd_short=first.usd_notional)),
                         short_usd, _market(), cfg)
    assert first.accepted
    assert first.usd_notional == pytest.approx(16500)
    assert "usd_short_exposure" in combined.reasons
    assert independent.accepted


@pytest.mark.parametrize(("state", "intent", "market", "expected"), [
    (_state(halted=True), _intent(), _market(), "halted"),
    (_state(recovery_ready=False), _intent(), _market(), "recovery_pending"),
    (_state(), _intent(stop=None), _market(), "invalid_data"),
    (_state(), _intent("UNKNOWN"), _market(), "unknown_symbol"),
    (_state(), _intent(), _market(ready=False), "market_unavailable"),
    (_state(), _intent(), _market(ns=181_000_000_000, recv=0), "market_stale"),
    (_state(), _intent(signal_ns=0), _market(ns=600_000_000_000), "signal_expired"),
    (_state(day_start_equity=11000), _intent(), _market(), "daily_loss_limit"),
    (_state(peak_equity=12000), _intent(), _market(), "max_drawdown"),
    (_state(holdings=Holding(count=10)), _intent(), _market(), "max_positions"),
    (_state(), _intent(stop=1.099, lots=2), _market(), "single_trade_risk"),
    (_state(holdings=Holding(open_risk_usd=9999)), _intent(), _market(), "total_open_risk"),
])
def test_rule_reason_codes(state, intent, market, expected):
    decision = decide(state, intent, market, _rule_cfg(stale_minutes=3, signal_ttl_minutes=5,
                                                        daily_loss_pct=3, max_drawdown_pct=15,
                                                        max_trade_risk_pct=1, max_open_risk_pct=1))
    assert expected in decision.reasons


def test_all_rule_hits_keep_the_documented_reason_priority():
    cfg = _rule_cfg(max_trade_risk_pct=1, max_open_risk_pct=1, daily_loss_pct=3,
                    max_drawdown_pct=15, max_positions=4, max_usd_notional_x=1,
                    signal_ttl_minutes=5, stale_minutes=3)
    state = _state(equity=1000, day_start_equity=1100, peak_equity=1200,
                   halted=True, recovery_ready=False,
                   holdings=Holding(count=4, open_risk_usd=1000, usd_short=100000))
    intent = _intent(price=1.1, stop=1.0, lots=1, signal_ns=0)
    market = _market(ns=600_000_000_000, recv=0)
    decision = decide(state, intent, market, cfg)
    assert decision.reasons == (
        "halted", "recovery_pending", "market_stale", "signal_expired",
        "daily_loss_limit", "max_drawdown", "max_positions", "single_trade_risk",
        "total_open_risk", "usd_short_exposure",
    )


def test_reduce_release_and_protective_actions_are_unconditional():
    cfg = _rule_cfg()
    for kind in ("reduce", "release", "protective"):
        intent = Intent(kind, "UNKNOWN", "invalid", float("nan"), None, 0, 0, 0, -1)
        decision = decide(_state(halted=True), intent, _market(ready=False), cfg)
        assert decision.accepted


@pytest.mark.parametrize(("field", "value"), [
    ("enabled", "true"),
    ("initial_balance", True),
    ("initial_balance", "10000"),
    ("initial_balance", float("inf")),
    ("max_trade_risk_pct", -1),
    ("max_open_risk_pct", float("nan")),
    ("stale_minutes", -1),
    ("signal_ttl_minutes", -1),
    ("max_positions", True),
    ("risk_buffer_pips", {"EURUSD": -0.1}),
])
def test_account_config_rejects_invalid_values(field, value):
    with pytest.raises(ValueError):
        Config.from_dict({field: value})


@pytest.mark.parametrize("values", [
    {"unexpected": 1, 7: 2},
    {"priority": ["Risk Pipe"]},
    {"priority": ["UPPERCASE"]},
])
def test_account_config_uses_value_errors_and_shadow_pipeline_ids(values):
    with pytest.raises(ValueError):
        Config.from_dict(values)


def test_cli_compare_returns_nonzero_after_account_state_tampering(tmp_path, monkeypatch, capsys):
    from fx.data import config as data_config
    from fx.risk import cli

    root = tmp_path / "project"
    root.mkdir()
    db_path = root / "account.sqlite3"
    settings = {"risk_account": {"enabled": True, "database": "account.sqlite3"},
                "shadow": {"directory": "shadow"}}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr(data_config, "ROOT", root)
    ConfigInstance = Config.from_settings(settings)
    Account(ConfigInstance, db_path, []).halt(now="2026-11-26T00:00:00Z")
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE state SET value='9999' WHERE key='equity'")
    args = Namespace(risk_action="compare", database=None, shadow_dir=None)
    with pytest.raises(SystemExit) as err:
        cli.command(args)
    assert err.value.code == 1
    assert "不一致" in capsys.readouterr().out


def test_disabled_cli_does_not_create_account_file(tmp_path, monkeypatch, capsys):
    from fx.data import config as data_config
    from fx.risk import cli

    monkeypatch.setattr(data_config, "settings", lambda: {"risk_account": {"enabled": False,
                                                                             "database": "no-create.sqlite3"}})
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    cli.command(Namespace(risk_action="status", advance=False, database=None, shadow_dir=None))
    assert "未建立或修改" in capsys.readouterr().out
    assert not (tmp_path / "no-create.sqlite3").exists()


def _shadow_file_hashes(root):
    root = Path(root)
    files = sorted(p for p in root.rglob("*") if p.is_file() and
                   (p.name == "ledger.sqlite3" or p.name in {"ledger.sqlite3-wal", "ledger.sqlite3-shm"}))
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


@pytest.mark.parametrize(("case", "expected"), [
    ("ledger_basename", "檔名 ledger.sqlite3"),
    ("configured_root", "設定的影子賬本目錄"),
    ("selected_root", "設定的影子賬本目錄"),
    ("shadow_schema", "策略影子賬本"),
    ("symlink", "符號連結"),
])
def test_r4_cli_refuses_shadow_database_targets_before_write(tmp_path, monkeypatch, capsys, case, expected):
    from fx.data import config as data_config
    from fx.risk import cli

    root = tmp_path / "project"
    configured = root / "configured-shadow"
    selected = root / "selected-shadow"
    configured.mkdir(parents=True)
    selected.mkdir()
    journal = _journal(configured / "original")
    protected_file = journal.path
    alternate = root / "elsewhere" / "account.sqlite3"
    alternate.parent.mkdir()
    if case == "ledger_basename":
        target = alternate.parent / "ledger.sqlite3"
        args_shadow = str(selected)
    elif case == "configured_root":
        target = configured / "original" / "account.sqlite3"
        args_shadow = str(selected)
    elif case == "selected_root":
        target = selected / "original" / "account.sqlite3"
        (selected / "original").mkdir()
        target.write_bytes(protected_file.read_bytes())
        args_shadow = str(selected)
    elif case == "shadow_schema":
        target = alternate
        target.write_bytes(protected_file.read_bytes())
        args_shadow = str(selected)
    else:
        target = root / "account-link.sqlite3"
        target.symlink_to(protected_file)
        args_shadow = str(selected)

    settings = {"risk_account": {"enabled": True, "database": str(target)},
                "shadow": {"directory": "configured-shadow"}}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr(data_config, "ROOT", root)
    before = _shadow_file_hashes(configured)
    target_bytes = target.read_bytes() if target.exists() else None
    args = Namespace(risk_action="status", advance=True, database=str(target), shadow_dir=args_shadow)
    with pytest.raises(SystemExit) as exc:
        cli.command(args)
    assert exc.value.code != 0
    assert "組合模擬帳戶" in str(exc.value)
    assert expected in str(exc.value)
    assert _shadow_file_hashes(configured) == before
    if target_bytes is not None and not target.is_symlink():
        assert target.read_bytes() == target_bytes
    assert not (root / "risk-account.sqlite3").exists()


def test_store_defaults_to_configured_shadow_root(tmp_path, monkeypatch):
    from fx.data import config as data_config
    from fx.risk.store import Store

    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    monkeypatch.setattr(data_config, "settings", lambda: {"shadow": {"directory": "protected-shadow"}})
    target = tmp_path / "protected-shadow" / "pipeline" / "account.sqlite3"
    with pytest.raises(ValueError, match="設定的影子賬本目錄"):
        Store(target)
    assert not target.exists()


def test_store_rejects_shadow_schema_committed_only_in_wal_without_touching_files(tmp_path):
    from fx.risk.store import Store

    target = tmp_path / "account.sqlite3"
    db = sqlite3.connect(target)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE pipeline (id INTEGER)")
        db.execute("CREATE TABLE bars (id INTEGER)")
        db.execute("CREATE TABLE ledger (id INTEGER)")
        db.commit()
        assert Path(str(target) + "-wal").exists()
        files = [target, Path(str(target) + "-wal"), Path(str(target) + "-shm")]
        before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in files if path.exists()}
        with pytest.raises(ValueError, match="策略影子賬本"):
            Store(target, protected_roots={tmp_path / "unrelated-shadow"})
        after = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in files if path.exists()}
        assert after == before
    finally:
        db.close()


def test_recovery_finishes_linked_order_group_before_competing_same_close_entry(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        original = json.loads(db.execute(
            "SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        linked = {**original, "trade_id": 100, "entry_time": "2026-11-26T00:04:00Z",
                  "signal_time": "2026-11-26T00:03:00Z",
                  "entry_order": {"order_id": 1, "kind": "limit", "price": 1.1,
                                  "signal_time": "2026-11-26T00:03:00Z",
                                  "placed_time": "2026-11-26T00:04:00Z"}}
        independent = {**original, "trade_id": 50, "entry_time": "2026-11-26T00:04:00Z",
                       "signal_time": "2026-11-26T00:03:00Z"}
        for trade in (linked, independent):
            for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "pnl_usd",
                          "balance_after", "exit_lots", "partial_exits", "modifications"):
                trade.pop(field, None)
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(linked),))
        db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(independent),))
        order = {"order_id": 1, "kind": "limit", "direction": "long", "price": 1.1,
                 "stop": 1.09, "target": None, "size_factor": 1.0,
                 "signal_time": "2026-11-26T00:03:00Z", "placed_time": "2026-11-26T00:04:00Z",
                 "expire_bars": 5, "status": "filled", "end_time": "2026-11-26T00:04:00Z",
                 "end_signal_time": "2026-11-26T00:04:00Z", "note": None, "trade_id": 100}
        db.execute("DELETE FROM ledger WHERE kind='orders'")
        db.execute("INSERT INTO ledger VALUES('orders',0,?)", (encode(order),))

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000, "max_positions": 1,
                            "max_trade_risk_pct": 10, "max_open_risk_pct": 20,
                            "max_usd_notional_x": 100,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
                            "database": str(tmp_path / "account.sqlite3")})
    parent_id = hashlib.sha256(b"portfolio-1:paper:order:1:place").hexdigest()
    fired = False

    def crash(label, decision_id):
        nonlocal fired
        if label == "after_ack" and decision_id == parent_id and not fired:
            fired = True
            raise RuntimeError("injected crash")

    account = Account(cfg, tmp_path / "account.sqlite3", [journal], fault=crash)
    with pytest.raises(RuntimeError, match="injected crash"):
        account.advance(now="2026-11-26T00:06:30Z")
    recovered = Account(cfg, tmp_path / "account.sqlite3", [journal])
    status = recovered.advance(now="2026-11-26T00:06:30Z")
    assert fired
    by_signal = {row[2]: row for row in status["decisions"]}
    assert by_signal["trade:100:entry"][5] == "accepted"
    assert by_signal["trade:50:entry"][5] == "max_positions"
    with sqlite3.connect(tmp_path / "account.sqlite3") as db:
        pre_risk, = db.execute("SELECT pre_risk FROM decisions WHERE signal_id='trade:50:entry'").fetchone()
    pre_risk = json.loads(pre_risk)
    assert pre_risk["holdings"]["count"] == 1
    assert pre_risk["holdings"]["open_risk_usd"] == pytest.approx(15.0)
    assert len([row for row in status["fills"] if row[2] == "100" and row[4] == "entry"]) == 1
    assert recovered.compare(tmp_path / "replay.sqlite3")["equal"] is True


def test_covered_skip_without_portfolio_mark_does_not_let_later_exit_revisit_entry(tmp_path):
    journal = _open_journal(tmp_path / "paper", "paper", "EURUSD", "long",
                            1.1, 1.09, 0.05, 100000, 0.0001)
    candidate_journal = _open_journal(tmp_path / "candidate", "candidate", "EURUSD", "short",
                                      1.1, 1.11, 0.05, 100000, 0.0001)
    lag_journal = _open_journal(tmp_path / "lag", "lag", "EURUSD", "short",
                                1.1, 1.11, 0.05, 100000, 0.0001)
    with lag_journal.connect(write=True) as db:
        db.execute("DELETE FROM ledger WHERE kind='trades'")
    with journal.connect(write=True) as db:
        original = json.loads(db.execute(
            "SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        existing = {**original, "trade_id": 10, "entry_time": "2026-11-26T00:00:00Z",
                    "signal_time": "2026-11-26T00:00:00Z", "exit_time": "2026-11-26T00:02:00Z",
                    "exit_signal_time": "2026-11-26T00:01:00Z", "exit_price": 1.1,
                    "exit_reason": "signal_close", "pnl_usd": 0, "balance_after": 10000}
        for trade in (existing,):
            trade.pop("partial_exits", None)
            trade.pop("modifications", None)
        db.execute("DELETE FROM ledger WHERE kind='trades'")
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(existing),))
        # Close t=00:02 is source-confirmed empty, but the existing position has
        # no portfolio quote there. Later closes and the exit are all present.
        db.execute("DELETE FROM bars WHERE time=?", (pd.Timestamp("2026-11-26T00:01:00Z").value,))
        db.execute("DELETE FROM skips")
        db.execute("INSERT INTO skips VALUES(?,?,?)", (
            pd.Timestamp("2026-11-26T00:02:00Z").value,
            pd.Timestamp("2026-11-26T00:02:00Z").value,
            encode({"start": "2026-11-26T00:02:00Z", "end": "2026-11-26T00:02:00Z",
                    "reason": "source_empty"})))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:03:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    _set_pipeline_as_of(lag_journal, "2026-11-26T00:01:00Z")

    with candidate_journal.connect(write=True) as db:
        candidate = json.loads(db.execute(
            "SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        candidate.update(trade_id=11, entry_time="2026-11-26T00:01:00Z",
                         signal_time="2026-11-26T00:01:00Z")
        for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "pnl_usd",
                      "balance_after", "exit_lots", "partial_exits", "modifications"):
            candidate.pop(field, None)
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(candidate),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:03:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z",
                            "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [journal, candidate_journal, lag_journal])
    pending = account.advance(now="2026-11-26T00:03:00Z")
    assert "candidate:trade:11:entry" in pending["state"]["blocked_signals"]
    _set_pipeline_as_of(lag_journal, "2026-11-26T00:03:00Z")
    first = account.advance(now="2026-11-26T00:03:00Z")
    decision = next(row for row in first["decisions"] if row[2] == "trade:11:entry")
    assert decision[5] == "market_unavailable"
    assert not first["state"].get("positions")
    repeated = account.advance(now="2026-11-26T00:03:00Z")
    assert repeated["decisions"] == first["decisions"]
    assert account.compare(tmp_path / "covered-skip-replay.sqlite3")["equal"] is True


def test_deferred_pre_midnight_entry_uses_old_day_daily_lock_then_next_day_resets(tmp_path):
    loss = _open_journal(tmp_path / "loss", "loss", "EURUSD", "long",
                         1.1, 1.09, 0.05, 100000, 0.0001)
    candidate = _open_journal(tmp_path / "candidate", "candidate", "EURUSD", "short",
                              1.1, 1.11, 0.05, 100000, 0.0001)
    lag = _open_journal(tmp_path / "lag", "lag", "EURUSD", "short",
                        1.1, 1.11, 0.05, 100000, 0.0001)

    def shift_loss_journal_to_late_day():
        offset = pd.Timedelta(hours=23, minutes=50)
        with loss.connect(write=True) as db:
            bars = db.execute("SELECT time,row FROM bars ORDER BY time").fetchall()
            db.execute("DELETE FROM bars")
            for raw_time, raw in bars:
                stamp = pd.Timestamp(raw_time, unit="ns", tz="UTC") + offset
                bar = json.loads(raw)
                bar["time"] = stamp.isoformat()
                bar["recv_time"] = (stamp + pd.Timedelta(seconds=2)).isoformat()
                db.execute("INSERT INTO bars VALUES(?,?)", (stamp.value, encode(bar)))
            trade = json.loads(db.execute(
                "SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
            trade.update(signal_time="2026-11-26T23:50:00Z", entry_time="2026-11-26T23:51:00Z",
                         exit_signal_time="2026-11-26T23:52:00Z", exit_time="2026-11-26T23:53:00Z",
                         pnl_usd=-500.0, balance_after=9500.0)
            db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(trade),))
            db.execute("DELETE FROM ledger WHERE kind='orders'")
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            status["as_of"] = "2026-11-26T23:54:00Z"
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    shift_loss_journal_to_late_day()
    for journal in (candidate, lag):
        _set_pipeline_as_of(journal, "2026-11-26T23:54:00Z")

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T23:45:00Z", "daily_loss_pct": 3,
                            "max_trade_risk_pct": 20, "max_open_risk_pct": 100,
                            "max_usd_notional_x": 100,
                            "database": str(tmp_path / "account.sqlite3")})
    account = Account(cfg, tmp_path / "account.sqlite3", [loss, candidate, lag])
    locked = account.advance(now="2026-11-26T23:54:00Z")
    assert locked["state"]["daily_locked"] is True
    assert locked["state"]["day"] == "2026-11-26"

    # The signal arrives during a lagged interval just before midnight. It is
    # still timely at recovery, so the rejection must come from the old day lock.
    with candidate.connect(write=True) as db:
        base = json.loads(db.execute(
            "SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        old = {**base, "trade_id": 20, "signal_time": "2026-11-26T23:58:00Z",
               "entry_time": "2026-11-26T23:58:00Z"}
        new = {**base, "trade_id": 21, "signal_time": "2026-11-27T00:00:00Z",
               "entry_time": "2026-11-27T00:00:00Z"}
        for trade in (old, new):
            for field in ("exit_time", "exit_price", "exit_reason", "exit_signal_time", "pnl_usd",
                          "balance_after", "exit_lots", "partial_exits", "modifications"):
                trade.pop(field, None)
        db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(old),))
        db.execute("INSERT INTO ledger VALUES('trades',2,?)", (encode(new),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T23:58:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    lagged = account.advance(now="2026-11-26T23:59:00Z")
    assert not any(row[2] == "trade:20:entry" for row in lagged["decisions"])

    # Supply the missing source bars through 00:02 and recover both channels.
    for journal in (loss, candidate, lag):
        for minute in (55, 56, 57, 58, 59):
            _append_bar_and_advance(journal, f"2026-11-26T23:{minute:02d}:00Z")
        _append_bar_and_advance(journal, "2026-11-27T00:00:00Z",
                                confirmed_through="2026-11-27T00:01:00Z")
    recovered = account.advance(now="2026-11-27T00:01:00Z")
    by_signal = {row[2]: row for row in recovered["decisions"]}
    assert by_signal["trade:20:entry"][5] == "daily_loss_limit"
    assert by_signal["trade:21:entry"][5] == "accepted"
    assert recovered["state"]["day"] == "2026-11-27"
    assert recovered["state"]["daily_locked"] is False
    assert account.compare(tmp_path / "midnight-recovery-replay.sqlite3")["equal"] is True


@pytest.mark.parametrize("eur_ask", [1.0990, 1.1010])
def test_unreliable_existing_eurusd_mark_cannot_change_cross_channel_entry(tmp_path, eur_ask):
    eur = _open_journal(tmp_path / "eur", "a", "EURUSD", "short", 1.1000, 1.1100,
                        .20, 100000, .0001)
    gold = _open_journal(tmp_path / "gold", "b", "XAUUSD", "short", 2017.5, 2027.5,
                         .04, 100, .1)
    _set_trade_entry(eur, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    _set_trade_entry(gold, entry_time="2026-11-26T00:02:00Z",
                     signal_time="2026-11-26T00:01:00Z", price=2017.5, stop=2027.5)
    _set_quote_quality(eur, 2, reliable=False, bid=eur_ask - .0001, ask=eur_ask)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    entry = next(row for row in result["decisions"] if row[1] == "b" and row[2] == "trade:7:entry")
    with sqlite3.connect(db_path) as db:
        pre_raw, reason, reasons_raw, payload_raw = db.execute(
            "SELECT pre_risk,first_reason,reasons,payload FROM decisions WHERE channel='b' "
            "AND signal_id='trade:7:entry'").fetchone()
    pre = json.loads(pre_raw)
    payload = json.loads(payload_raw)
    assert pre["equity"] == pytest.approx(9998.0)
    assert reason == entry[5] == "market_unavailable"
    assert "market_unavailable" in json.loads(reasons_raw)
    assert not [row for row in result["fills"] if row[1] == "b" and row[2] == "7"]
    assert payload["market"]["reliable"] is True  # B's own quote is sound.
    assert [(q["owner"], q["symbol"], q["reason"]) for q in payload["affected_quotes"]] == [
        ("a", "EURUSD", "unreliable")
    ]
    assert account.compare(tmp_path / "unreliable-replay.sqlite3")["equal"] is True


@pytest.mark.parametrize("bad_ask", [1.4, .9], ids=["would-hit-daily-loss", "would-raise-peak"])
def test_unreliable_existing_mark_does_not_trip_daily_lock_and_valid_mark_recovers(tmp_path, bad_ask):
    eur = _open_journal(tmp_path / "eur", "a", "EURUSD", "short", 1.1000, 1.1100,
                        .20, 100000, .0001)
    gold = _open_journal(tmp_path / "gold", "b", "XAUUSD", "short", 2017.5, 2027.5,
                         .04, 100, .1)
    _set_trade_entry(eur, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    _set_trade_entry(gold, entry_time="2026-11-26T00:02:00Z",
                     signal_time="2026-11-26T00:01:00Z", price=2017.5, stop=2027.5)
    _set_quote_quality(eur, 2, reliable=False, bid=bad_ask - .0001, ask=bad_ask)
    _set_quote_quality(eur, 3, reliable=True, bid=1.0989, ask=1.0990)
    _set_trade_entry_with_trade_id(gold, trade_id=8, entry_time="2026-11-26T00:03:00Z",
                                   signal_time="2026-11-26T00:02:00Z", price=2017.5, stop=2027.5)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    account = Account(cfg, tmp_path / "account.sqlite3", [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    decisions = {(row[1], row[2]): row for row in result["decisions"]}
    assert decisions[("b", "trade:7:entry")][5] == "market_unavailable"
    assert decisions[("b", "trade:8:entry")][5] == "accepted"
    with sqlite3.connect(tmp_path / "account.sqlite3") as db:
        first_pre = json.loads(db.execute(
            "SELECT pre_risk FROM decisions WHERE channel='b' "
            "AND signal_id='trade:7:entry'").fetchone()[0])
    assert first_pre["equity"] == pytest.approx(9998.0)
    assert first_pre["peak_equity"] == pytest.approx(10000.0)
    assert first_pre["daily_locked"] is False
    assert result["state"]["daily_locked"] is False
    assert any(row[1] == "b" and row[2] == "8" and row[4] == "entry" for row in result["fills"])
    assert account.compare(tmp_path / "unreliable-recovery-replay.sqlite3")["equal"] is True


@pytest.mark.parametrize(("eur_recv", "expected", "quote_reason"), [
    ("2026-11-26T00:03:00Z", "market_unavailable", "stale"),
    ("2026-11-26T00:03:01Z", "accepted", None),
    ("2026-11-26T00:03:30Z", "accepted", None),
])
def test_existing_mark_freshness_uses_receive_time_at_three_minute_boundary(
        tmp_path, eur_recv, expected, quote_reason):
    eur = _open_journal(tmp_path / "eur", "a", "EURUSD", "short", 1.1000, 1.1100,
                        .20, 100000, .0001)
    gold = _open_journal(tmp_path / "gold", "b", "XAUUSD", "short", 2017.5, 2027.5,
                         .04, 100, .1)
    _set_trade_entry(eur, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    _set_trade_entry(gold, entry_time="2026-11-26T00:05:01Z",
                     signal_time="2026-11-26T00:04:01Z", price=2017.5, stop=2027.5)
    # The raw 00:05:01 bars close at 00:06:01. A receives its quote at 00:03:xx;
    # B receives its own quote at 00:06:01.
    for minute in (5, 6):
        _append_bar_and_advance(eur, f"2026-11-26T00:{minute:02d}:00Z",
                                confirmed_through="2026-11-26T00:07:00Z")
    _append_bar_and_advance(eur, "2026-11-26T00:05:01Z", confirmed_through="2026-11-26T00:07:00Z")
    with eur.connect(write=True) as db:
        old_time = pd.Timestamp("2026-11-26T00:05:01Z").value
        quote = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (old_time,)).fetchone()[0])
        quote.update(recv_time=eur_recv, reliable=True, bid_close=1.0989, ask_close=1.0990)
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(quote), old_time))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:07:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    for minute in (5, 6):
        _append_bar_and_advance(gold, f"2026-11-26T00:{minute:02d}:00Z",
                                confirmed_through="2026-11-26T00:07:00Z")
    _append_bar_and_advance(gold, "2026-11-26T00:05:01Z", confirmed_through="2026-11-26T00:07:00Z")
    with gold.connect(write=True) as db:
        mark_time = pd.Timestamp("2026-11-26T00:05:01Z").value
        bar = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (mark_time,)).fetchone()[0])
        bar["recv_time"] = "2026-11-26T00:06:01Z"
        bar["reliable"] = True
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(bar), mark_time))
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    entry = next(row for row in result["decisions"] if row[1] == "b" and row[2] == "trade:7:entry")
    with sqlite3.connect(db_path) as db:
        pre_raw, payload_raw = db.execute(
            "SELECT pre_risk,payload FROM decisions WHERE channel='b' AND signal_id='trade:7:entry'").fetchone()
        payload = json.loads(payload_raw)
    assert entry[5] == expected, payload
    if quote_reason:
        assert json.loads(pre_raw)["equity"] == pytest.approx(9998.0)
        assert [(q["owner"], q["symbol"], q["reason"]) for q in payload["affected_quotes"]] == [
            ("a", "EURUSD", quote_reason)
        ]
        assert not [row for row in result["fills"] if row[1] == "b" and row[2] == "7"]
    else:
        assert json.loads(pre_raw)["equity"] == pytest.approx(10020.0)
        assert payload["affected_quotes"] == []
        assert any(row[1] == "b" and row[2] == "7" and row[4] == "entry" for row in result["fills"])
    assert payload["decision_ns"] == pd.Timestamp("2026-11-26T00:06:01Z").value
    assert account.compare(tmp_path / "stale-mark-replay.sqlite3")["equal"] is True


def test_unreliable_quote_cannot_reprice_pending_reservation_for_new_entry(tmp_path):
    eur = _open_journal(tmp_path / "eur-order", "a", "EURUSD", "short", 1.1000, 1.1040,
                        .20, 100000, .0001)
    with eur.connect(write=True) as db:
        db.execute("DELETE FROM ledger")
        config = json.loads(db.execute("SELECT config FROM pipeline WHERE id=1").fetchone()[0])
        config["sizing"] = {"mode": "fixed", "lots": .20}
        db.execute("UPDATE pipeline SET config=? WHERE id=1", (encode(config),))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["execution"]["order"] = {
            "order_id": 9, "kind": "limit", "direction": "short", "price": 1.1,
            "stop": 1.104, "signal_time": "2026-11-26T00:00:00Z",
            "placed_time": "2026-11-26T00:01:00Z",
        }
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
    _set_quote_quality(eur, 3, reliable=False, bid=1.1009, ask=1.1010)
    gold = _open_journal(tmp_path / "gold-entry", "b", "XAUUSD", "short", 1998, 2008,
                         .04, 100, .1)
    _set_trade_entry(gold, entry_time="2026-11-26T00:03:00Z",
                     signal_time="2026-11-26T00:02:00Z", price=1998, stop=2008)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_usd_notional_x": 4})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    with sqlite3.connect(db_path) as db:
        pre_raw, reason, payload_raw = db.execute(
            "SELECT pre_risk,first_reason,payload FROM decisions WHERE channel='b' "
            "AND signal_id='trade:7:entry'").fetchone()
    payload = json.loads(payload_raw)
    assert reason == "market_unavailable"
    assert json.loads(pre_raw)["holdings"]["usd_long"] == pytest.approx(0)
    assert any(q["owner"] == "a" and q["symbol"] == "EURUSD"
               and q["reason"] == "unreliable" and q["kind"] == "reservation"
               for q in payload["affected_quotes"])
    assert any(row[1] == "a" and row[2] == "order:9:place" and row[5] == "accepted"
               for row in result["decisions"])
    assert not [row for row in result["fills"] if row[1] == "b" and row[2] == "7"]
    assert account.compare(tmp_path / "unreliable-reservation-replay.sqlite3")["equal"] is True


def test_unusable_quotes_do_not_block_channel_a_close_or_channel_b_reduction(tmp_path):
    eur = _open_journal(tmp_path / "eur", "a", "EURUSD", "short", 1.1000, 1.1040,
                        .20, 100000, .0001)
    gold = _open_journal(tmp_path / "gold", "b", "XAUUSD", "short", 2017.5, 2027.5,
                         .04, 100, .1)
    _set_trade_entry(eur, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    _set_trade_entry(gold, entry_time="2026-11-26T00:02:00Z",
                     signal_time="2026-11-26T00:01:00Z", price=2017.5, stop=2027.5)
    with eur.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row.update(exit_time="2026-11-26T00:04:00Z", exit_signal_time="2026-11-26T00:03:00Z",
                   exit_price=1.1000, exit_reason="signal_close", exit_lots=.20,
                   pnl_usd=0, balance_after=10000)
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
    with gold.connect(write=True) as db:
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind='trades' AND seq=0").fetchone()[0])
        row["partial_exits"] = [{"time": "2026-11-26T00:03:00Z",
                                 "signal_time": "2026-11-26T00:02:00Z", "lots": .01,
                                 "lots_after": .03, "price": 2017.5, "pnl_usd": 0}]
        db.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=0", (encode(row),))
    _set_quote_quality(eur, 3, reliable=False, bid=1.0999, ask=1.1001)
    _set_quote_quality(eur, 4, reliable=False, bid=1.0999, ask=1.1001)
    _set_quote_quality(gold, 3, reliable=False, bid=2017.4, ask=2017.6)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z", "max_usd_notional_x": 4})
    account = Account(cfg, tmp_path / "account.sqlite3", [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    decisions = {(row[1], row[2]): row for row in result["decisions"]}
    assert decisions[("a", "trade:7:exit")][5] == "accepted"
    assert decisions[("b", "trade:7:partial:1")][5] == "accepted"
    with sqlite3.connect(tmp_path / "account.sqlite3") as db:
        b_partial_pre = json.loads(db.execute(
            "SELECT pre_risk FROM decisions WHERE channel='b' "
            "AND signal_id='trade:7:partial:1'").fetchone()[0])
    assert b_partial_pre["holdings"]["count"] == 2
    assert "a:7" not in result["state"]["positions"]
    assert result["state"]["positions"]["b:7"]["lots"] == pytest.approx(.03)
    assert any(row[1] == "a" and row[2] == "7" and row[4] == "exit" for row in result["fills"])
    assert any(row[1] == "b" and row[2] == "7" and row[4] == "partial" for row in result["fills"])
    assert account.compare(tmp_path / "unusable-exits-replay.sqlite3")["equal"] is True


def test_persisted_carry_mark_survives_consecutive_unusable_closes_then_recovers(tmp_path):
    journal = _open_journal(tmp_path / "paper", "paper", "EURUSD", "short", 1.1000, 1.1040,
                            .20, 100000, .0001)
    _set_trade_entry(journal, entry_time="2026-11-26T00:00:00Z",
                     signal_time="2026-11-25T23:59:00Z", price=1.1000, stop=1.1040)
    # Entry is marked at close 00:01; the 00:02 close records a profitable,
    # validated ask that must survive three bad closes without being replaced.
    _set_quote_quality(journal, 1, reliable=True, bid=1.0989, ask=1.0990,
                       recv_time="2026-11-26T00:01:02Z")
    _set_quote_quality(journal, 2, reliable=False, bid=1.0989, ask=1.0990)
    _set_quote_quality(journal, 3, reliable=True, bid=1.0989, ask=1.0990,
                       recv_time="2026-11-26T00:00:00Z")
    missing_time = pd.Timestamp("2026-11-26T00:04:00Z").value
    with journal.connect(write=True) as db:
        missing_bar = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (missing_time,)).fetchone()[0])
        missing_bar.pop("bid_close", None)
        missing_bar.pop("ask_close", None)
        db.execute("UPDATE bars SET row=? WHERE time=?", (encode(missing_bar), missing_time))
    _append_bar_and_advance(journal, "2026-11-26T00:05:00Z",
                            confirmed_through="2026-11-26T00:07:00Z")
    _set_quote_quality(journal, 5, reliable=True, bid=1.0994, ask=1.0995)
    _set_pipeline_as_of(journal, "2026-11-26T00:02:00Z")

    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [journal])
    first = account.advance(now="2026-11-26T00:02:00Z")
    key = "paper:7"
    good = first["state"]["marks"][key]
    assert good["status"] == "usable"
    assert good["price"] == pytest.approx(1.0990)
    good_time = pd.Timestamp("2026-11-26T00:02:00Z").value
    good_recv = pd.Timestamp("2026-11-26T00:01:02Z").value
    assert good["time_ns"] == good_time
    assert good["quote_recv_ns"] == good_recv
    held_equity = first["state"]["equity"]
    held_peak = first["state"]["peak_equity"]
    held_drawdown = first["state"]["drawdown_reference"]
    assert held_equity == pytest.approx(10020.0)

    for close, reason in ((3, "unreliable"), (4, "stale"), (5, "missing")):
        stamp = f"2026-11-26T00:{close:02d}:00Z"
        _set_pipeline_as_of(journal, stamp)
        carried = account.advance(now=stamp)
        mark = carried["state"]["marks"][key]
        assert mark["status"] == "unavailable", (close, carried["state"]["valuation_ns"], mark,
                                                  carried["state"].get("equity"))
        assert mark["quote_reason"] == reason
        assert mark["price"] == pytest.approx(1.0990)
        assert mark["time_ns"] == good_time
        assert mark["quote_recv_ns"] == good_recv
        assert carried["state"]["equity"] == pytest.approx(held_equity)
        assert carried["state"]["peak_equity"] == pytest.approx(held_peak)
        assert carried["state"]["drawdown_reference"] == pytest.approx(held_drawdown)

    _set_pipeline_as_of(journal, "2026-11-26T00:06:00Z")
    recovered = account.advance(now="2026-11-26T00:06:00Z")
    mark = recovered["state"]["marks"][key]
    assert mark["status"] == "usable"
    assert mark["price"] == pytest.approx(1.0995)
    assert mark["time_ns"] == pd.Timestamp("2026-11-26T00:06:00Z").value
    assert mark["quote_recv_ns"] == pd.Timestamp("2026-11-26T00:05:02Z").value
    assert recovered["state"]["equity"] == pytest.approx(10010.0)
    assert recovered["state"]["peak_equity"] == pytest.approx(held_peak)
    assert recovered["state"]["drawdown_reference"] == pytest.approx(held_drawdown)
    assert account.compare(tmp_path / "carry-mark-replay.sqlite3")["equal"] is True


# Fixed expectations from running the same inputs against 1a33722.
@pytest.mark.parametrize(("reliable", "expected_reason", "expected_fills"), [
    (False, "market_unavailable", 0),
    (0, "market_unavailable", 0),
    (0.0, "market_unavailable", 0),
    (None, "market_unavailable", 0),
    ("", "market_unavailable", 0),
    ("omitted", "accepted", 1),
    (True, "accepted", 1),
    (1, "accepted", 1),
], ids=["false", "zero-int", "zero-float", "null", "empty-string",
       "omitted-default", "true", "one"])
def test_new_entry_reliable_flag_preserves_truthiness_contract(
        tmp_path, reliable, expected_reason, expected_fills):
    journal = _open_journal(tmp_path / "paper", "paper", "EURUSD", "long",
                            1.1, 1.09, 0.05, 100000, 0.0001)
    _set_trade_entry(journal, entry_time="2026-11-26T00:02:00Z",
                     signal_time="2026-11-26T00:01:00Z", price=1.1, stop=1.09)
    if reliable == "omitted":
        stamp = pd.Timestamp("2026-11-26T00:02:00Z").value
        with journal.connect(write=True) as db:
            row = json.loads(db.execute("SELECT row FROM bars WHERE time=?", (stamp,)).fetchone()[0])
            row.pop("reliable", None)
            db.execute("UPDATE bars SET row=? WHERE time=?", (encode(row), stamp))
    else:
        _set_quote_quality(journal, 2, reliable=reliable)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [journal])
    result = account.advance(now="2026-11-26T00:07:00Z")
    decision = next(row for row in result["decisions"] if row[2] == "trade:7:entry")
    with sqlite3.connect(db_path) as db:
        payload_raw, = db.execute(
            "SELECT payload FROM decisions WHERE channel='paper' AND signal_id='trade:7:entry'").fetchone()
    assert decision[5] == expected_reason
    assert json.loads(payload_raw)["market"]["reliable"] is (expected_reason == "accepted")
    fills = [row for row in result["fills"] if row[2] == "7" and row[4] == "entry"]
    assert len(fills) == expected_fills
    assert account.compare(tmp_path / "reliable-flag-replay.sqlite3")["equal"] is True


@pytest.mark.parametrize("reliable", [0, None], ids=["zero", "null"])
def test_zero_or_null_existing_mark_blocks_other_channel_entry(tmp_path, reliable):
    eur = _open_journal(tmp_path / "eur", "a", "EURUSD", "short", 1.1000, 1.1100,
                        .20, 100000, .0001)
    gold = _open_journal(tmp_path / "gold", "b", "XAUUSD", "short", 2017.5, 2027.5,
                         .04, 100, .1)
    _set_trade_entry(eur, entry_time="2026-11-26T00:01:00Z",
                     signal_time="2026-11-26T00:00:00Z", price=1.1000, stop=1.1040)
    _set_trade_entry(gold, entry_time="2026-11-26T00:02:00Z",
                     signal_time="2026-11-26T00:01:00Z", price=2017.5, stop=2027.5)
    _set_quote_quality(eur, 2, reliable=reliable, bid=1.0989, ask=1.0990)
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    db_path = tmp_path / "account.sqlite3"
    account = Account(cfg, db_path, [eur, gold])
    result = account.advance(now="2026-11-26T00:07:00Z")
    entry = next(row for row in result["decisions"] if row[1] == "b" and row[2] == "trade:7:entry")
    with sqlite3.connect(db_path) as db:
        pre_raw, payload_raw = db.execute(
            "SELECT pre_risk,payload FROM decisions WHERE channel='b' "
            "AND signal_id='trade:7:entry'").fetchone()
    pre, payload = json.loads(pre_raw), json.loads(payload_raw)
    assert entry[5] == "market_unavailable"
    assert pre["equity"] == pytest.approx(9998.0)
    assert not [row for row in result["fills"] if row[1] == "b" and row[2] == "7"]
    assert [(q["owner"], q["symbol"], q["reason"]) for q in payload["affected_quotes"]] == [
        ("a", "EURUSD", "unreliable")
    ]
    assert account.compare(tmp_path / "zero-null-mark-replay.sqlite3")["equal"] is True


def test_manual_guard_blocks_real_shadow_signals_only_in_portfolio(tmp_path):
    journal = _journal(tmp_path / "paper")
    with journal.connect() as db:
        native = list(db.iterdump())
    cfg = Config.from_dict({"enabled": True, "effective_from": "2026-11-26T00:00:00Z"})
    account = Account(cfg, tmp_path / "portfolio.sqlite3", [journal])
    account.manual_mode("halted", 0, now="2026-11-26T00:00:01Z")
    guarded = account.advance(now="2026-11-26T00:07:00Z")
    assert any("manual_halted" in json.loads(d[6]) for d in guarded["decisions"])
    assert guarded["fills"] == []
    assert guarded["state"]["included"]["paper"]
    assert account.compare(tmp_path / "replay.sqlite3")["equal"]
    with journal.connect() as db:
        assert list(db.iterdump()) == native


def test_observation_failure_allows_durable_tightening_before_new_signals(tmp_path, monkeypatch):
    from fx.risk import account as account_module
    from fx.risk.config import time_ns
    from fx.risk.monitor import PortfolioMonitor

    start = "2026-11-26T00:00:00Z"
    settings = {"risk_account": {"enabled": True, "effective_from": start}}
    full = _journal(tmp_path / "loaded" / "paper")
    empty = Journal(tmp_path / "initial" / "paper")
    empty.create(full.info()[0], b"")
    empty.set_status({"state": "current", "as_of": start})
    source = empty
    def journals():
        if source is None:
            raise OSError("來源目錄暫時無法讀取")
        return [source]
    now = time_ns(start)
    monkeypatch.setattr(account_module, "_now_ns", lambda value=None: now if value is None else value)
    monitor = PortfolioMonitor(settings, tmp_path)
    monitor.account = Account(monitor.cfg, tmp_path / "account.sqlite3", journals)
    with pytest.raises(ValueError, match="首次巡檢"):
        monitor.change("halted", 0)
    assert monitor.observe()["revision"] == 0
    source = None
    now += 60_000_000_000
    assert monitor.observe()["error"] == "來源目錄暫時無法讀取"
    with pytest.raises(ValueError):
        monitor.change("reduce_only", True)
    assert monitor.change("reduce_only", 0)["error"] == "來源目錄暫時無法讀取"
    with pytest.raises(ValueError, match="已更新"):
        monitor.change("halted", 0)
    with pytest.raises(ValueError, match="只可收緊"):
        monitor.change("allow", 1)
    tightened = monitor.change("halted", 1)
    assert (tightened["revision"], tightened["mode"], tightened["error"]) == (2, "halted", "來源目錄暫時無法讀取")
    with pytest.raises(ValueError, match="只可收緊"):
        monitor.change("reduce_only", 2)
    source = full
    now = time_ns("2026-11-26T00:07:00Z")
    assert monitor.observe()["error"] is None
    result = monitor.account.status()
    assert any("manual_halted" in json.loads(d[6]) for d in result["decisions"])
    assert not result["fills"]
    assert monitor.change("allow", 2)["revision"] == 3
    assert monitor.account.compare(tmp_path / "replay.sqlite3")["equal"]

