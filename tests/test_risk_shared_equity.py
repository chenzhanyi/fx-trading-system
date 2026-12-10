"""組合模擬帳戶：多影子盤共用同一個總資金（風控設定 v3，sizing: shared_equity）。

按風險比例下單的管道，開倉手數 = 管道手數 × 帳戶淨值 ÷ 管道當時自身資金，向下取到手數步長；
固定手數照舊；部分平倉／平倉／盈虧按開倉時的換算比例落到帳戶；限額在換算後的手數上判。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from fx.risk.account import Account
from fx.risk.config import Config
from fx.shadow.journal import encode

from test_risk_account import _journal

V2_LIVE_HASH = "af47b18616de66fcf47239b5a3f13271b7b48724ab2d4287288402e794f0bba4"


def _cfg(tmp_path, **extra):
    values = {"enabled": True, "initial_balance": 10000, "effective_from": "2026-11-26T00:00:00Z",
              "max_usd_notional_x": 100, "max_trade_risk_pct": 50, "max_open_risk_pct": 100,
              "max_positions": 5, "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0},
              "database": str(tmp_path / "account.sqlite3")}
    values.update(extra)
    return Config.from_dict(values)


def _shared(tmp_path, **extra):
    return _cfg(tmp_path, sizing="shared_equity", **extra)


def _pipeline(path, *, channel="eur", prior_pnl=0.0, lots=0.37, sizing=None, partial=None,
              open_position=False, closed=False, exit_pnl=None, partial_time="2026-11-26T00:02:00Z"):
    """A risk-sized EURUSD pipeline: one closed trade on 11-25 (sets its own balance), then trade 8.

    trade 8: long 1.1 / stop 1.099, entry 11-26 00:01 (account event 00:02).
    partial=(lots, pnl) at 00:02; exit at 00:03 when closed.
    """
    journal = _journal(path)
    with journal.connect(write=True) as db:
        config = json.loads(db.execute("SELECT config FROM pipeline WHERE id=1").fetchone()[0])
        config["id"] = channel
        if sizing is not None:
            config["sizing"] = sizing
        db.execute("UPDATE pipeline SET config=? WHERE id=1", (encode(config),))
        db.execute("DELETE FROM ledger")
        prior = {"trade_id": 1, "symbol": "EURUSD", "direction": "long",
                 "signal_time": "2026-11-25T10:00:00Z", "entry_time": "2026-11-25T10:01:00Z",
                 "entry_price": 1.1, "lots": 0.5, "initial_stop": 1.09, "stop": 1.09,
                 "initial_target": None, "exit_time": "2026-11-25T11:00:00Z", "exit_price": 1.1,
                 "exit_reason": "signal_close", "exit_signal_time": "2026-11-25T10:59:00Z",
                 "pnl_usd": prior_pnl, "balance_after": 10000 + prior_pnl, "exit_lots": 0.5,
                 "partial_exits": [], "modifications": []}
        db.execute("INSERT INTO ledger VALUES('trades',0,?)", (encode(prior),))
        partials = []
        if partial is not None:
            partials = [{"time": partial_time, "signal_time": "2026-11-26T00:01:00Z",
                         "lots": partial[0], "lots_after": round(lots - partial[0], 10),
                         "price": 1.1005, "pnl_usd": partial[1]}]
        trade = {"trade_id": 8, "symbol": "EURUSD", "direction": "long",
                 "signal_time": "2026-11-26T00:00:00Z", "entry_time": "2026-11-26T00:01:00Z",
                 "entry_price": 1.1, "lots": lots, "initial_stop": 1.099, "stop": 1.099,
                 "initial_target": None, "partial_exits": partials, "modifications": []}
        if open_position:
            status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
            status["execution"]["position"] = {**trade, "entry_lots": lots,
                                               "lots": partials[-1]["lots_after"] if partials else lots}
            db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
        else:
            if closed:
                left = partials[-1]["lots_after"] if partials else lots
                trade.update(exit_time="2026-11-26T00:03:00Z", exit_price=1.101, exit_reason="signal_close",
                             exit_signal_time="2026-11-26T00:02:00Z", exit_lots=left,
                             pnl_usd=(exit_pnl or 0.0) + sum(p["pnl_usd"] for p in partials))
            db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode(trade),))
    return journal


def _close_open_position(journal, *, lots_after, total_pnl):
    """The pipeline closes trade 8: status position cleared, the closed row appended."""
    with journal.connect(write=True) as db:
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        position = status["execution"].pop("position")
        status["execution"]["position"] = None
        status["as_of"] = "2026-11-26T00:08:00Z"
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))
        row = {k: v for k, v in position.items() if k != "entry_lots"}
        row.update(lots=position["entry_lots"], exit_time="2026-11-26T00:03:00Z", exit_price=1.101,
                   exit_reason="signal_close", exit_signal_time="2026-11-26T00:02:00Z",
                   exit_lots=lots_after, pnl_usd=total_pnl)
        db.execute("INSERT INTO ledger VALUES('trades',2,?)", (encode(row),))


def _decision(status, signal_id):
    rows = [r for r in status["decisions"] if r[2] == signal_id]
    assert len(rows) == 1, signal_id
    return rows[0]


def _body(row):
    return json.loads(row[7])


def _all_rows(db_path):
    with sqlite3.connect(db_path) as db:
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("decisions", "fills", "reservations")}


# ---- 配置與版本 ----------------------------------------------------------------

def test_default_sizing_keeps_existing_config_hashes():
    live_v2 = {"enabled": True, "version": 2, "effective_from": "2026-12-06T21:00:00Z", "initial_balance": 10000.0,
               "max_trade_risk_pct": 1.0, "max_open_risk_pct": 4.0, "daily_loss_pct": 3.0,
               "max_drawdown_pct": 15.0, "max_positions": 4, "max_usd_notional_x": 10.0,
               "stale_minutes": 3.0, "signal_ttl_minutes": 5.0,
               "risk_buffer_pips": {"EURUSD": 1.6, "XAUUSD": 53.0}, "priority": [],
               "database": "data/risk/accounts.sqlite3"}
    cfg = Config.from_dict(live_v2)
    # 帳戶庫裡記的 v2 雜湊不因新增欄位而變；預設值不寫入 normalized()。
    assert cfg.sizing == "signal_lots" and "sizing" not in cfg.normalized()
    assert cfg.config_hash == V2_LIVE_HASH
    assert Config.from_dict({**live_v2, "sizing": "signal_lots"}).config_hash == V2_LIVE_HASH
    v3 = Config.from_dict({**live_v2, "version": 3, "effective_from": "2026-12-11T00:00:00Z",
                           "sizing": "shared_equity"})
    assert v3.normalized()["sizing"] == "shared_equity" and v3.config_hash != V2_LIVE_HASH
    assert Config.from_dict(v3.normalized()).config_hash == v3.config_hash
    with pytest.raises(ValueError, match="sizing"):
        Config.from_dict({**live_v2, "sizing": "equity"})


def test_repository_settings_schedule_shared_equity_as_version_3():
    from fx.data import config as data_config
    cfg = Config.from_settings(data_config.settings())
    assert (cfg.version, cfg.effective_from, cfg.sizing) == (3, "2026-12-11T00:00:00Z", "shared_equity")


# ---- 開倉手數換算 --------------------------------------------------------------

@pytest.mark.parametrize("prior_pnl,pipeline_balance,expected", [
    (-2000.0, 8000.0, 0.46),     # 帳戶淨值 10000 > 管道資金 8000：0.37 × 1.25 = 0.4625 → 0.46
    (10000.0, 20000.0, 0.18),    # 帳戶淨值 10000 < 管道資金 20000：0.37 × 0.5 = 0.185 → 0.18
])
def test_risk_mode_entry_is_rescaled_to_shared_equity(tmp_path, prior_pnl, pipeline_balance, expected):
    journal = _pipeline(tmp_path / "eur", prior_pnl=prior_pnl, lots=0.37, open_position=True)
    status = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    row = _decision(status, "trade:8:entry")
    body = _body(row)
    assert row[5] == "accepted"
    sizing = body["sizing"]
    assert sizing["pipeline_mode"] == "risk" and sizing["pipeline_lots"] == 0.37
    assert sizing["pipeline_balance"] == pytest.approx(pipeline_balance)
    assert sizing["account_equity"] == pytest.approx(10000.0)
    assert sizing["account_lots"] == pytest.approx(expected)
    position = status["state"]["positions"]["eur:8"]
    assert position["lots"] == pytest.approx(expected) and position["pipeline_lots"] == 0.37
    # 風險按帳戶手數計：止損 10 點 × 帳戶手數 × 100000。
    assert body["risk_usd"] == pytest.approx(0.001 * expected * 100000)
    assert position["risk_usd"] == pytest.approx(0.001 * expected * 100000)


def test_signal_lots_mode_still_copies_pipeline_lots(tmp_path):
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.37, open_position=True)
    status = Account(_cfg(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    body = _body(_decision(status, "trade:8:entry"))
    assert "sizing" not in body
    position = status["state"]["positions"]["eur:8"]
    assert position["lots"] == 0.37 and "pipeline_lots" not in position and "lot_scale" not in position


def test_fixed_mode_pipeline_keeps_its_lots(tmp_path):
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.37, open_position=True,
                        sizing={"mode": "fixed", "lots": 0.37, "risk_pct": 1.0})
    status = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    sizing = _body(_decision(status, "trade:8:entry"))["sizing"]
    assert sizing["pipeline_mode"] == "fixed" and sizing["account_lots"] == 0.37 and sizing["lot_scale"] == 1.0
    assert "pipeline_balance" not in sizing
    assert status["state"]["positions"]["eur:8"]["lots"] == 0.37


def test_rescaled_size_below_min_lot_is_rejected_not_rounded_up(tmp_path):
    # 管道自身資金 1,000,000：0.5 × 10000 / 1000000 = 0.005 手 < 最小手 0.01。
    journal = _pipeline(tmp_path / "eur", prior_pnl=990000.0, lots=0.5, open_position=True)
    status = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    row = _decision(status, "trade:8:entry")
    assert row[5] == "below_min_lot" and json.loads(row[6]) == ["below_min_lot"]
    assert _body(row)["sizing"]["account_lots"] == 0.0
    assert not status["state"]["positions"]
    from fx.risk.labels import reason_label
    assert reason_label("below_min_lot") != "below_min_lot"


def test_missing_pipeline_balance_is_a_clear_rejection(tmp_path):
    journal = _pipeline(tmp_path / "eur", lots=0.37, open_position=True)
    with journal.connect(write=True) as db:
        config = json.loads(db.execute("SELECT config FROM pipeline WHERE id=1").fetchone()[0])
        config.pop("initial_balance")
        db.execute("UPDATE pipeline SET config=? WHERE id=1", (encode(config),))
    status = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    row = _decision(status, "trade:8:entry")
    assert row[5] == "sizing_unavailable" and not status["state"]["positions"]


def test_entry_excludes_its_own_trade_legs_from_pipeline_balance(tmp_path):
    # 本筆的部分平倉（+5000）與開倉落在同一根 K 線收盤，時間上不早於開倉，但屬於本筆之後的盈虧，
    # 不能算進開倉時的管道資金。
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.4, partial=(0.1, 5000.0), open_position=True,
                        partial_time="2026-11-26T00:01:00Z")
    status = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    assert _body(_decision(status, "trade:8:entry"))["sizing"]["pipeline_balance"] == pytest.approx(8000.0)


def test_pending_order_reservation_is_rescaled_on_balance_before_placement(tmp_path):
    # 掛單手數由來源按掛單前的管道資金估算（8000 → 0.8 手）；帳戶按 10000 ÷ 8000 換算成 1.0 手。
    # 與掛單同一時刻才平倉的那筆（+1000）不算「掛單前」，兩邊口徑一致。
    journal = _journal(tmp_path / "paper")
    with journal.connect(write=True) as db:
        db.execute("INSERT INTO ledger VALUES('trades',2,?)", (encode({
            "trade_id": 2, "symbol": "EURUSD", "direction": "long", "signal_time": "2026-11-25T22:00:00Z",
            "entry_time": "2026-11-25T22:01:00Z", "entry_price": 1.1, "lots": 0.5, "initial_stop": 1.09,
            "stop": 1.09, "initial_target": None, "exit_time": "2026-11-26T00:00:00Z", "exit_price": 1.1,
            "exit_reason": "signal_close", "exit_signal_time": "2026-11-25T23:59:00Z", "pnl_usd": 1000.0,
            "balance_after": 9000.0, "exit_lots": 0.5, "partial_exits": [], "modifications": []}),))
        db.execute("INSERT INTO ledger VALUES('trades',1,?)", (encode({
            "trade_id": 1, "symbol": "EURUSD", "direction": "long", "signal_time": "2026-11-25T10:00:00Z",
            "entry_time": "2026-11-25T10:01:00Z", "entry_price": 1.1, "lots": 0.5, "initial_stop": 1.09,
            "stop": 1.09, "initial_target": None, "exit_time": "2026-11-25T11:00:00Z", "exit_price": 1.1,
            "exit_reason": "signal_close", "exit_signal_time": "2026-11-25T10:59:00Z", "pnl_usd": -2000.0,
            "balance_after": 8000.0, "exit_lots": 0.5, "partial_exits": [], "modifications": []}),))
    status = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    row = _decision(status, "order:2:place")
    sizing = _body(row)["sizing"]
    assert row[5] == "accepted" and sizing["pipeline_lots"] == 0.8
    assert sizing["pipeline_balance"] == pytest.approx(8000.0) and sizing["account_lots"] == pytest.approx(1.0)
    assert _body(row)["risk_usd"] == pytest.approx(0.001 * 1.0 * 100000)


# ---- 限額在換算後的手數上判 -------------------------------------------------------

def test_limits_apply_to_the_rescaled_size(tmp_path):
    # 單筆上限 1% × 10000 = 100 USD。管道 0.9 手（風險 90）在管道資金 5000 下換算成 1.8 手（風險 180）。
    up = _pipeline(tmp_path / "up", channel="up", prior_pnl=-5000.0, lots=0.9, open_position=True)
    copied = Account(_cfg(tmp_path, max_trade_risk_pct=1, database=str(tmp_path / "copy.sqlite3")),
                     tmp_path / "copy.sqlite3", [up]).advance(now="2026-11-26T00:07:00Z")
    assert _decision(copied, "trade:8:entry")[5] == "accepted"
    shared = Account(_shared(tmp_path, max_trade_risk_pct=1), tmp_path / "account.sqlite3", [up]).advance(
        now="2026-11-26T00:07:00Z")
    row = _decision(shared, "trade:8:entry")
    assert row[5] == "single_trade_risk" and _body(row)["risk_usd"] == pytest.approx(180.0)
    # 反方向：管道 1.5 手（風險 150，照抄會被擋）在管道資金 20000 下換算成 0.75 手（風險 75）而通過。
    down = _pipeline(tmp_path / "down", channel="down", prior_pnl=10000.0, lots=1.5, open_position=True)
    copied = Account(_cfg(tmp_path, max_trade_risk_pct=1, database=str(tmp_path / "copy2.sqlite3")),
                     tmp_path / "copy2.sqlite3", [down]).advance(now="2026-11-26T00:07:00Z")
    assert _decision(copied, "trade:8:entry")[5] == "single_trade_risk"
    shared = Account(_shared(tmp_path, max_trade_risk_pct=1, database=str(tmp_path / "s2.sqlite3")),
                     tmp_path / "s2.sqlite3", [down]).advance(now="2026-11-26T00:07:00Z")
    row = _decision(shared, "trade:8:entry")
    assert row[5] == "accepted" and _body(row)["risk_usd"] == pytest.approx(75.0)


# ---- 部分平倉、平倉與盈虧按比例 -----------------------------------------------------

def test_partial_and_exit_scale_with_the_account_position(tmp_path):
    # 管道資金 8000、0.4 手 → 帳戶 0.5 手（比例 1.25）。管道部分平倉 0.1 手（25%）盈 50。
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.4, partial=(0.1, 50.0), open_position=True)
    account = Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal])
    first = account.advance(now="2026-11-26T00:07:00Z")
    position = first["state"]["positions"]["eur:8"]
    assert position["pipeline_lots"] == pytest.approx(0.3)
    assert position["lots"] == pytest.approx(0.375)        # 帳戶也減 25%：0.5 → 0.375
    assert position["risk_usd"] == pytest.approx(0.001 * 0.375 * 100000)
    partial = _body(_decision(first, "trade:8:partial:1"))["sizing"]
    assert partial["account_lots"] == pytest.approx(0.125) and partial["account_pnl_usd"] == pytest.approx(62.5)
    assert first["state"]["realized_equity"] == pytest.approx(10062.5)
    # 管道平倉剩下 0.3 手，該腿盈 30 → 帳戶平掉 0.375 手、計 37.5。
    _close_open_position(journal, lots_after=0.3, total_pnl=80.0)
    second = account.advance(now="2026-11-26T00:08:00Z")
    exit_sizing = _body(_decision(second, "trade:8:exit"))["sizing"]
    assert exit_sizing["account_lots"] == pytest.approx(0.375) and exit_sizing["pipeline_lots"] == pytest.approx(0.3)
    assert exit_sizing["account_pnl_usd"] == pytest.approx(37.5)
    assert not second["state"]["positions"]
    assert second["state"]["realized_equity"] == pytest.approx(10100.0)
    receipts = {f[4]: json.loads(f[5]) for f in second["fills"] if f[2] == "8"}
    assert receipts["partial"]["pnl_usd"] == pytest.approx(62.5) and receipts["partial"]["pipeline_pnl_usd"] == 50.0
    assert receipts["exit"]["pnl_usd"] == pytest.approx(37.5) and receipts["exit"]["pipeline_pnl_usd"] == 30.0
    assert account.compare(tmp_path / "replay.sqlite3", full=True)["equal"] is True


def test_signal_lots_partial_and_exit_keep_pipeline_amounts(tmp_path):
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.4, partial=(0.1, 50.0), open_position=True)
    account = Account(_cfg(tmp_path), tmp_path / "account.sqlite3", [journal])
    first = account.advance(now="2026-11-26T00:07:00Z")
    assert first["state"]["positions"]["eur:8"]["lots"] == pytest.approx(0.3)
    assert "sizing" not in _body(_decision(first, "trade:8:partial:1"))
    _close_open_position(journal, lots_after=0.3, total_pnl=80.0)
    second = account.advance(now="2026-11-26T00:08:00Z")
    assert second["state"]["realized_equity"] == pytest.approx(10080.0)


# ---- 版本遷移與重放 -----------------------------------------------------------------

def _two_trade_pipeline(path):
    """trade 8 opens before the v3 effective time; trade 9 opens after it."""
    journal = _pipeline(path, prior_pnl=-2000.0, lots=0.4, partial=(0.1, 50.0), open_position=True)
    return journal


def _add_trade_9(journal):
    import pandas as pd
    with journal.connect(write=True) as db:
        for minute in range(5, 40):
            stamp = pd.Timestamp("2026-11-26T00:00:00Z") + pd.Timedelta(minutes=minute)
            bar = {"time": stamp.isoformat(), "recv_time": (stamp + pd.Timedelta(seconds=2)).isoformat(),
                   "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1, "bid_close": 1.1, "ask_close": 1.1001,
                   "source": "test", "backfill": False, "reliable": True}
            db.execute("INSERT OR IGNORE INTO bars VALUES (?,?)", (stamp.value, encode(bar)))
        status = json.loads(db.execute("SELECT status FROM pipeline WHERE id=1").fetchone()[0])
        status["as_of"] = "2026-11-26T00:40:00Z"
        status["execution"]["position"] = {
            "trade_id": 9, "symbol": "EURUSD", "direction": "long", "signal_time": "2026-11-26T00:33:00Z",
            "entry_time": "2026-11-26T00:34:00Z", "entry_price": 1.1, "entry_lots": 0.41, "lots": 0.41,
            "initial_stop": 1.099, "stop": 1.099, "initial_target": None, "partial_exits": [], "modifications": []}
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (encode(status),))


def test_pre_effective_decisions_are_byte_identical_and_replay(tmp_path):
    # 基準：只用舊版（照抄手數）跑同一段輸入。
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    base_journal = _two_trade_pipeline(base_dir / "eur")
    # 設定的資料庫欄位也進雜湊；兩邊用同一字串，雜湊才可比。
    base = Account(_cfg(base_dir, database="account.sqlite3"), base_dir / "account.sqlite3", [base_journal])
    base.advance(now="2026-11-26T00:07:00Z")
    _close_open_position(base_journal, lots_after=0.3, total_pnl=80.0)
    base.advance(now="2026-11-26T00:08:00Z")
    before = _all_rows(base_dir / "account.sqlite3")

    # 同樣輸入，但設定已升到 v2（共用資金換算，00:30 生效）。
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    journal = _two_trade_pipeline(run_dir / "eur")
    old = _cfg(run_dir, database="account.sqlite3")
    Account(old, run_dir / "account.sqlite3", [journal])
    new = _shared(run_dir, version=2, effective_from="2026-11-26T00:30:00Z", database="account.sqlite3")
    account = Account(new, run_dir / "account.sqlite3", [journal])
    assert account.cfg.config_hash == old.config_hash and account._pending_cfg.sizing == "shared_equity"
    account.advance(now="2026-11-26T00:07:00Z")
    _close_open_position(journal, lots_after=0.3, total_pnl=80.0)
    account.advance(now="2026-11-26T00:08:00Z")
    # 生效前：決策、成交、預約逐位元組與舊版相同。
    assert _all_rows(run_dir / "account.sqlite3") == before

    _add_trade_9(journal)
    after = account.advance(now="2026-11-26T00:40:00Z")
    assert after["config_hash"] == new.config_hash
    assert [h["version"] for h in after["state"]["config_history"]] == [1, 2]
    current = _all_rows(run_dir / "account.sqlite3")
    # 生效前的決策在遷移後依然不變（不被新規則重判）。
    assert current["decisions"][:len(before["decisions"])] == before["decisions"]
    assert current["fills"][:len(before["fills"])] == before["fills"]
    # 生效後的新開倉按共用資金換算：管道資金 10000 − 2000 + 80 = 8080，帳戶淨值 10080。
    sizing = _body(_decision(after, "trade:9:entry"))["sizing"]
    assert sizing["pipeline_balance"] == pytest.approx(8080.0)
    assert sizing["account_equity"] == pytest.approx(10080.0)
    assert sizing["account_lots"] == pytest.approx(0.51)      # 0.41 × 10080 / 8080 = 0.5114 → 0.51
    assert after["state"]["positions"]["eur:9"]["lots"] == pytest.approx(0.51)
    assert account.compare(tmp_path / "replay.sqlite3", full=True)["equal"] is True
    reopened = Account(new, run_dir / "account.sqlite3", [journal])
    assert reopened._pending_cfg is None
    assert reopened.compare(tmp_path / "replay2.sqlite3", full=True)["equal"] is True


# ---- 帳戶風控頁 -----------------------------------------------------------------------

def _view_settings(db_path, **extra):
    return {"risk_account": {"enabled": True, "database": str(db_path), "stale_minutes": 3, **extra}}


def test_risk_page_shows_shared_capital_mode_and_lots(tmp_path):
    from datetime import datetime, timezone
    from fx.web.risk_view import risk_account
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.37, open_position=True)
    Account(_shared(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    now = datetime(2026, 11, 26, 0, 8, tzinfo=timezone.utc)
    code, data = risk_account(_view_settings(tmp_path / "account.sqlite3", version=1), now=now)
    assert code == 200
    snap = data["snapshot"]
    assert snap["initial_balance"] == 10000 and snap["sizing_mode"] == "shared_equity"
    assert snap["scheduled_sizing"] is None
    (held,) = snap["position_lots"]
    assert (held["channel"], held["pipeline"], held["account"]) == ("eur", 0.37, pytest.approx(0.46))
    entry = next(item for item in data["decisions"]["items"] if item["signal_id"] == "trade:8:entry")
    assert entry["lots"]["pipeline"] == 0.37 and entry["lots"]["account"] == pytest.approx(0.46)
    assert entry["lots"]["pipeline_balance"] == pytest.approx(8000.0)
    code, detail = risk_account(_view_settings(tmp_path / "account.sqlite3", version=1), now=now,
                                decision_id=entry["decision_id"])
    assert code == 200 and detail["decision"]["lots"]["sizing_mode"] == "shared_equity"


def test_risk_page_before_migration_shows_copied_lots_and_the_scheduled_version(tmp_path):
    from datetime import datetime, timezone
    from fx.web.risk_view import risk_account
    journal = _pipeline(tmp_path / "eur", prior_pnl=-2000.0, lots=0.37, open_position=True)
    Account(_cfg(tmp_path), tmp_path / "account.sqlite3", [journal]).advance(now="2026-11-26T00:07:00Z")
    code, data = risk_account(_view_settings(tmp_path / "account.sqlite3", version=3, sizing="shared_equity",
                                             effective_from="2026-12-11T00:00:00Z"),
                              now=datetime(2026, 11, 26, 0, 8, tzinfo=timezone.utc))
    snap = data["snapshot"]
    assert snap["sizing_mode"] == "signal_lots"
    assert snap["scheduled_sizing"] == {"version": 3, "effective_from": "2026-12-11T00:00:00Z",
                                        "sizing_mode": "shared_equity"}
    assert snap["position_lots"][0]["pipeline"] == snap["position_lots"][0]["account"] == 0.37
    entry = next(item for item in data["decisions"]["items"] if item["signal_id"] == "trade:8:entry")
    assert entry["lots"] == {"sizing_mode": "signal_lots", "pipeline": 0.37, "account": 0.37}


def test_risk_page_dom_renders_shared_capital_in_plain_words():
    from m6_dom import run_dom
    run_dom("common.js", "risk.js", code=r'''
const payload = {
  account: { state: "normal" },
  snapshot: { equity: 10080, initial_balance: 10000, sizing_mode: "signal_lots",
    scheduled_sizing: { version: 3, effective_from: "2026-12-11T00:00:00Z", sizing_mode: "shared_equity" },
    position_lots: [{ key: "eur:9", channel: "eur", symbol: "EURUSD", direction: "long", pipeline: 0.41, account: 0.51 }] },
  decisions: { items: [{ decision_id: "d9", channel: "eur", event_ns: 1, first_reason: "accepted",
    lots: { sizing_mode: "shared_equity", pipeline: 0.41, account: 0.51 } }], page: 1, pages: 1, total: 1 },
};
const detail = { decision: { decision_id: "d9", channel: "eur", lots: { sizing_mode: "shared_equity", pipeline: 0.41,
  account: 0.51, account_equity: 10080, pipeline_balance: 8080 } } };
FX.setTitle = () => {};
FX.get = async (path) => path === "/api/risk/account/compare-reports" ? { reports: [] }
  : path.startsWith("/api/risk/account/decision/") ? detail : payload;
FX.post = () => { throw new Error("risk view must not POST"); };
FX.num = (x, d) => Number(x).toFixed(d ?? 0);
FX.fmtTime = () => "time";
FX.reasonLabel = (x) => x;
const root = document.createElement("main");
document.body.appendChild(root);
FX.views.risk(root);
await new Promise(setImmediate);
const capital = root.querySelector(".risk-capital");
assert.ok(capital, "shared capital panel");
const values = Object.fromEntries(capital.querySelectorAll("dt").map((dt) => [dt.textContent, dt.nextSibling.textContent]));
assert.equal(values["目前淨值／初始資金"], "10080 ／ 10000");
assert.equal(values["手數換算方式"], "照抄各管道自己的手數");
assert.ok(values["已排定的下一版"].includes("第 3 版") && values["已排定的下一版"].includes("按共用總資金換算"));
const lots = root.querySelector(".risk-position-lots").textContent;
assert.ok(lots.includes("管道 0.41 手 → 帳戶 0.51 手") && lots.includes("做多"));
const decision = root.querySelector(".risk-decision");
assert.ok(decision.textContent.includes("管道 0.41 手 → 帳戶 0.51 手"));
decision.open = true;
decision.dispatchEvent(new Event("toggle"));
await new Promise(setImmediate);
const text = root.textContent;
assert.ok(text.includes("管道當時自身資金") && text.includes("8080"));
for (const banned of ["shared_equity", "signal_lots", "lot_scale", "pipeline_", "sizing", "/api/", "§"]) {
  assert.ok(!text.includes(banned), banned);
}
''')
