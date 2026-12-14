"""E2 發佈器：單片、分片、崩潰後重發同內容、狀態節流 30 秒、identity 不符拒發、缺 published 拒發、寄件匣壞了不死。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from fx.edge import shadow_protocol as sp
from fx.edge.outbox import Outbox, OutboxError, decode_body, iso
from fx.edge.publisher import INFLIGHT, PUBLISHED, Publisher, status_sha256
from fx.shadow.journal import Journal, encode

T0 = 1_765_274_400.0          # 2025-12-09 10:00 UTC
NS = 1_000_000_000


class Clock:
    def __init__(self, t=T0):
        self.t = float(t)

    def __call__(self):
        return self.t


class FakeOutbox:
    """記下 append；fail_at = 第幾次（從 1 起）呼叫拋錯。"""

    def __init__(self, fail_at=None):
        self.records, self.calls, self.fail_at = [], 0, fail_at

    def append(self, kind, path, body, at):
        self.calls += 1
        if self.fail_at is not None and self.calls == self.fail_at:
            raise OutboxError("寄件匣寫入失敗：模擬")
        self.records.append((kind, path, bytes(body)))
        return {"seq": len(self.records)}


def make_pipe(root: Path, name="pipe-a", *, ready=True, published=True, status=None):
    d = root / name
    j = Journal(d)
    j.create({"id": name, "symbol": "EURUSD"}, b"strategy-bytes")
    if status is not None:
        j.set_status(status)
    if published:
        with sp.connect_ro(j.path) as db:
            ident, counts, text = sp.identity(db), sp.counts(db), sp.status_text(db)
        (d / PUBLISHED).write_text(json.dumps({"v": 1, "base": counts, **ident,
                                               "status_sha256": status_sha256(text), "status_at": None}))
    if ready:
        (d / ".ready").write_text("")
    return j


def add_rows(j: Journal, *, bars=0, trades=0, status=None, start_min=0):
    with closing(sqlite3.connect(j.path)) as db, db:
        have = db.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
        for i in range(bars):
            t = (start_min + have + i) * 60 * NS
            db.execute("INSERT INTO bars VALUES (?, ?)", (t, encode({"time": t, "bid_close": 1.1 + i * 1e-5})))
        n = db.execute("SELECT COUNT(*) FROM ledger WHERE kind='trades'").fetchone()[0]
        for i in range(trades):
            db.execute("INSERT INTO ledger VALUES ('trades', ?, ?)", (n + i, encode({"n": n + i})))
        if status is not None:
            db.execute("UPDATE pipeline SET status = ? WHERE id = 1", (encode(status),))


def published(d: Path) -> dict:
    return json.loads((d / PUBLISHED).read_text())


def bodies(ob, kind=sp.KIND_COMMIT):
    return [sp.parse_body(k, b) for k, _, b in ob.records if k == kind]


def test_single_chunk_to_real_outbox_then_idle(tmp_path):
    root = tmp_path / "shadow"
    j = make_pipe(root)
    add_rows(j, bars=3, trades=1, status={"state": "current", "as_of": "x"})
    clock = Clock()
    ob = Outbox(tmp_path / "outbox", writer=True, now=clock)
    try:
        pub = Publisher(root, ob, now=clock)
        s = pub.run_once()
        assert s["pipelines"]["pipe-a"]["error"] is None and s["pipelines"]["pipe-a"]["commits"] == 1
        recs = ob.read(1, 10)
        assert [(r["kind"], r["path"]) for r in recs] == [(sp.KIND_COMMIT, "pipe-a")]
        body = sp.parse_body(sp.KIND_COMMIT, decode_body(recs[0]))
        assert body["final"] is True and body["part"] == 0 and len(body["bars"]) == 3
        assert body["base"] == {k: 0 for k in sp.COUNT_KEYS}
        assert [r[0] for r in body["ledger"]] == ["trades"] and json.loads(body["status"])["state"] == "current"
        p = published(root / "pipe-a")
        assert p["base"] == {"bars": 3, "trades": 1, "orders": 0, "rejects": 0, "skips": 0}
        assert p["status_sha256"] == status_sha256(body["status"]) and p["status_at"] == iso(T0)
        assert not (root / "pipe-a" / INFLIGHT).exists()
        clock.t += 100
        pub.run_once()                                   # 沒新行、狀態沒變 ⟹ 不發
        assert ob.last_seq == 1
        add_rows(j, bars=1)
        pub.run_once()
        b2 = sp.parse_body(sp.KIND_COMMIT, decode_body(ob.read(2, 1)[0]))
        assert b2["base"]["bars"] == 3 and len(b2["bars"]) == 1
    finally:
        ob.close()


def test_chunked_parts_and_final_carries_ledger(tmp_path):
    root = tmp_path / "shadow"
    j = make_pipe(root)
    add_rows(j, bars=5, trades=2, status={"state": "current"})
    ob = FakeOutbox()
    Publisher(root, ob, now=Clock(), max_bars=2).run_once()
    got = bodies(ob)
    assert [(b["part"], b["final"], len(b["bars"])) for b in got] == [(0, False, 2), (1, False, 2), (2, True, 1)]
    assert all(b["ledger"] == [] and b["status"] is None for b in got[:-1])
    assert len(got[-1]["ledger"]) == 2 and isinstance(got[-1]["status"], str)
    assert all(b["base"] == {k: 0 for k in sp.COUNT_KEYS} for b in got)   # 一組共用同一個 base
    assert published(root / "pipe-a")["base"]["bars"] == 5


def test_crash_mid_group_resends_identical_group_then_rest(tmp_path):
    root = tmp_path / "shadow"
    j = make_pipe(root)
    add_rows(j, bars=5, trades=1, status={"state": "current", "n": 1})
    before = published(root / "pipe-a")
    reference = FakeOutbox()                       # 不崩潰時這組會發什麼（另一份目錄的同內容）
    ref_root = tmp_path / "ref"
    jr = make_pipe(ref_root)
    add_rows(jr, bars=5, trades=1, status={"state": "current", "n": 1})
    Publisher(ref_root, reference, now=Clock(), max_bars=2).run_once()

    crashing = FakeOutbox(fail_at=2)               # 第 1 片寫進去了、第 2 片失敗
    pub = Publisher(root, crashing, now=Clock(), max_bars=2)
    s = pub.run_once()
    assert "模擬" in s["pipelines"]["pipe-a"]["error"]
    assert published(root / "pipe-a") == before    # 沒全部寫完 ⟹ published 不動
    assert (root / "pipe-a" / INFLIGHT).exists()
    assert pub.warnings() and "pipe-a" in pub.warnings()[0]

    add_rows(j, bars=3, trades=1)                  # 影子進程在這之間又推進了
    retry = FakeOutbox()
    s = Publisher(root, retry, now=Clock(), max_bars=2).run_once()
    assert s["pipelines"]["pipe-a"]["error"] is None
    assert [b for _, _, b in retry.records] == [b for _, _, b in reference.records]   # 逐位元組相同
    assert published(root / "pipe-a")["base"] == {"bars": 5, "trades": 1, "orders": 0, "rejects": 0, "skips": 0}
    assert not (root / "pipe-a" / INFLIGHT).exists()
    rest = FakeOutbox()
    Publisher(root, rest, now=Clock(), max_bars=2).run_once()
    got = bodies(rest)
    assert got[0]["base"]["bars"] == 5 and sum(len(b["bars"]) for b in got) == 3
    assert [r[1] for r in got[-1]["ledger"]] == [1]
    assert published(root / "pipe-a")["base"]["bars"] == 8


def test_status_only_change_is_throttled_30s(tmp_path):
    root = tmp_path / "shadow"
    j = make_pipe(root)
    clock = Clock()
    ob = FakeOutbox()
    pub = Publisher(root, ob, now=clock)
    pub.run_once()
    assert ob.records == []                          # seed 時的狀態已發佈過
    add_rows(j, status={"state": "closed"})
    pub.run_once()                                   # status_at 為 null ⟹ 立刻發
    assert len(bodies(ob, sp.KIND_STATUS)) == 1
    assert json.loads(bodies(ob, sp.KIND_STATUS)[0]["status"])["state"] == "closed"
    assert published(root / "pipe-a")["status_at"] == iso(T0)
    add_rows(j, status={"state": "current"})
    clock.t += 10
    s = pub.run_once()
    assert len(ob.records) == 1 and s["pipelines"]["pipe-a"]["status_pending"] is True
    clock.t += 20                                    # 距上次 30 秒
    pub.run_once()
    st = bodies(ob, sp.KIND_STATUS)
    assert len(st) == 2 and json.loads(st[1]["status"])["state"] == "current"
    assert st[1]["base"] == {k: 0 for k in sp.COUNT_KEYS}
    clock.t += 100
    pub.run_once()                                   # 同一狀態不重發
    assert len(ob.records) == 2


def test_identity_mismatch_and_missing_published_refuse(tmp_path):
    root = tmp_path / "shadow"
    j = make_pipe(root, "wrong-id")
    add_rows(j, bars=2)
    p = published(root / "wrong-id")
    (root / "wrong-id" / PUBLISHED).write_text(json.dumps({**p, "config_sha256": "0" * 64}))
    j2 = make_pipe(root, "no-pub", published=False)
    add_rows(j2, bars=2)
    ok = make_pipe(root, "fine")
    add_rows(ok, bars=1)
    ob = FakeOutbox()
    s = Publisher(root, ob, now=Clock()).run_once()
    assert "雜湊" in s["pipelines"]["wrong-id"]["error"]
    assert "published.json" in s["pipelines"]["no-pub"]["error"]
    assert {path for _, path, _ in ob.records} == {"fine"}       # 其他管道照發
    assert published(root / "wrong-id")["base"]["bars"] == 0
    assert not (root / "no-pub" / PUBLISHED).exists()


def test_not_ready_ignored_disabled_still_publishes(tmp_path):
    root = tmp_path / "shadow"
    add_rows(make_pipe(root, "seeding", ready=False), bars=2)
    d = make_pipe(root, "retiring")
    add_rows(d, bars=2)
    (root / "retiring" / "disabled").write_text("")
    ob = FakeOutbox()
    s = Publisher(root, ob, now=Clock()).run_once()
    assert set(s["pipelines"]) == {"retiring"} and s["pipelines"]["retiring"]["disabled"] is True
    assert {path for _, path, _ in ob.records} == {"retiring"}


def test_broken_outbox_is_caught_not_raised(tmp_path):
    root = tmp_path / "shadow"
    add_rows(make_pipe(root), bars=2)
    ob = Outbox(tmp_path / "outbox", writer=True, now=Clock())
    try:
        ob.broken = "模擬鏈斷"
        s = Publisher(root, ob, now=Clock()).run_once()
        assert "模擬鏈斷" in s["pipelines"]["pipe-a"]["error"]
        assert published(root / "pipe-a")["base"]["bars"] == 0
    finally:
        ob.close()


def test_ledger_shrunk_below_published_refuses(tmp_path):
    root = tmp_path / "shadow"
    make_pipe(root)
    p = published(root / "pipe-a")
    (root / "pipe-a" / PUBLISHED).write_text(json.dumps({**p, "base": {**p["base"], "bars": 7}}))
    ob = FakeOutbox()
    s = Publisher(root, ob, now=Clock()).run_once()
    assert "少於已發佈" in s["pipelines"]["pipe-a"]["error"] and ob.records == []


@pytest.mark.parametrize("bad", [{"v": 2}, {"base": {"bars": 1}}, {"status_at": "not-a-time"}])
def test_malformed_published_refuses(tmp_path, bad):
    root = tmp_path / "shadow"
    add_rows(make_pipe(root), bars=1)
    p = published(root / "pipe-a")
    (root / "pipe-a" / PUBLISHED).write_text(json.dumps({**p, **bad}))
    ob = FakeOutbox()
    s = Publisher(root, ob, now=Clock()).run_once()
    assert s["pipelines"]["pipe-a"]["error"] and ob.records == []
