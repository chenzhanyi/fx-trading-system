"""已回傳的正式 E2/E3 格式、合成倉位；不建連線，不建立或推送策略包。"""
import copy
import json

import pytest

from fx.diag.package_field_check import check
from fx.edge import shadow_protocol as sp
from fx.edge.outbox import Outbox, atomic_write_json, iso
from fx.live.target_book import derive_native, encode_book, intent_sha256
from scripts import check_edge_package_handoff as cli

HOST, PIPE = "desk", "synthetic"
T0 = 1_530_000_000
IDENT = {"config_sha256": "e" * 64, "strategy_sha256": "f" * 64}
CFG = {"id": PIPE, "symbol": "EURUSD", "strategy": "unit", "version": 1, "deps_sha256": "a" * 64,
       "sheet_sha256": "b" * 64, "code_sha256": "c" * 64, "timeframe": "M1",
       "spec": {"pip_size": 0.0001, "contract_size": 100000, "lot_step": 0.01, "min_lot": 0.01},
       "sizing": {"mode": "fixed", "lots": 0.1}, "initial_balance": 1000}


def at(minute):
    return iso(T0 + minute * 60)


def position(trade, minute):
    return {"trade_id": trade, "direction": "long", "lots": 0.1, "stop": 1.09, "initial_stop": 1.09,
            "target": 1.12, "signal_time": at(minute - 1), "entry_time": at(minute), "entry_price": 1.1}


class Returned:
    def __init__(self, tmp):
        self.directory = tmp / HOST
        self.outbox = Outbox(self.directory / "outbox", writer=True)
        self.counts = {k: 0 for k in sp.COUNT_KEYS}
        self.target_seq = 0

    def emit(self, kind, path, body):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        rec = self.outbox.append(kind, path, raw, T0 + self.outbox.last_seq)
        atomic_write_json(self.directory / "cursor.json", {"seq": rec["seq"], "h": rec["h"]})

    def event(self, minute, version, kind, detail):
        self.emit("package_event", str(version), {"v": 1, "workstation": HOST, "version": version,
                                                 "pipeline": PIPE, "at": at(minute), "event": kind, "detail": detail})

    def evidence(self, minute, trade, *, n_closed, projection=None, snapshot=True, closed=None, unknown=False):
        self.target_seq += 1
        snap = {"n_decisions": minute, "n_closed": n_closed, "position": trade, "pending": None, "order": None,
                "balance": 1000, "equity": 1000}
        book = derive_native(snap, CFG, seq=self.target_seq, as_of_bar=at(minute), valid_until=at(minute + 2),
                             recorded_at=at(minute), shadow_as_of=at(minute))
        if projection == "flat":
            book["positions"] = []
        elif projection == "wrong_stop":
            book["positions"][0]["stop"] = 1.08
        book["intent_sha256"] = intent_sha256(book)
        self.emit("target_book", PIPE, encode_book(book).encode())
        if not snapshot:
            return
        if unknown:
            del snap["position"]
        st = json.dumps({"as_of": at(minute), "execution": snap})
        if closed:
            delta = {**IDENT, "status": st, "ledger": [["trades", self.counts["trades"], json.dumps(closed)]],
                     "skips": [], "bars": []}
            self.emit(sp.KIND_COMMIT, PIPE, sp.commit_bodies(PIPE, self.counts, delta)[0])
            self.counts["trades"] += 1
        else:
            self.emit(sp.KIND_STATUS, PIPE, sp.status_body(PIPE, self.counts, IDENT, st))

    def scenario(self, fault=None):
        state = {"role": "active", "active_since": at(3), "retire_at": None}
        old = position(1, 2) if fault != "always_flat" else None
        self.evidence(4, old, n_closed=0, projection=None if fault == "adopted" else "flat",
                      snapshot=(fault != "missing_snapshot"), unknown=(fault == "malformed_snapshot"))
        self.event(3, 1, "entry_effective", {"change": "added", "entry_state": state, "effective_at": at(3)})
        opened = position(2, 6)
        self.evidence(7, opened, n_closed=1, snapshot=(fault != "no_prior"))
        state = {**state, "role": "retiring", "retire_at": at(8)}
        self.event(8, 2, "entry_effective", {"change": "removed", "entry_state": state, "effective_at": at(8)})
        held = position(2, 9) if fault == "new_risk" else opened
        self.evidence(9, copy.deepcopy(held), n_closed=1,
                      projection={"released_early": "flat", "wrong_stop": "wrong_stop"}.get(fault))
        if fault == "still_held":
            self.evidence(10, opened, n_closed=1)
        if fault in ("unreported_stop", "same_stop"):
            trade = {**opened, "stop": 1.1 if fault == "unreported_stop" else opened["stop"]}
            snap = {"n_decisions": 10, "n_closed": 1, "position": trade, "pending": None, "order": None,
                    "balance": 1000, "equity": 1000}
            st = json.dumps({"as_of": at(10), "execution": snap})
            self.emit(sp.KIND_STATUS, PIPE, sp.status_body(PIPE, self.counts, IDENT, st))
        close = {"trade_id": 2, "entry_time": opened["entry_time"],
                 "exit_time": at({"early_trade": 8, "still_held": 9}.get(fault, 10))}
        self.evidence(11, None, n_closed=2, closed=None if fault == "no_exit" else close)
        if fault != "no_receipt":
            self.event(11, 2, "retired_done", {"entry_state": state, "as_of_bar": at(11),
                                               "seq": 3 if fault == "wrong_receipt" else self.target_seq})


