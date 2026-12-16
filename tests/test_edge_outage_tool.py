"""假工作站在記憶體內開關回傳，虛擬時鐘前進一天，併帳使用正式的分片、拉取與併帳器。"""
import json
import threading

import pytest

from fx.diag import outage_drill as drill
from fx.edge import shadow_protocol as sp
from fx.edge.outbox import Outbox, atomic_write_json, iso
from fx.edge.pull import Puller
from fx.shadow import edge_apply as ea
from fx.shadow.journal import Journal
from scripts import edge_outage_drill as cli

T0 = 1_530_000_000.0


class Session:
    def __init__(self, messages, acknowledged):
        self.messages = iter(messages)
        self.ack = acknowledged
        self.closed = False

    def recv(self, _timeout):
        return next(self.messages)

    def close(self):
        self.closed = True


class FakeDesk:
    def __init__(self, tmp):
        self.root, self.edge = tmp / "shadow", tmp / "edge"
        self.host, self.name = "ws", "lane"
        self.directory = self.edge / self.host
        self.ws = Outbox(tmp / "station", writer=True)
        self.stop = threading.Event()
        self.t = T0
        self.p = Puller(self.host, self.edge, lambda *args: (200, b""), now=lambda: self.t)
        self.sessions = []
        self.offsets = []
        self.registry = ea.update_registry(self.root, lambda _: {self.name: {"host": self.host, "phase": "parallel",
                                                                             "since": iso(T0 - 100)}})
        self.journal = Journal(ea.parallel_dir(self.edge, self.host, self.name))
        self.journal.create({"id": self.name}, b"synthetic")
        self.applier = ea.EdgeApplier(self.root, self.edge, verify=False)
        self.args = ["--host", self.host, "--edge-dir", str(self.edge), "--shadow-dir", str(self.root)]
        self.delay = drill.DAY
        self.source_delay = 200
        self.ws.append("synthetic", "", b"{}", self.t)

    def delta(self):
        with self.journal.connect() as db:
            base, identity = sp.counts(db), sp.identity(db)
        delta = {**identity, "bars": [[2, '{"time":2}'], [3, '{"time":3}']], "skips": [],
                 "ledger": [["trades", 0, '{"trade_id":1}']], "status": '{"state":"current"}'}
        for body in sp.commit_bodies(self.name, base, delta, max_bars=1):
            self.ws.append(sp.KIND_COMMIT, self.name, body, T0 + self.source_delay)

    def session(self, from_seq):
        self.offsets.append(from_seq)
        tail = self.ws.last_seq
        if from_seq > 1:
            # 復連握手後又有一筆，不能延後 24 小時這批的驗收尾號。
            self.ws.append("synthetic", "", b"{}", self.t + 1)
        messages = [{"type": "hello", "from": from_seq, "last_seq": tail}]
        messages.extend({"type": "rec", "rec": r} for r in self.ws.read(from_seq))
        session = Session(messages, self.ack)
        self.sessions.append(session)
        return session

    def ack(self, seq):
        if seq == 1:
            self.applier.run_once(self.registry)
            assert not (self.directory / "outage-drills").exists()
            assert drill.preflight(self.directory, self.root, self.t)["ok"]
            assert not (self.directory / "outage-drills").exists()
            assert drill.start(self.directory, self.root, self.t)["phase"] == "pause"
            assert not drill.start(self.directory, self.root, self.t)["ok"]
        else:
            self.t += 2
            if seq == self.ws.last_seq:
                self.stop.set()

    def sleep(self, seconds):
        assert seconds == 1.0 and len(self.sessions) == 1 and self.sessions[0].closed
        assert drill.status(self.directory, self.t)["paused"]["seq"] == 1
        assert self.p.cursor["seq"] == 1 and self.p.status["state"] == "drill_paused"
        self.delta()
        self.t += self.delay
        assert drill.status(self.directory, self.t)["offline_seconds"] == self.delay
        report = drill.finish(self.directory, self.root, self.t)
        assert report["result"] == "等待" and report["released_at"] == iso(self.t)
        self.t += 4

    def run(self):
        assert self.p.run_forever(self.session, stop=self.stop, sleep=self.sleep) == 0
        assert self.offsets == [1, 2] and all(s.closed for s in self.sessions)
        assert drill.finish(self.directory, self.root, self.t)["result"] == "等待"
        self.applier.run_once(self.registry)


@pytest.fixture
def desk(tmp_path):
    desk = FakeDesk(tmp_path)
    try:
        yield desk
    finally:
        desk.p.close()
        desk.ws.close()


