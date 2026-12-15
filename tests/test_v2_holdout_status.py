"""第二輪保留段驗證的權威結論：家族帳本的預約狀態 + 審計記錄的終局事件，兩邊都對上才算通過。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from fx.screen.v2_holdout_status import second_round_verdict
from fx.screen.v2_lineage import LineageLedger

SYMBOL, FAMILY = "EURUSD", "fam_a"


@pytest.fixture
def paths(tmp_path):
    ledger, audit = tmp_path / "ledger.sqlite3", tmp_path / "audit.jsonl"
    LineageLedger(ledger)                                       # 建表
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("INSERT INTO families(symbol,family_id,classification,source_evidence,source_hash,n) "
                   "VALUES(?,?,?,?,?,?)", (SYMBOL, FAMILY, "A", "{}", "h", 1))
        for seq, code in ((1, "strat_a"), (2, "strat_b")):
            db.execute("INSERT INTO versions(symbol,family_id,version_id,sequence,strategy_code,freeze_fingerprints,"
                       "source_evidence) VALUES(?,?,?,?,?,?,?)",
                       (SYMBOL, FAMILY, f"{code}:v1", seq, code, "{}", "{}"))
    settings = {"screen_v2": {"family_ledger": str(ledger), "second_round_audit": str(audit)}}
    return ledger, audit, settings


def reserve(ledger, version_id, status, rid="r1"):
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("INSERT INTO holdout_reservations(reservation_id,symbol,family_id,version_id,request_id,start_utc,"
                   "end_exclusive_utc,ruleset_id,rules_hash,status) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (rid, SYMBOL, FAMILY, version_id, "q-" + rid, "2024-01-01T00:00:00Z", "2026-12-01T00:00:00Z",
                    "two_round_v2", "x" * 64, status))


def audit(path, *events):
    with path.open("a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def event(kind, rid="r1", version_id="strat_a:v1", **kw):
    return {"event": kind, "reservation_id": rid, "symbol": SYMBOL, "family_id": FAMILY, "version_id": version_id, **kw}


def test_passed_needs_consumed_reservation_and_complete_event(paths):
    ledger, log, settings = paths
    reserve(ledger, "strat_a:v1", "consumed")
    audit(log, event("reserved"), event("complete", holdout={"passed": True, "n_trades": 12, "expectancy_pips": 1.5}))
    v = second_round_verdict("strat_a", 1, settings=settings)
    assert v["passed"] and v["state"] == "passed" and v["n_trades"] == 12 and v["family_id"] == FAMILY
    assert not second_round_verdict("strat_a", 2, settings=settings)["passed"]          # 別的版本
    other = second_round_verdict("strat_b", 1, settings=settings)                       # 同家族別的版本
    assert not other["passed"] and other["state"] == "other_version" and "strat_a:v1" in other["detail"]


def test_nothing_recorded_means_not_passed(paths, tmp_path):
    _, _, settings = paths
    assert second_round_verdict("strat_a", 1, settings=settings)["state"] == "none"
    missing = {"screen_v2": {"family_ledger": str(tmp_path / "nope.sqlite3"),
                             "second_round_audit": str(tmp_path / "nope.jsonl")}}
    v = second_round_verdict("strat_a", 1, settings=missing)
    assert not v["passed"] and v["state"] == "none"
    assert not (tmp_path / "nope.sqlite3").exists()                                      # 只讀，不建檔
    assert second_round_verdict("strat_a", None, settings=settings)["state"] == "none"


@pytest.mark.parametrize("status, events, state", [
    ("reserved", [event("reserved")], "reserved"),
    ("failed_closed", [event("reserved"), event("failed_closed", reason="x")], "failed"),
    ("consumed", [event("reserved")], "mismatch"),                                       # 讀過保留段卻沒有終局
    ("consumed", [event("complete", holdout={"passed": False})], "mismatch"),
    ("consumed", [event("complete", version_id="strat_b:v1", holdout={"passed": True})], "mismatch"),
    ("consumed", [event("complete", rid="other", holdout={"passed": True})], "mismatch"),
    ("consumed", [event("complete", holdout={"passed": True}), event("failed_closed")], "failed"),
])
def test_anything_short_of_a_matching_pass_fails_closed(paths, status, events, state):
    ledger, log, settings = paths
    reserve(ledger, "strat_a:v1", status)
    audit(log, *events)
    v = second_round_verdict("strat_a", 1, settings=settings)
    assert not v["passed"] and v["state"] == state


def test_corrupt_ledger_is_unreadable_not_passed(tmp_path):
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"not a database" * 100)
    v = second_round_verdict("strat_a", 1, settings={"screen_v2": {"family_ledger": str(bad),
                                                                     "second_round_audit": str(tmp_path / "a")}})
    assert not v["passed"] and v["state"] == "unreadable"


def test_default_settings_are_the_isolated_test_paths():
    """conftest 把 screen_v2 帳本與審計改指臨時目錄：預設讀法在測試裡不會碰真帳本。"""
    assert second_round_verdict("strat_a", 1)["state"] == "none"
