"""紙上偏差歸因。所有帳戶、目標、報告與 SQLite 帳本均由測試臨時建立。"""
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fx.live.paper_evidence import inspect_evidence


PIPE, SID = "test-h1", "fxnext:synthetic:123"
EPOCH = datetime(2020, 3, 2, 5, tzinfo=timezone.utc)
KEY, LEG = "2020-03-02T05:00Z|long|1", "20200302T0500Z-L-1"
ITEM = KEY + "#exec_entry"
QUOTE = {"ask": 1.1044, "bid": 1.1043}
CHECK = {"ok": False, "lane": 1.1022, "paper": 1.1044, "diff_pips": 22.0, "spread_pips": 1.0, "allow_pips": 2.0}
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_paper_evidence.py"


def when(seconds):
    return EPOCH + timedelta(seconds=seconds)


def start(server="A", login=7):
    return {"account": {"login": login, "server": server}, "strategies": {PIPE: SID}, "paper": [SID]}


def actual(server="A", login=7):
    return {"account": {"login": login}, "server": server}


def target(seq=32, bar=0, expires=40):
    leg = {"leg_id": LEG, "side": "long", "entry_time": when(0).isoformat(), "entry_price": 1.1022, "symbol": "EURUSD"}
    return {"book": {"pipeline": PIPE, "strategy_id": SID, "status": "ok", "seq": seq, "positions": [leg],
                     "as_of_bar": when(bar).isoformat(), "valid_until": when(expires).isoformat(),
                     "risk_basis": {"pip_size": 0.0001}}}


def decision(seq=32, accepted=False, reason="usd_short_exposure", leg=LEG):
    return {"paper": True, "inputs": {"strategy": {"id": SID},
            "action": {"action": "open", "leg_id": leg, "seq": seq, "strategy": SID, "sym": "EURUSD"},
            "intent": {"direction": "long", "symbol": "EURUSD"}},
            "decision": {"accepted": accepted, "reasons": [] if accepted else [reason]}}


def fill():
    return {"op": "open", "action": "open", "leg_id": LEG, "side": "long", "sym": "EURUSD", "seq": 33,
            "risk_decision": 1060, "signal_price": 1.1022, "price": 1.1044, "quote": QUOTE}


def history():
    return [
        (-200, "gateway_start", None, start()), (-199, "book", None, actual()),
        (-1, "paper_decision", SID, decision(reason="before")),
        (3, "target", SID, target()), (4, "paper_decision", SID, decision()),
        (5, "gate", None, {"reasons": ["總開關關閉（只算不送）", "沒有新鮮的 EA 持倉快照"]}),
        (6, "paper_decision", SID, decision(seq=31, reason="wrong_seq")),
        (7, "paper_decision", SID, decision(leg=LEG+".p1", reason="other_leg")),
        (8, "paper_decision", "foreign", decision(reason="another_strategy")),
        (9, "risk_decision", SID, decision(reason="real_account")),
        (10, "book_rejected", None, {}), (11, "paper_decision", SID, decision(reason="rejected_identity")),
        (12, "book_identity_ok", None, {}), (13, "paper_decision", SID, decision()),
        (40, "plan", SID, {"paper": True, "seq": 32, "dry": True, "notes": ["目標已過期（valid_until 已過）"]}),
        (41, "paper_decision", SID, decision(reason="expired")),
        (43, "gateway_start", None, start("B", 9)), (44, "book", None, actual("B", 9)),
        (45, "target", SID, target(33, 40, 150)), (46, "paper_decision", SID, decision(33, reason="other_login")),
        (50, "gateway_start", None, start()), (51, "book", None, actual("B")),
        (52, "target", SID, target(33, 50, 150)), (53, "paper_decision", SID, decision(33, reason="wrong_server")),
        (54, "book", None, actual()), (55, "risk_ready", None, {"why": "gateway_start"}),
        (56, "paper_decision", SID, decision(33)), (60, "paper_decision", SID, decision(33, accepted=True)),
        (62, "paper_fill", SID, fill()), (63, "paper_decision", SID, decision(33, reason="after_fill")),
    ]


def make_files(root, events=None, wal=False):
    report, journal = root / "report.json", root / "journal.sqlite"
    mismatch = {"id": ITEM, "trade": KEY, "check": "exec_entry", "category": "執行偏差",
                "lane": {"price": 1.1022}, "reference": {"paper_price": 1.1044, "quote": QUOTE}, "explained": False}
    report.write_text(json.dumps({"schema": "fx.live_compare", "schema_version": 1, "pipeline": PIPE,
                      "strategy_id": SID, "start_utc": when(-400).isoformat(), "generated_at": when(600).isoformat(),
                      "mismatches": [mismatch], "rows_file": "trades.jsonl", "summary": {"unexplained": 1, "pass": False}}))
    lane = {"leg_id": LEG, "side": "long", "seq": 1, "entry_price": 1.1022, "entry_time": when(0).isoformat(),
            "signal_bar": when(0).isoformat(), "exit_bar": when(180).isoformat()}
    (root / "trades.jsonl").write_text(json.dumps({"key": KEY, "lane": lane, "paper": {"entry_price": 1.1044},
                                      "checks": {"exec_entry": CHECK}, "mismatches": [ITEM]}) + "\n")
    (root / "explanations.json").write_text('{"items":{}}')
    db = sqlite3.connect(journal)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, at REAL, at_utc TEXT, kind TEXT, strategy TEXT, data TEXT)")
    for t, kind, sid, d in sorted(events if events is not None else history()):
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
                   (1000+t, when(t).timestamp(), when(t).isoformat(), kind, sid, json.dumps(d)))
    db.commit()
    return report, journal, db


