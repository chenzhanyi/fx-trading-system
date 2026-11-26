import sqlite3
import pytest

from fx.risk.account import Account
from fx.risk.config import Config
from fx.risk.config import digest


def _account(path):
    cfg = Config.from_dict({"enabled": True, "initial_balance": 10000,
                            "effective_from": "2026-11-26T00:00:00Z"})
    return Account(cfg, path, [])


@pytest.mark.parametrize("append_before_replay", [False, True])
def test_compare_flags_event_appended_after_pinned_cutoff(tmp_path, monkeypatch, append_before_replay):
    account = _account(tmp_path / "account.sqlite3")
    account.halt(now=1)
    target = tmp_path / "replay.sqlite3"
    original = Account.replay

    def replay_then_append(self, path, now=None, **kwargs):
        if append_before_replay:
            self.halt(now=2)
            return original(self, path, now, **kwargs)
        result = original(self, path, now, **kwargs)
        self.halt(now=2)
        return result

    monkeypatch.setattr(Account, "replay", replay_then_append)
    result = account.compare(target)
    assert result["equal"] is None
    assert result["mismatch"] == []
    assert result["reason_code"] == "SNAPSHOT_ADVANCED"
    assert result["message"] == "資料已推進，請對同一快照比較"
    assert result["end_event_id"] == 1
    assert result["latest_event_id"] == 2
    with sqlite3.connect(account.database) as db:
        cutoff_rows = db.execute("SELECT id,at_ns,kind,payload,input_hash FROM account_events WHERE id<=1 ORDER BY id").fetchall()
    assert result["input_hash"] == digest([[int(row[0]), int(row[1]), *row[2:]] for row in cutoff_rows])
    assert result["replayed"]["state"]["halted"] is True
    assert result["replayed"]["state"]["last_input_ns"] == 1
    assert result["config_hash"] == account.cfg.config_hash


def test_compare_stable_cutoff_retains_normal_equal_result(tmp_path):
    account = _account(tmp_path / "account.sqlite3")
    account.halt(now=1)
    result = account.compare(tmp_path / "replay.sqlite3")
    assert result["equal"] is True
    assert result["mismatch"] == []
    assert result["reason_code"] is None
    assert result["end_event_id"] == result["latest_event_id"] == 1
    with sqlite3.connect(account.database) as db:
        cutoff_rows = db.execute("SELECT id,at_ns,kind,payload,input_hash FROM account_events ORDER BY id").fetchall()
    assert result["input_hash"] == digest([[int(row[0]), int(row[1]), *row[2:]] for row in cutoff_rows])
    assert result["config_hash"] == account.cfg.config_hash


def test_compare_checkpoint_only_drift_is_snapshot_advanced(tmp_path, monkeypatch):
    account = _account(tmp_path / "account.sqlite3")
    account.halt(now=1)
    original = Account.replay

    def replay_then_change_checkpoint(self, path, now=None, **kwargs):
        result = original(self, path, now, **kwargs)
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE state SET value='false' WHERE key='halted'")
        return result

    monkeypatch.setattr(Account, "replay", replay_then_change_checkpoint)
    result = account.compare(tmp_path / "replay.sqlite3")
    assert result["equal"] is None
    assert result["reason_code"] == "SNAPSHOT_ADVANCED"
    assert result["mismatch"] == []