def test_four_actions_verified_prefix_and_first_catchup_time(desk, monkeypatch, capsys):
    desk.run()
    monkeypatch.setattr(cli.time, "time", lambda: desk.t + 10_000)
    assert cli.main(desk.args + ["--finish", "--wait-seconds", "0"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["result"] == "通過" and result["head"]["seq"] == result["caught"]["seq"] == 3
    assert result["mirrored_records"] == 2 and result["records_during_outage"] == 2
    assert result["missing_records"] == result["duplicate_records"] == 0
    assert result["shadow"]["lane"]["matched_rows"] == 3 and result["catchup_seconds"] == 6
    assert result["offline_seconds"] == 86400
    assert cli.main(desk.args + ["--status"]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert drill.finish(desk.directory, desk.root, desk.t) == result


@pytest.mark.parametrize("damage", ["gap", "duplicate", "wrong_ledger", "reject", "alarm", "registry",
                                    "short", "outside"])
def test_incomplete_and_contradictions_never_pass(desk, damage):
    if damage == "short":
        desk.delay = drill.DAY - 1
    if damage == "outside":
        desk.source_delay = drill.DAY + 2
    desk.run()
    if damage in ("gap", "duplicate"):
        segment = next(f for f in (desk.directory / "outbox").glob("*.jsonl")
                       if any(json.loads(line)["seq"] == 2 for line in f.read_bytes().splitlines()))
        lines = segment.read_bytes().splitlines(keepends=True)
        cut = next(i for i, line in enumerate(lines) if json.loads(line)["seq"] == 2)
        lines[cut:cut + 1] = [] if damage == "gap" else [lines[cut], lines[cut]]
        segment.write_bytes(b"".join(lines))
    elif damage == "wrong_ledger":
        with desk.journal.connect(write=True) as db:
            db.execute("UPDATE ledger SET row = '{}' WHERE seq = 0")
    elif damage == "reject":
        (desk.directory / "rejected.jsonl").write_text('{"seq":2,"status":422}\n')
    elif damage == "alarm":
        atomic_write_json(desk.directory / "alarm.json", {"reason": "synthetic"})
    elif damage == "registry":
        ea.update_registry(desk.root, lambda _: {})
    got = drill.finish(desk.directory, desk.root, desk.t)
    assert got["phase"] == "finished" and got["result"] in ("未驗", "未通過")
    assert got["reason"]
    if damage == "gap":
        assert "missing_records" not in got


def test_non_shadow_tail_cannot_hide_contradictory_account_state(desk):
    desk.run()
    assert drill.status(desk.directory, desk.t)["head"]["seq"] == 3
    assert drill.cursor_at(desk.directory / "shadow_apply.json")["seq"] == 4
    desk.journal.set_status({"state": "contradiction"})
    report = drill.finish(desk.directory, desk.root, desk.t)
    assert report["result"] == "未通過" and "快照" in report["reason"]


def test_later_shadow_update_must_match_without_moving_the_outage_boundary(desk):
    desk.run()
    with desk.journal.connect() as db:
        base, identity = sp.counts(db), sp.identity(db)
    later = sp.status_body(desk.name, base, identity, '{"state":"later"}')
    desk.p.handle(desk.ws.append(sp.KIND_STATUS, desk.name, later, desk.t))
    desk.applier.run_once(desk.registry)
    report = drill.finish(desk.directory, desk.root, desk.t)
    assert report["head"]["seq"] == 3 and report["mirrored_records"] == 2
    assert report["shadow_confirmed_through_seq"] == 5 and report["result"] == "通過"


def test_old_puller_missing_or_wrong_host_preflight_does_not_write(tmp_path, capsys):
    args = ["--host", "ws", "--edge-dir", str(tmp_path / "edge"), "--shadow-dir", str(tmp_path / "shadow")]
    before = set(tmp_path.iterdir())
    assert cli.main(args + ["--plan"]) == 1 and set(tmp_path.iterdir()) == before
    assert not json.loads(capsys.readouterr().out)["ok"]
    host = tmp_path / "edge" / "ws"
    atomic_write_json(host / "pull_status.json", {"state": "connected", "host": "ws", "last_contact": iso(T0)})
    assert cli.main(args + ["--start"]) == 1 and not (host / "outage-drills").exists()
    assert cli.main(["--host", "../escape", *args[2:], "--start"]) == 1
    assert not (tmp_path / "escape").exists()


def test_cancel_before_pause_ack_releases_without_waiting_for_station(desk):
    desk.p.handle(desk.ws.read(1)[0])
    desk.p.status.update(state="connected", last_contact=iso(desk.t), remote_last_seq=1)
    desk.p.write_status(force=True)
    desk.applier.run_once(desk.registry)
    assert drill.start(desk.directory, desk.root, desk.t)["phase"] == "pause"
    final = drill.finish(desk.directory, desk.root, desk.t)
    assert final["result"] == "未驗" and not desk.p.drill.pausing()


def setup_baseline(desk):
    desk.p.handle(desk.ws.read(1)[0])
    desk.p.status.update(state="connected", last_contact=iso(desk.t), remote_last_seq=1)
    desk.p.write_status(force=True)
    desk.applier.run_once(desk.registry)
    return drill.start(desk.directory, desk.root, desk.t)


def restart(desk):
    desk.p.close()
    desk.p = Puller(desk.host, desk.edge, lambda *args: (200, b""), now=lambda: desk.t)
    desk.stop = threading.Event()
    return desk.p


def test_pause_and_recovery_restarts_keep_original_receipts(desk):
    setup_baseline(desk)

    def no_session(_):
        pytest.fail("已暫停的 Mac 不會建立回傳連線")

    def stop_while_paused(_):
        desk.stop.set()

    for delay in (0, 100):
        desk.t += delay
        restart(desk).run_forever(no_session, stop=desk.stop, sleep=stop_while_paused)
        assert drill.status(desk.directory, desk.t)["paused"]["at"] == iso(T0)
    desk.delta()
    desk.t = T0 + drill.DAY
    assert drill.finish(desk.directory, desk.root, desk.t)["result"] == "等待"

    def limited(first, last):
        def open_session(from_seq):
            assert from_seq == first
            messages = [{"type": "hello", "from": from_seq, "last_seq": desk.ws.last_seq}]
            messages.extend({"type": "rec", "rec": r} for r in desk.ws.read(from_seq) if r["seq"] <= last)
            return Session(messages, lambda seq: desk.stop.set() if seq == last else None)
        return open_session

    desk.t += 2
    restart(desk).run_forever(limited(2, 2), stop=desk.stop)
    assert drill.status(desk.directory, desk.t)["head"]["seq"] == 3
    desk.ws.append("synthetic", "", b"{}", desk.t)
    desk.t += 7
    restart(desk).run_forever(limited(3, 4), stop=desk.stop)
    desk.applier.run_once(desk.registry)
    report = drill.finish(desk.directory, desk.root, desk.t)
    assert report["result"] == "通過" and report["catchup_seconds"] == 9
    assert report["head"]["seq"] == report["caught"]["seq"] == 3


@pytest.mark.parametrize("restore_control", [True, False])
@pytest.mark.parametrize("damage", [None, {"phase": []}, {"phase": {}}, {"id": 10**31},
                                    {"id": "8" * 32}, {"registry": {}}])
def test_damaged_control_does_not_stop_normal_pull_or_pass_audit(desk, restore_control, damage):
    setup_baseline(desk)
    assert desk.p.drill.pausing() and desk.p.drill.paused(desk.p.cursor, desk.p.mirror)
    control = desk.directory / "outage-drills" / "control.json"
    saved = control.read_bytes()
    if damage is None:
        control.write_bytes(b"{")
    else:
        atomic_write_json(control, {**json.loads(saved), **damage})
    desk.t += drill.DAY
    rec = desk.ws.append("synthetic", "offline", b"{}", desk.t)
    restart(desk)
    session = Session([{"type": "hello", "from": 2, "last_seq": 2}, {"type": "rec", "rec": rec}],
                      lambda _: desk.stop.set())
    assert desk.p.run_forever(lambda _: session, stop=desk.stop) == 0 and desk.p.cursor["seq"] == 2
    if restore_control:
        control.write_bytes(saved)
    report = drill.finish(desk.directory, desk.root, desk.t)
    assert report["result"] == "未驗" and report["phase"] == "finished" and not desk.p.drill.pausing()


def test_restart_with_missing_catchup_receipt_stays_unverified(desk):
    desk.run()
    report = drill.status(desk.directory, desk.t)
    (desk.directory / "outage-drills" / report["id"] / "caught.json").unlink()
    assert drill.finish(desk.directory, desk.root, desk.t)["result"] == "未驗"


def test_first_reconnection_must_match_the_paused_cursor(desk):
    desk.run()
    report = drill.status(desk.directory, desk.t)
    head = desk.directory / "outage-drills" / report["id"] / "head.json"
    atomic_write_json(head, {**report["head"], "cursor_seq": 2})
    result = drill.finish(desk.directory, desk.root, desk.t)
    assert result["result"] == "未通過" and "暫停期間改動" in result["reason"]
