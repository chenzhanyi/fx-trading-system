"""寄件匣：雜湊鏈、殘行復原、鏈斷拒寫、ack 只增不減、保留規則、單寫者。"""
import json
import os

import pytest

from fx.edge.outbox import (BASE_FILE, EVENT_RECOVERED, GENESIS, ChainBroken, Outbox, OutboxError, decode_body,
                            record_hash, segment_name)

DAY = 86400
T0 = 1_765_000_000.0          # 2025-12-06 UTC


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def fill(ob, n, t=T0, step=60.0):
    out = []
    for i in range(n):
        out.append(ob.append("heartbeat", "/bridge/v1/heartbeat", json.dumps({"i": i}).encode(), t + i * step))
    return out


def seg_files(d):
    return sorted(p for p in d.iterdir() if p.name.startswith("outbox-"))


def test_append_read_verify_and_chain(tmp_path):
    ob = Outbox(tmp_path, writer=True)
    recs = fill(ob, 5)
    assert [r["seq"] for r in recs] == [1, 2, 3, 4, 5]
    assert recs[0]["prev"] == GENESIS
    for a, b in zip(recs, recs[1:]):
        assert b["prev"] == a["h"] and b["h"] == record_hash(a["h"], b)
    got = ob.read(2, 2)
    assert [r["seq"] for r in got] == [2, 3]
    assert decode_body(got[0]) == b'{"i": 1}'
    assert ob.verify()["ok"]
    ob.close()
    rd = Outbox(tmp_path)                 # 讀者另開：看到同一條鏈
    assert rd.last_seq == 5 and rd.last_h == recs[-1]["h"] and rd.broken is None
    assert [r["seq"] for r in rd.read(1, 100)] == [1, 2, 3, 4, 5]
    # 行格式：鍵排序、緊湊、ASCII、換行結尾
    line = seg_files(tmp_path)[0].read_bytes().splitlines(keepends=True)[0]
    assert line.endswith(b"\n") and line.startswith(b'{"at":')


def test_segments_by_utc_date_and_chain_across_segments(tmp_path):
    ob = Outbox(tmp_path, writer=True)
    fill(ob, 3, t=T0)
    fill(ob, 2, t=T0 + DAY)
    names = [p.name for p in seg_files(tmp_path)]
    assert names == [segment_name(T0), segment_name(T0 + DAY)]
    assert [r["seq"] for r in ob.read(3, 10)] == [3, 4, 5]
    ob.close()
    assert Outbox(tmp_path).verify()["ok"]


def test_partial_tail_is_truncated_and_recorded(tmp_path):
    ob = Outbox(tmp_path, writer=True, now=Clock(T0 + 600))
    fill(ob, 3)
    ob.close()
    seg = seg_files(tmp_path)[-1]
    good = seg.read_bytes()
    with open(seg, "ab") as f:
        f.write(b'{"at":"2025-12-06T00:00:00+00:00","body":"AAAA","h":"ab')      # 斷電留下的半行
    rd = Outbox(tmp_path)                 # 讀者容忍尾端半行（不計入）
    assert rd.broken is None and rd.last_seq == 3
    ob = Outbox(tmp_path, writer=True, now=Clock(T0 + 600))
    assert ob.broken is None
    assert seg.read_bytes().startswith(good)
    recs = ob.read(1, 10)
    assert [r["kind"] for r in recs] == ["heartbeat"] * 3 + [EVENT_RECOVERED]
    ev = json.loads(decode_body(recs[-1]))
    assert ev["dropped_bytes"] > 0 and ev["segment"] == seg.name
    assert recs[-1]["prev"] == recs[-2]["h"]
    r = ob.append("bars", "/bridge/v1/bars", b"{}", T0 + 700)
    assert r["seq"] == 5 and ob.verify()["ok"]