@pytest.fixture
def returned(tmp_path):
    w = Returned(tmp_path)
    try:
        yield w
    finally:
        w.outbox.close()


def test_normal_entry_reads_only_returned_records_without_writes(returned, capsys):
    returned.scenario()
    host = returned.directory

    def files():
        return {p.relative_to(host): (p.stat().st_mtime_ns, p.read_bytes()) for p in host.rglob("*") if p.is_file()}
    before = files()
    assert cli.main(["--host", HOST, "--edge-dir", str(host.parent)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert before == files() and report["result"] == "通過"
    added, removed = (report["rules"][k]["cases"][0] for k in ("added", "removed"))
    assert added["evidence"][0]["leg_id"] == "t1" and removed["evidence"][0]["leg_id"] == "t2"
    assert removed["evidence"][1]["close_record_seq"] > removed["evidence"][0]["shadow_seq"]
    assert cli.main(["--host", HOST, "--edge-dir", str(host.parent), "--version", "2", "--rule", "removed",
                     "--pipeline", PIPE]) == 0


@pytest.mark.parametrize("fault,rule,result", [
    ("adopted", "added", "未通過"), ("missing_snapshot", "added", "未驗"), ("malformed_snapshot", "added", "未驗"),
    ("always_flat", "added", "未驗"), ("released_early", "removed", "未通過"), ("wrong_stop", "removed", "未通過"),
    ("unreported_stop", "removed", "未驗"), ("same_stop", "removed", "通過"),
    ("early_trade", "removed", "未通過"), ("still_held", "removed", "未通過"),
    ("new_risk", "removed", "未通過"), ("wrong_receipt", "removed", "未通過"),
    ("no_exit", "removed", "未驗"), ("no_receipt", "removed", "未驗"), ("no_prior", "removed", "未驗")])
def test_partial_evidence_and_rule_violations(returned, fault, rule, result):
    returned.scenario(fault=fault)
    report = check(returned.directory, rule=rule)
    case = report["rules"][rule]["cases"][0]
    assert report["result"] == case["result"] == result and case["reason"]


def test_empty_or_wrong_scope_and_corrupted_mirror_never_pass(returned, capsys):
    assert cli.main(["--host", HOST, "--edge-dir", str(returned.directory.parent)]) == 1
    assert json.loads(capsys.readouterr().out)["result"] == "未驗"
    returned.scenario()
    assert check(returned.directory, pipeline="different")["result"] == "未驗"
    file = next((returned.directory / "outbox").glob("*.jsonl"))
    lines = file.read_bytes().splitlines(keepends=True)
    file.write_bytes(b"".join(lines[0:2] + lines[3:]))
    assert check(returned.directory)["result"] == "未驗"


def test_observation_since_restart_keeps_prior_failures_and_old_position_evidence(returned, capsys):
    returned.scenario(fault="adopted")
    original = check(returned.directory)
    boundary = original["rules"]["added"]["cases"][0]["effective_event_seq"]
    assert cli.main(["--host", HOST, "--edge-dir", str(returned.directory.parent),
                     "--after-seq", str(boundary)]) == 1
    after = json.loads(capsys.readouterr().out)
    window = after.pop("observation")
    assert after == original and after["result"] == "未通過"
    assert window["rules"]["added"]["changes"] == 0
    assert window["rules"]["removed"] == {"changes": 1, "passed": 1, "failed": 0, "unverified": 0}


def test_empty_or_unavailable_observation_never_claims_a_new_handoff(returned):
    returned.scenario(fault="missing_snapshot")
    tail = returned.outbox.last_seq
    for cursor in (-1, True, tail + 1):
        invalid = check(returned.directory, after_seq=cursor)
        assert invalid["result"] == "未驗" and "observation" not in invalid
    report = check(returned.directory, after_seq=tail)
    assert report["result"] == "未驗"
    assert all(row["changes"] == 0 for row in report["observation"]["rules"].values())
    file = next((returned.directory / "outbox").glob("*.jsonl"))
    file.write_bytes(b"".join(file.read_bytes().splitlines(keepends=True)[2:]))
    trimmed = check(returned.directory, after_seq=0)
    assert trimmed["result"] == "未驗" and "觀察起點" in trimmed["reason"]