def sources(root):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir() if p.is_file()}


def test_cli_traces_one_entry_in_open_wal_without_writing_source(tmp_path):
    report, journal, db = make_files(tmp_path, wal=True)
    try:
        assert Path(str(journal) + "-wal").stat().st_size > 0
        before = sources(tmp_path)
        cmd = [sys.executable, "-B", str(SCRIPT), "--report", str(report), "--journal", str(journal), "--item", ITEM]
        proc = subprocess.run([*cmd, "--json"], check=True, capture_output=True, text=True)
        doc = json.loads(proc.stdout)
        item, = doc["items"]
        assert doc["reported_unexplained"] == 1 and doc["reported_pass"] is False
        assert item["status"] == "已核對帳本事件" and item["reported_explained"] is False
        ev = item["evidence"]
        assert ev["rejected_decisions"] == 3 and set(ev["rejections"]) == {"usd_short_exposure"}
        assert ev["rejections"]["usd_short_exposure"]["first"]["id"] == 1004
        assert ev["rejections"]["usd_short_exposure"]["last"]["id"] == 1056
        assert {k: v["count"] for k, v in ev["observations"].items()} == {
            "目標過期而暫停新增動作": 1, "沒有新鮮的 EA 持倉快照": 1, "網關重啟後風控就緒": 1}
        assert ev["first_target"]["id"] == 1003 and ev["fill_target"]["seq"] == 33
        assert ev["approved_decision"]["id"] == 1060 and ev["fill"]["id"] == 1062
        assert ev["signal_to_fill_seconds"] == 62 and ev["account"] == {"login": 7, "server": "A"}
        output = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
        assert "原報告未通過" in output and "#1060 放行" in output and "3.00 點" in output
        assert sources(tmp_path) == before
    finally:
        db.close()


@pytest.mark.parametrize("problem", [
    "wrong_accepted_leg", "wrong_accepted_seq", "link_to_reject", "unmatched_quote", "expired_target",
    "wrong_position", "other_pipeline", "target_removed", "duplicate_fill", "after_trade", "after_report",
    "missing_actual", "wrong_account", "missing_first_target", "conflicting_seq", "wrong_pip",
])
def test_incomplete_or_conflicting_provenance_yields_no_attribution(tmp_path, problem):
    events = history()
    data = {t: d for t, _, _, d in events}
    if problem == "wrong_accepted_leg":
        data[60]["inputs"]["action"]["leg_id"] = "another"
    elif problem == "wrong_accepted_seq":
        data[60]["inputs"]["action"]["seq"] = 32
    elif problem == "link_to_reject":
        data[62]["risk_decision"] = 1056
    elif problem == "unmatched_quote":
        data[62]["quote"] = {"ask": 1.1044, "bid": 1.1010}
    elif problem == "expired_target":
        data[52]["book"]["valid_until"] = when(61).isoformat()
    elif problem == "wrong_position":
        data[52]["book"]["positions"][0]["entry_time"] = when(-500).isoformat()
    elif problem == "other_pipeline":
        data[52]["book"]["pipeline"] = "other"
    elif problem == "target_removed":
        empty = target(34, 20, 40)
        empty["book"]["positions"] = []
        events.append((20, "target", SID, empty))
    elif problem == "duplicate_fill":
        events.append((64, "paper_fill", SID, fill()))
    elif problem in ("after_trade", "after_report"):
        events = [(200 if problem == "after_trade" else 800, k, s, d) if t == 62 else (t, k, s, d)
                  for t, k, s, d in events]
    elif problem == "missing_actual":
        events = [e for e in events if e[0] != 54]
    elif problem == "wrong_account":
        data[50]["account"]["login"] = 9
        data[54]["account"]["login"] = 9
    elif problem == "missing_first_target":
        events = [e for e in events if e[0] != 3]
    elif problem == "conflicting_seq":
        events.append((58, "target", SID, target(33, 51, 180)))
    elif problem == "wrong_pip":
        data[52]["book"]["risk_basis"]["pip_size"] = 0.01
    report, journal, db = make_files(tmp_path, events)
    db.close()
    if problem == "after_report":
        rows = tmp_path / "trades.jsonl"
        row = json.loads(rows.read_text())
        row["lane"]["exit_bar"] = None
        rows.write_text(json.dumps(row) + "\n")
    item, = inspect_evidence(report, journal, account=(7, "A"))["items"]
    assert item["status"] == "證據不足" and "evidence" not in item


def test_stale_row_or_unknown_selection_is_reported(tmp_path):
    report, journal, db = make_files(tmp_path)
    db.close()
    rows = tmp_path / "trades.jsonl"
    row = json.loads(rows.read_text())
    row["checks"]["exec_entry"]["lane"] = 1.109
    rows.write_text(json.dumps(row) + "\n")
    item, = inspect_evidence(report, journal)["items"]
    assert item["status"] == "證據不足" and "數值" in item["detail"]
    with pytest.raises(ValueError, match="不在這份報告"):
        inspect_evidence(report, journal, item_ids=["missing"])