@pytest.mark.parametrize("damage", ["edit_body", "drop_line", "bad_json"])
def test_broken_chain_refuses_append(tmp_path, damage):
    ob = Outbox(tmp_path, writer=True)
    fill(ob, 4)
    ob.close()
    seg = seg_files(tmp_path)[0]
    lines = seg.read_bytes().splitlines(keepends=True)
    if damage == "edit_body":
        rec = json.loads(lines[1])
        rec["body"] = "e30="                               # 改了內容但沒重算 h
        lines[1] = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode()
    elif damage == "drop_line":
        del lines[1]                                       # seq 不連續
    else:
        lines[2] = b"not json\n"
    seg.write_bytes(b"".join(lines))
    ob = Outbox(tmp_path, writer=True)
    assert ob.broken
    with pytest.raises(ChainBroken):
        ob.append("heartbeat", "/bridge/v1/heartbeat", b"{}", T0 + 1000)
    assert not ob.verify()["ok"]
    assert seg.read_bytes() == b"".join(lines)             # 沒有被「修」也沒有被追加
    ob.close()


def test_ack_is_monotonic_and_bounded(tmp_path):
    ob = Outbox(tmp_path, writer=True)
    fill(ob, 5)
    assert ob.ack(3) == 3
    assert ob.ack(2) == 3                                  # 只增不減
    assert ob.acked()["last_contact"] is not None
    with pytest.raises(OutboxError):
        ob.ack(6)                                          # 超過最後一筆
    rd = Outbox(tmp_path)                                  # 另一個進程（follow）也能確認
    assert rd.ack(5) == 5
    assert ob.stats()["unacked"] == 0


def test_retention_deletes_only_old_and_acked(tmp_path):
    clock = Clock(T0)
    ob = Outbox(tmp_path, writer=True, retention_days=30, now=clock)
    fill(ob, 2, t=T0)                 # seq 1-2  第 0 天
    fill(ob, 2, t=T0 + DAY)           # seq 3-4  第 1 天
    fill(ob, 2, t=T0 + 40 * DAY)      # seq 5-6  第 40 天（目前段）
    clock.t = T0 + 40 * DAY
    res = ob.prune()
    assert res["deleted"] == [] and res["blocked_unacked"] == [segment_name(T0), segment_name(T0 + DAY)]
    assert ob.overdue_unacked() == [segment_name(T0), segment_name(T0 + DAY)]
    ob.ack(2)
    res = ob.prune()
    assert res["deleted"] == [segment_name(T0)]
    assert res["blocked_unacked"] == [segment_name(T0 + DAY)]
    base = json.loads((tmp_path / BASE_FILE).read_text())
    assert base["seq"] == 2
    ob.ack(6)
    res = ob.prune()
    assert res["deleted"] == [segment_name(T0 + DAY)]
    assert [p.name for p in seg_files(tmp_path)] == [segment_name(T0 + 40 * DAY)]   # 最新段永不刪
    ob.close()
    ob = Outbox(tmp_path, writer=True, now=clock)          # 從 base 接著驗
    assert ob.broken is None and ob.last_seq == 6
    assert ob.append("heartbeat", "/bridge/v1/heartbeat", b"{}", clock.t)["seq"] == 7
    assert [r["seq"] for r in ob.read(1, 10)] == [5, 6, 7]  # 早於最舊段 ⟹ 從最舊的一筆起


def test_single_writer(tmp_path):
    ob = Outbox(tmp_path, writer=True)
    with pytest.raises(OutboxError):
        Outbox(tmp_path, writer=True)
    ob.close()
    Outbox(tmp_path, writer=True).close()


def test_reader_sees_appends_and_ignores_half_written_line(tmp_path):
    ob = Outbox(tmp_path, writer=True)
    rd = Outbox(tmp_path)
    fill(ob, 2)
    assert [r["seq"] for r in rd.read(1, 10)] == [1, 2]
    seg = seg_files(tmp_path)[0]
    with open(seg, "ab") as f:
        f.write(b'{"at":')                                 # 寫者寫到一半
        f.flush()
        assert rd.read(3, 10) == []
        assert rd.tail_seq() == 2
    os.truncate(seg, seg.stat().st_size - 6)
    fill(ob, 1, t=T0 + 500)
    assert [r["seq"] for r in rd.read(3, 10)] == [3]


def test_oversized_record_refused_without_touching_file(tmp_path):
    ob = Outbox(tmp_path, writer=True)
    fill(ob, 1)
    before = seg_files(tmp_path)[0].read_bytes()
    with pytest.raises(OutboxError):
        ob.append("bars", "/bridge/v1/bars", b"x" * 1_000_000, T0 + 10)
    assert seg_files(tmp_path)[0].read_bytes() == before
    assert ob.append("bars", "/bridge/v1/bars", b"{}", T0 + 20)["seq"] == 2
