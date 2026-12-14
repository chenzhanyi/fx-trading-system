"""E3 總台匯總：寄件匣鏡像裡的 package_event／target_book ⟹ 事件、狀態、目標單、核對（臨時目錄）。"""
from __future__ import annotations

import base64
import copy
import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from fx.backtest import Open
from fx.edge import package as pk
from fx.edge.outbox import Outbox
from fx.edge.package_gate import derive_gated
from fx.edge.pull import Puller
from fx.live.target_book import encode_book, intent_sha256
from fx.operations import manager_snapshot as ms
from fx.shadow import cli, edge_apply as ea
from fx.shadow import package_mirror as pm
from fx.shadow.journal import Journal

from test_live_target_book import U, run_to

HOST = "h1"
PIPE = "unit-pipe"
T0 = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc).timestamp()


def iso(sec):
    return datetime.fromtimestamp(T0 + sec, timezone.utc).isoformat()


class World:
    def __init__(self, tmp):
        self.root = tmp / "shadow"
        self.data = tmp / "edge"
        self.packages = tmp / "packages"
        self.packages.mkdir()
        self.ob = Outbox(self.data / HOST / "outbox", writer=True)
        self.t = 0.0
        ea.update_registry(self.root, lambda reg: {PIPE: {"host": HOST, "phase": "edge",
                                                          "since": "2026-12-14T00:00:00Z"}})
        # Mac 帳本：一筆在 10:03 決策的多單，跑到第 6 根
        self.cfg, self.snap, self.as_of = run_to({U("10:03"): Open("long", stop=1.0950, target=1.1100)}, 6)
        self.journal = Journal(self.root / PIPE)
        self.journal.create(self.cfg, b"code")
        self.status = {"state": "current", "as_of": self.as_of, "execution": self.snap}
        self.journal.set_status(self.status)
        self.mirror = pm.PackageMirror(self.root, self.data, self.packages)

    def append(self, kind, path, body, *, dt=1.0):
        self.t += dt
        if isinstance(body, dict):
            body = pk.canonical(body)
        return self.ob.append(kind, path, body, T0 + self.t)

    def event(self, event, version, *, pipeline=None, detail=None, reasons=(), at=None, dt=1.0):
        body = {"v": 1, "workstation": HOST, "event": event, "version": version, "package_sha256": None,
                "at": at or iso(self.t + dt), "reasons": list(reasons), "pipeline": pipeline, "detail": detail or {}}
        return self.append(pm.KIND_EVENT, str(version), body, dt=dt)

    def book(self, state, *, seq=1, recorded_at=None, tamper=False, snap=None, as_of=None):
        as_of = as_of or self.as_of
        out = derive_gated(snap or self.snap, self.cfg, state, seq=seq, as_of_bar=as_of,
                           valid_until=as_of + pd.Timedelta(minutes=1),
                           recorded_at=recorded_at or iso(self.t + 2), shadow_as_of=as_of)["book"]
        if tamper:
            out = copy.deepcopy(out)
            out["positions"] = []
            out["intent_sha256"] = intent_sha256(out)
        return out

    def send_book(self, book, *, dt=1.0):
        return self.append(pm.KIND_TARGET, book["pipeline"], encode_book(book).encode("utf-8"), dt=dt)

    def filler(self, dt=10.0):
        return self.append("outbox_recovered", "", b"{}", dt=dt)

    def run(self):
        self.mirror.run_once(ea.read_registry(self.root))
        return self.host

    @property
    def host(self):
        return self.mirror.hosts[HOST]

    @property
    def pdir(self):
        return self.data / HOST / "packages"

    def state(self):
        return json.loads((self.pdir / "state.json").read_text())

    def checks(self):
        return json.loads((self.pdir / "checks.json").read_text())


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.ob.close()


def active_state(since="10:00"):
    return pk.entry_state("active", U(since).isoformat())


def go_active(w, state=None, version=1):
    state = state or active_state()
    w.event("staged", version, detail={"kind": "package", "entries": {PIPE: {"change": "added"}}})
    w.event("entry_effective", version, pipeline=PIPE, detail={"change": "added", "entry_state": state})
    w.event("active", version, detail={"entry_state": {PIPE: state}, "retiring": {}, "retiring_dropped": []})
    return state


