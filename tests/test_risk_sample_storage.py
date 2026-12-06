"""組合模擬帳戶：來源樣本去重存放、重放檢查點、配置版本遷移（審查 #14 與 2026-12-06 美元名義 10 倍裁定）。"""
from __future__ import annotations

import json
import sqlite3
import zlib

import pytest

from fx.risk.account import Account
from fx.risk.config import Config
from fx.risk.store import encode, text_hash, unpack_source_event

from test_risk_account import _open_journal


def _channels(tmp_path):
    return [
        _open_journal(tmp_path / "eur", "eur-long", "EURUSD", "long", 1.1, 1.09, 0.15, 100000, 0.0001),
        _open_journal(tmp_path / "gold", "gold-long", "XAUUSD", "long", 2000, 1990, 0.07, 100, 0.01),
        _open_journal(tmp_path / "short", "usd-long-short", "EURUSD", "short", 1.1, 1.11, 0.1, 100000, 0.0001),
    ]


def _cfg(tmp_path, **extra):
    values = {"enabled": True, "initial_balance": 10000, "effective_from": "2026-11-26T00:00:00Z",
              "max_usd_notional_x": 3, "max_trade_risk_pct": 20, "max_open_risk_pct": 100, "max_positions": 5,
              "risk_buffer_pips": {"EURUSD": 0, "XAUUSD": 0}, "database": str(tmp_path / "account.sqlite3")}
    values.update(extra)
    return Config.from_dict(values)


def _minutes(start, count):
    return [f"2026-11-26T00:{start + i:02d}:00Z" for i in range(count)]


def _rows(db_path, sql, *args):
    with sqlite3.connect(db_path) as db:
        return db.execute(sql, args).fetchall()


def _usd_rejected(status):
    return [r for r in status["decisions"] if r[2].endswith(":entry") and "usd_short_exposure" in json.loads(r[6])]


def test_source_samples_are_stored_once_by_content_and_events_only_reference_them(tmp_path):
    db_path = tmp_path / "account.sqlite3"
    account = Account(_cfg(tmp_path), db_path, _channels(tmp_path))
    for now in _minutes(7, 4):
        account.advance(now=now)
    events = _rows(db_path, "SELECT payload,input_hash FROM account_events WHERE kind='source_observation' ORDER BY id")
    stored = [json.loads(p) for p, _ in events]
    assert len(stored) == 4 and all("observations" not in p and p["sample_format"] == 1 for p in stored)
    refs = [p["observations_ref"] for p in stored]
    blobs = _rows(db_path, "SELECT hash FROM sample_blobs")
    # 樣本沒變就不重存：四次巡檢只存了實際不同的那幾份。
    assert len(blobs) == len(set(refs)) < len(refs)
    with sqlite3.connect(db_path) as db:
        for (raw, expected), payload in zip(events, stored):
            from fx.risk.config import digest
            assert digest(unpack_source_event(db, payload)) == expected
    observation_rows = _rows(db_path, "SELECT payload FROM observations")
    assert observation_rows and all(len(p) < 200 for (p,) in observation_rows)
    assert account.compare(tmp_path / "replay.sqlite3")["equal"] is True


def test_legacy_full_sample_events_still_replay(tmp_path):
    db_path = tmp_path / "account.sqlite3"
    account = Account(_cfg(tmp_path), db_path, _channels(tmp_path))
    for now in _minutes(7, 3):
        account.advance(now=now)
    with sqlite3.connect(db_path) as db:
        for event_id, raw in db.execute("SELECT id,payload FROM account_events WHERE kind='source_observation'").fetchall():
            full = unpack_source_event(db, json.loads(raw))
            db.execute("UPDATE account_events SET payload=? WHERE id=?", (encode(full), event_id))
        db.execute("DELETE FROM sample_blobs")
    result = account.compare(tmp_path / "replay.sqlite3", full=True)
    assert result["equal"] is True


def test_compare_starts_from_latest_checkpoint_and_full_replay_still_matches(tmp_path):
    db_path = tmp_path / "account.sqlite3"
    account = Account(_cfg(tmp_path), db_path, _channels(tmp_path))
    account.CHECKPOINT_EVERY = 2
    for now in _minutes(7, 7):
        account.advance(now=now)
    checkpoints = [r[0] for r in _rows(db_path, "SELECT event_id FROM replay_checkpoints ORDER BY event_id")]
    assert len(checkpoints) == account.CHECKPOINT_KEEP and checkpoints[-1] == 6
    result = account.compare(tmp_path / "replay.sqlite3")
    assert result["equal"] is True and result["checkpoint_event_id"] == 6 and result["end_event_id"] == 7
    full = account.compare(tmp_path / "full.sqlite3", full=True)
    assert full["equal"] is True and full["checkpoint_event_id"] is None
    assert full["replayed"]["state"] == result["replayed"]["state"]
    # 防假綠：檢查點確實被採用——改動其內容（並重算雜湊）就會比出不一致。
    with sqlite3.connect(db_path) as db:
        body = json.loads(zlib.decompress(db.execute(
            "SELECT body FROM replay_checkpoints WHERE event_id=6").fetchone()[0]))
        body["tables"]["state"] = [[k, encode(123.0) if k == "equity" else v] for k, v in body["tables"]["state"]]
        text = encode(body)
        db.execute("UPDATE replay_checkpoints SET body=?,body_hash=? WHERE event_id=6",
                   (zlib.compress(text.encode()), text_hash(text)))
    assert account.compare(tmp_path / "tampered.sqlite3")["equal"] is False
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE replay_checkpoints SET body_hash='0' WHERE event_id=6")
    with pytest.raises(ValueError, match="corrupt"):
        account.compare(tmp_path / "corrupt.sqlite3")