# ── 事件與狀態 ───────────────────────────────────────────
def test_events_state_cursor_and_content_dedupe(world):
    w = world
    w.event("received", 1)
    w.event("staged", 1, detail={"kind": "package", "entries": {PIPE: {"change": "added"}}})
    w.run()
    st = w.state()
    assert st["staged_version"] == 1 and st["entries"][PIPE]["status"] == "pending"
    state = active_state()
    w.event("entry_effective", 1, pipeline=PIPE, detail={"change": "added", "entry_state": state})
    act = w.event("active", 1, detail={"entry_state": {PIPE: state}, "retiring": {}, "retiring_dropped": []})
    w.run()
    st = w.state()
    assert (st["active_version"], st["staged_version"], st["max_seen_version"]) == (1, None, 1)
    assert st["entries"][PIPE]["status"] == "active" and st["entries"][PIPE]["gates"][-1]["state"] == state
    events = [json.loads(x) for x in (w.pdir / "events.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["received", "staged", "entry_effective", "active"]
    assert all(isinstance(e["seq"], int) for e in events)
    cursor = json.loads((w.pdir / "cursor.json").read_text())
    assert cursor["seq"] == act["seq"]
    # 工作站崩潰重發同一份位元組（新 seq）⟹ 不重記
    w.append(pm.KIND_EVENT, "1", base64.b64decode(act["body"]))
    w.run()
    assert len((w.pdir / "events.jsonl").read_text().splitlines()) == 4
    # 重新開一個匯總（游標與狀態從檔案讀）⟹ 不重複
    w.mirror = pm.PackageMirror(w.root, w.data, w.packages)
    w.run()
    assert len((w.pdir / "events.jsonl").read_text().splitlines()) == 4 and w.state()["active_version"] == 1


def test_retire_rollback_and_statuses(world):
    w = world
    state = go_active(w)
    retiring = pk.entry_state("retiring", state["active_since"], U("10:30").isoformat())
    w.event("staged", 2, detail={"entries": {PIPE: {"change": "removed"}, "p-new": {"change": "added"}}})
    w.run()
    st = w.state()
    assert st["entries"][PIPE]["status"] == "active" and st["entries"]["p-new"]["status"] == "pending"
    w.event("entry_effective", 2, pipeline=PIPE, detail={"change": "removed", "entry_state": retiring})
    w.run()
    assert w.state()["entries"][PIPE]["status"] == "retiring"
    w.event("retired_done", 2, pipeline=PIPE, detail={"entry_state": retiring})
    w.run()
    assert w.state()["entries"][PIPE]["status"] == "retired"
    w.event("rolled_back", 1, detail={"from": 2, "to": 1, "entries": {PIPE: {"change": "revived"}}})
    w.run()
    st = w.state()
    assert st["staged_version"] == 1 and st["rolled_back"]["from"] == 2 and st["entries"][PIPE]["status"] == "pending"


def test_rejections_raise_alerts_until_superseded(world, monkeypatch):
    w = world
    go_active(w)
    w.event("rejected", 2, reasons=["prev_version=0 不等於本機目前生效版本 1"])
    w.run()
    st = w.state()
    assert st["rejected"]["2"]["reasons"] and any("拒收策略包 v2" in a for a in st["alerts"])
    # 控制台：影子那一列標注意
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    monkeypatch.setenv("FX_EDGE_PULL_DIR", str(w.data))
    row = {"id": "shadow", "detail": "運行中"}
    ms._note_package_alerts(row, w.root)
    assert row["problem_level"] == "attention" and "拒收策略包 v2" in row["error_summary"]
    w.event("staged", 3, detail={"entries": {}})
    w.event("control_rejected", 1, reasons=["from=3 不等於目前版本 1"], detail={"control": {"from": 3, "to": 1}})
    w.run()
    alerts = w.state()["alerts"]
    assert not any("v2" in a for a in alerts) and any("拒收退回指令" in a for a in alerts)
    assert w.state()["max_seen_version"] == 3                  # control_rejected 的版本號不算「見過」


# ── 目標單與核對 ─────────────────────────────────────────
def test_target_book_written_and_matches_mac_recompute(world):
    w = world
    state = go_active(w)
    book = w.book(state, recorded_at=iso(w.t + 1))
    w.send_book(book)
    w.filler()
    w.run()
    lines = (w.data / HOST / "live_targets" / PIPE / "targets.jsonl").read_text().splitlines()
    assert lines == [encode_book(book)]
    ck = w.checks()
    assert ck["pipelines"][PIPE]["match"] == 1 and ck["pending"] == [] and ck["mismatches"] == []
    assert w.state()["alerts"] == []
    # 工作站補送同一份 ⟹ 不重複追加、不重複核對
    w.send_book(book)
    w.filler()
    w.run()
    assert len((w.data / HOST / "live_targets" / PIPE / "targets.jsonl").read_text().splitlines()) == 1
    assert w.checks()["pipelines"][PIPE]["match"] == 1


def test_gate_actually_matters_and_mismatch_alerts(world, monkeypatch):
    w = world
    late = pk.entry_state("active", U("10:05").isoformat())   # 生效在決策之後 ⟹ 工作站不跟這筆倉
    go_active(w, late)
    honest = w.book(late, recorded_at=iso(w.t + 1))
    assert honest["positions"] == []
    w.send_book(honest)
    bad = w.book(active_state(), seq=2, recorded_at=iso(w.t + 1))     # 工作站用錯閘門 ⟹ 跟了這筆倉
    assert bad["positions"]
    w.send_book(bad)
    w.filler()
    w.run()
    ck = w.checks()
    assert ck["pipelines"][PIPE]["match"] == 1 and ck["pipelines"][PIPE]["mismatch"] == 1
    assert ck["mismatches"][0]["seq"] == 2 and "positions" in ck["mismatches"][0]["reason"]
    assert any("目標單核對不符" in a for a in w.state()["alerts"])
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    monkeypatch.setenv("FX_EDGE_PULL_DIR", str(w.data))
    row = {"id": "shadow"}
    ms._note_package_alerts(row, w.root)
    assert row["problem_level"] == "attention" and f"{PIPE} 目標單核對不符" in row["error_summary"]


def test_tampered_intent_is_mismatch(world):
    w = world
    state = go_active(w)
    w.send_book(w.book(state, tamper=True, recorded_at=iso(w.t + 1)))
    w.filler()
    w.run()
    assert w.checks()["pipelines"][PIPE]["mismatch"] == 1


def test_gate_events_after_the_book_in_outbox_order_are_used(world):
    """工作站同一輪先送目標單、後送 entry_effective：等讀到後面的記錄再核對，用 recorded_at 當時的閘門。"""
    w = world
    state = active_state()
    w.event("staged", 1, detail={"entries": {PIPE: {"change": "added"}}})
    eff_at = iso(w.t + 1)
    book = w.book(state, recorded_at=iso(w.t + 2))
    w.send_book(book, dt=3)
    w.run()                                                     # 還沒讀到事件，也沒有更晚的記錄 ⟹ 延後
    assert len(w.checks()["pending"]) == 1 and PIPE not in w.checks()["pipelines"]
    w.event("entry_effective", 1, pipeline=PIPE, detail={"change": "added", "entry_state": state}, at=eff_at)
    w.filler()
    w.run()
    assert w.checks()["pipelines"][PIPE]["match"] == 1 and w.checks()["pending"] == []


def test_settle_wait_lets_last_book_verify_when_outbox_goes_quiet(world, monkeypatch):
    w = world
    state = go_active(w)
    w.send_book(w.book(state, recorded_at=iso(w.t + 1)))
    w.run()
    assert len(w.checks()["pending"]) == 1
    monkeypatch.setattr(pm, "SETTLE_WAIT_S", 0.0)
    w.run()
    assert w.checks()["pipelines"][PIPE]["match"] == 1


def test_deferred_until_ledger_catches_up_then_history_and_skips(world):
    w = world
    state = go_active(w)
    # 工作站已推進到第 8 根；Mac 帳本還停在第 6 根 ⟹ 延後，不報不符
    cfg8, snap8, as_of8 = run_to({U("10:03"): Open("long", stop=1.0950, target=1.1100)}, 8)
    book8 = w.book(state, snap=snap8, as_of=as_of8, recorded_at=iso(w.t + 1))
    w.send_book(book8)
    w.filler()
    w.run()
    assert len(w.checks()["pending"]) == 1 and PIPE not in w.checks()["pipelines"]
    # 併帳器併到第 8 根（observe 記住那一刻），之後又併到第 9 根 ⟹ 用記住的那一刻核對
    w.mirror.observe(cfg8, {"as_of": as_of8, "execution": snap8})
    cfg9, snap9, as_of9 = run_to({U("10:03"): Open("long", stop=1.0950, target=1.1100)}, 9)
    w.journal.set_status({"state": "current", "as_of": as_of9, "execution": snap9})
    w.run()
    assert w.checks()["pipelines"][PIPE]["match"] == 1 and w.checks()["pending"] == []
    # 帳本已越過、又沒記住當時 ⟹ 略過（不是不符）
    w.send_book(w.book(state, seq=2, recorded_at=iso(w.t + 1)))   # 第 6 根那一刻
    w.filler()
    w.run()
    row = w.checks()["pipelines"][PIPE]
    assert row.get("skipped") == 1 and not row.get("mismatch") and "越過" in row["last"]["reason"]
    # 帳本剛好停在那一刻（重啟後沒有記憶）⟹ 直接用帳本
    w.mirror = pm.PackageMirror(w.root, w.data, w.packages)
    w.send_book(w.book(state, seq=3, snap=snap9, as_of=as_of9, recorded_at=iso(w.t + 1)))
    w.filler()
    w.run()
    assert w.checks()["pipelines"][PIPE]["match"] == 2


def test_unknown_without_gate_and_bad_book(world):
    w = world
    w.send_book(w.book(active_state(), recorded_at=iso(w.t + 1)))
    w.append(pm.KIND_TARGET, PIPE, b'{"schema":"nope"}')
    w.filler()
    w.run()
    row = w.checks()["pipelines"][PIPE]
    assert row["unknown"] == 1 and row["mismatch"] == 1
    assert "格式不對" in w.checks()["mismatches"][0]["reason"]


def test_pending_expires_as_skipped(world, monkeypatch):
    w = world
    state = go_active(w)
    cfg8, snap8, as_of8 = run_to({U("10:03"): Open("long", stop=1.0950, target=1.1100)}, 8)
    w.send_book(w.book(state, snap=snap8, as_of=as_of8, recorded_at=iso(w.t + 1)))
    w.filler()
    w.run()
    monkeypatch.setattr(pm, "PENDING_MAX_S", -1)
    w.run()
    assert w.checks()["pipelines"][PIPE]["skipped"] == 1 and w.checks()["pending"] == []


def test_chain_break_stops_and_keeps_cursor(world, capsys):
    w = world
    go_active(w)
    w.run()
    cursor = json.loads((w.pdir / "cursor.json").read_text())
    seg = sorted((w.data / HOST / "outbox").glob("outbox-*.jsonl"))[-1]
    w.event("received", 2)
    lines = seg.read_bytes().splitlines(keepends=True)
    rec = json.loads(lines[-1])
    rec["prev"] = "f" * 64
    seg.write_bytes(b"".join(lines[:-1]) + json.dumps(rec).encode() + b"\n")
    w.mirror.run_once(ea.read_registry(w.root))
    assert HOST not in w.mirror.hosts
    assert json.loads((w.pdir / "cursor.json").read_text())["seq"] == cursor["seq"]
    assert "策略包匯總" in capsys.readouterr().err


# ── 接線 ─────────────────────────────────────────────────
def test_edge_applier_feeds_observer(tmp_path):
    seen = []
    app = ea.EdgeApplier(tmp_path / "shadow", tmp_path / "edge", observer=lambda c, s: seen.append((c["id"], s)))
    lane = ea.Lane(("h", "edge", "x"), tmp_path)
    lane.config = {"id": "p1"}
    app.record_targets(lane, {"as_of": "x"}, None)
    assert seen == [("p1", {"as_of": "x"})]
    app.observer = lambda c, s: 1 / 0                          # 匯總出錯不影響併帳
    app.record_targets(lane, {"as_of": "x"}, None)


def test_shadow_run_calls_package_mirror_each_round(tmp_path, monkeypatch):
    root = tmp_path / "shadow"
    root.mkdir()
    calls = []

    class Mirror:
        def run_once(self, registry):
            calls.append(registry)

    class Boom:
        def run_once(self, registry):
            raise RuntimeError("壞了")

    assert cli._run(root, object(), once=True, poll_seconds=1, closures={}, delay_s=0, package_mirror=Mirror()) == 0
    assert calls == [{}]
    assert cli._run(root, object(), once=True, poll_seconds=1, closures={}, delay_s=0, package_mirror=Boom()) == 0


class FakeForward:
    def __init__(self):
        self.calls = []

    def __call__(self, path, body, at):
        self.calls.append(path)
        return 200, b"{}"


def test_pull_only_counts_package_records(tmp_path):
    ob = Outbox(tmp_path / "ws" / "outbox", writer=True)
    recs = [ob.append(pm.KIND_EVENT, "1", b'{"event":"received"}', T0),
            ob.append(pm.KIND_TARGET, PIPE, b"{}", T0 + 1),
            ob.append("outbox_recovered", "", b"{}", T0 + 2)]
    ob.close()
    fwd = FakeForward()
    p = Puller(HOST, tmp_path / "mac", fwd)
    try:
        for rec in recs:
            assert p.handle(rec) is True
    finally:
        p.close()
    assert fwd.calls == [] and p.stats["packages"] == 2 and p.stats["events"] == 1
    events = (tmp_path / "mac" / HOST / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["kind"] for x in events] == ["outbox_recovered"]
    mirrored = b"".join(x.read_bytes() for x in sorted((tmp_path / "mac" / HOST / "outbox").glob("outbox-*")))
    assert mirrored.count(b"\n") == 3