def test_config_change_requires_a_higher_version(tmp_path):
    db_path = tmp_path / "account.sqlite3"
    channels = _channels(tmp_path)
    Account(_cfg(tmp_path), db_path, channels)
    with pytest.raises(ValueError, match="pinned"):
        Account(_cfg(tmp_path, max_usd_notional_x=10), db_path, channels)
    with pytest.raises(ValueError, match="initial_balance"):
        Account(_cfg(tmp_path, version=2, initial_balance=20000), db_path, channels)


def test_versioned_config_migration_applies_from_effective_time_and_replays(tmp_path):
    db_path = tmp_path / "account.sqlite3"
    channels = _channels(tmp_path)
    old = _cfg(tmp_path)
    Account(old, db_path, channels)
    new = _cfg(tmp_path, version=2, effective_from="2026-11-26T00:10:00Z", max_usd_notional_x=10)
    account = Account(new, db_path, channels)
    # 生效前仍用舊版：帳戶與決策都記舊配置，3 倍上限照擋。
    assert account.cfg.config_hash == old.config_hash
    first = account.advance(now="2026-11-26T00:07:00Z")
    assert first["config_hash"] == old.config_hash and _usd_rejected(first)
    assert {r[8] for r in first["decisions"]} == {old.config_hash}
    assert not _rows(db_path, "SELECT 1 FROM account_events WHERE kind='config_migration'")
    # 唯讀檢視（例如控制台頁面）在遷移前也能讀，不會因設定已改而報錯。
    assert Account(new, db_path, channels, read_only=True).status()["config_hash"] == old.config_hash
    second = account.advance(now="2026-11-26T00:10:00Z")
    state = second["state"]
    assert second["config_hash"] == new.config_hash and state["config"]["max_usd_notional_x"] == 10.0
    assert [h["version"] for h in state["config_history"]] == [1, 2]
    assert state["config_history"][1]["applied_ns"] == Config.from_dict(
        {"enabled": True, "effective_from": "2026-11-26T00:10:00Z"}).effective_ns
    # 舊決策保留舊配置雜湊，不被新規則重判。
    assert {r[8] for r in second["decisions"]} == {old.config_hash}
    (migration,) = _rows(db_path, "SELECT payload FROM account_events WHERE kind='config_migration'")
    payload = json.loads(migration[0])
    assert payload["from_version"] == 1 and payload["to_version"] == 2
    assert account.compare(tmp_path / "replay.sqlite3", full=True)["equal"] is True
    # 新進程以新設定開啟：直接就是 v2，不會重複遷移。
    reopened = Account(new, db_path, channels)
    assert reopened.cfg.config_hash == new.config_hash and reopened._pending_cfg is None
    assert reopened.compare(tmp_path / "replay2.sqlite3", full=True)["equal"] is True


def test_migration_before_first_decision_uses_new_limit(tmp_path):
    db_path = tmp_path / "account.sqlite3"
    channels = _channels(tmp_path)
    Account(_cfg(tmp_path), db_path, channels)
    new = _cfg(tmp_path, version=2, effective_from="2026-11-26T00:05:00Z", max_usd_notional_x=10)
    status = Account(new, db_path, channels).advance(now="2026-11-26T00:07:00Z")
    assert not _usd_rejected(status) and {r[8] for r in status["decisions"]} == {new.config_hash}
    account = Account(new, db_path, channels)
    account.CHECKPOINT_EVERY = 1
    account.advance(now="2026-11-26T00:08:00Z")
    assert account.compare(tmp_path / "cp.sqlite3")["checkpoint_event_id"] is not None
    assert account.compare(tmp_path / "cp2.sqlite3")["equal"] is True
    assert account.compare(tmp_path / "full.sqlite3", full=True)["equal"] is True


def test_replay_uses_the_same_pause_evidence_reader_as_live(tmp_path, monkeypatch):
    captured = []
    original = Account.__init__

    def spy(self, *args, **kwargs):
        captured.append(kwargs.get("capture_pause"))
        original(self, *args, **kwargs)

    def reader():
        return None

    account = Account(_cfg(tmp_path), tmp_path / "account.sqlite3", _channels(tmp_path), capture_pause=reader)
    account.advance(now="2026-11-26T00:07:00Z")
    monkeypatch.setattr(Account, "__init__", spy)
    account.replay(tmp_path / "replay.sqlite3")
    assert captured == [reader]
