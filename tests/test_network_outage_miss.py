"""斷網錯過（主K線設計 §13、§15）：判據、擋什麼、旗標入帳本、E2／E3 重放一致、協定相容、fx-next 同規則、控制台注意。

判據：決策 K 線最後一分鐘（T − 1 分）帶 network_outage ⟹ 不新開倉、不新掛單，記一筆斷網錯過（拒單帳本）。
全部在臨時目錄；不碰 data/、.edge/ 真目錄，不連工作站。
"""
import json

import numpy as np
import pandas as pd
import pytest

from fx.backtest import CancelOrder, Close, CostModel, Modify, Open, PlaceOrder, Sizing
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.edge import shadow_protocol as sp
from fx.shadow import edge_apply as ea
from fx.shadow import edge_cmd
from fx.shadow.execution import (OUTAGE, ForwardExecution, bar_row, is_outage_miss, make_execution,
                                 outage_from_flags)
from fx.shadow.journal import encode
from fx.shadow.remote import RemoteError, RemoteWorker
from fx.shadow.runner import Pipeline, reconcile, register

from conftest import SPEC
from shadow_edge_fixtures import World, dump
from test_bt_fills import Script, m1
from test_master_bars import policy  # noqa: F401 — 主 K 線設定夾具

U = lambda s: pd.Timestamp(f"2024-07-10 {s}", tz="UTC")  # noqa: E731
START = U("10:00")


def cfg(timeframe="M1"):
    return {"id": "unit-pipe", "strategy": "unit_strategy", "version": 1, "symbol": "EURUSD",
            "timeframe": timeframe, "start": START, "spec": dict(SPEC), "cost": {}, "initial_balance": 10000.0,
            "sizing": {"mode": "fixed", "lots": 0.1, "risk_pct": 1.0}, "deps_sha256": "a" * 64,
            "code_sha256": "b" * 64, "sheet_sha256": "c" * 64}


def market(n, flagged=(), over=None):
    d = m1(n=n, over=over).copy()
    d["time"] = pd.to_datetime(d["time"], utc=True).dt.as_unit("ns")
    d[OUTAGE] = [True if t in {U(x) for x in flagged} else None for t in d["time"]]
    return d


def run(plan, n, flagged=(), *, timeframe="M1", incremental=False, chunks=1, over=None):
    c = cfg(timeframe)
    ex = (make_execution({**c, "incremental_bars": True}, Script(plan)) if incremental
          else ForwardExecution(c, Script(plan)))
    d = market(n, flagged, over)
    cuts = np.linspace(0, n, chunks + 1).astype(int)[1:]
    for k in cuts:
        ex.advance(d.iloc[:k].reset_index(drop=True))
    return ex


def misses(ex):
    return [r for r in ex.ledgers()["rejects"] if is_outage_miss(r)]


# ── 判據邊界：M1、M15、H1 各一；中段斷網照開、最後一分鐘斷網擋 ───────────────
@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("tf, decision, mid, last, n", [
    ("M1", "10:05", None, "10:04", 12),
    ("M15", "10:15", "10:07", "10:14", 20),
    ("H1", "11:00", "10:30", "10:59", 70),
])
def test_only_the_last_minute_of_the_decision_bar_blocks(tf, decision, mid, last, n, incremental):
    plan = {U(decision): Open("long", stop=1.09)}
    base = run(plan, n, timeframe=tf, incremental=incremental, chunks=3)
    assert base.pos is not None and not misses(base)
    if mid is not None:                                  # 斷網在 K 線中段、收盤前已恢復 ⟹ 照開
        ex = run(plan, n, (mid,), timeframe=tf, incremental=incremental, chunks=3)
        assert ex.pos is not None and not misses(ex)
        assert encode(ex.ledgers()) == encode(base.ledgers()) and encode(ex.snapshot()) == encode(base.snapshot())
    ex = run(plan, n, (last,), timeframe=tf, incremental=incremental, chunks=3)
    assert ex.pos is None and ex.pending is None and ex.ledgers()["trades"] == []
    (row,) = misses(ex)
    assert row["signal_time"] == U(decision) and row["direction"] == "long" and row["kind"] == "open"
    assert row["reason"] == "斷網錯過" and row["bar_time"] is None
    assert row["price"] == pytest.approx(1.1002)         # 原進場價＝決策根收盤的賣價


def test_flag_one_minute_after_the_close_does_not_block():
    """T 分鐘（下一根的第一分鐘）有旗標不算：判據只看 T − 1。"""
    ex = run({U("10:05"): Open("long", stop=1.09)}, 12, ("10:05",))
    assert ex.pos is not None and not misses(ex)


def test_new_order_is_blocked_with_its_price():
    ex = run({U("10:05"): PlaceOrder("limit", "short", price=1.12, stop=1.13)}, 12, ("10:04",))
    assert ex.order is None and ex.ledgers()["orders"] == []
    (row,) = misses(ex)
    assert (row["kind"], row["order_kind"], row["direction"], row["price"]) == ("order", "limit", "short", 1.12)


# ── 既有持倉與掛單照常管理 ───────────────────────────────
def test_existing_position_stops_and_exits_on_outage_bars():
    # 10:03 開多；10:06–10:09 全是斷網補回的根；10:07 打到止損 ⟹ 照常止損
    plan = {U("10:03"): Open("long", stop=1.095)}
    flagged = [f"10:0{k}" for k in range(4, 10)]
    ex = run(plan, 12, flagged, over={7: (1.1, 1.1, 1.09, 1.1)})
    (t,) = ex.ledgers()["trades"]
    assert t["exit_reason"] == "stop" and t["exit_time"] == U("10:07") and not misses(ex)
    # 斷網根上的平倉、改單、撤單信號照常執行
    plan = {U("10:03"): Open("long", stop=1.09), U("10:05"): Modify(stop=1.095), U("10:07"): Close("flat")}
    ex = run(plan, 12, flagged)
    (t,) = ex.ledgers()["trades"]
    assert t["exit_reason"] == "signal_close" and t["exit_time"] == U("10:07") and not misses(ex)
    assert t["modifications"][0]["new"] == 1.095


def test_order_placed_before_outage_fills_on_outage_bar_and_cancel_still_works():
    plan = {U("10:03"): PlaceOrder("limit", "long", price=1.0990, stop=1.09)}
    flagged = [f"10:0{k}" for k in range(4, 10)]
    ex = run(plan, 12, flagged, over={6: (1.1, 1.1, 1.0985, 1.1)})
    (o,) = ex.ledgers()["orders"]
    assert o["status"] == "filled" and ex.pos is not None and not misses(ex)
    ex = run({**plan, U("10:05"): CancelOrder("不要了")}, 12, flagged)
    assert ex.ledgers()["orders"][0]["status"] == "cancelled" and not misses(ex)


def test_blocked_open_keeps_the_existing_order_instead_of_replacing_it():
    plan = {U("10:03"): PlaceOrder("limit", "long", price=1.05, stop=1.04),
            U("10:06"): Open("short", stop=1.11)}
    ex = run(plan, 12, ("10:05",))
    assert ex.order is not None and ex.order.ins.price == 1.05 and ex.pos is None
    assert ex.ledgers()["orders"] == [] and len(misses(ex)) == 1


def test_signal_rejected_anyway_is_not_a_miss():
    """已有持倉時的開倉本來就拒（已有持倉），不算斷網錯過。"""
    plan = {U("10:03"): Open("long", stop=1.09), U("10:06"): Open("short", stop=1.11)}
    ex = run(plan, 12, ("10:05",))
    assert not misses(ex) and ex.ledgers()["rejects"][0]["reason"] == "已有持倉"


# ── 旗標入帳本、重放一致、舊帳本不變 ───────────────────────
class FlagLive:
    """模擬主 K 線包裝的讀者：回傳的行情帶 master_flags（逗號分隔）。"""

    def __init__(self, inner, minutes, extra="sources_disagree"):
        self.inner, self.minutes, self.extra = inner, {pd.Timestamp(m) for m in minutes}, extra

    def read(self, *args, **kwargs):
        df = self.inner.read(*args, **kwargs).copy()
        df["master_flags"] = [(self.extra + ",network_outage") if t in self.minutes else self.extra
                              for t in df["time"]]
        return df

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _journal(tmp_path, name="p1", strategy=None):
    from test_shadow import frozen_strategy
    strategy = strategy or frozen_strategy(tmp_path)
    return register(tmp_path / "shadow", name, strategy, "sim", symbols={"EURUSD": config.symbol("EURUSD")},
                    cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000, warmup_days=1,
                    now="2024-07-10T10:02:00Z", simulated=True), strategy


def _stream(n=16):
    data = m1(n=n, start="2024-07-10T10:00:00")
    return data.rename(columns={"volume": "ticks"}).assign(backfill=False,
                                                           recv_time=data["time"] + pd.Timedelta(minutes=1))


def test_flags_are_persisted_with_the_bars_and_replay_identically(tmp_path):
    journal, _ = _journal(tmp_path)
    live = LiveStore(tmp_path / "live")
    live.write("sim", "EURUSD", _stream())
    # frozen_strategy：第 1 次判定（10:03）開多 → 10:04 平一半 → 10:05 全平 → 10:06 開空（擋：10:05 斷網）
    p = Pipeline(journal, FlagLive(live, [U("10:05")]))
    p.tick(now="2024-07-10T10:12:00Z")
    rows = dump(journal.path)["bars"]
    flagged = [t for t, row in rows if '"network_outage": true' in row]
    assert flagged == [U("10:05").value]
    assert all("network_outage" not in row for t, row in rows if t != U("10:05").value)
    assert all("master_flags" not in row for _, row in rows)          # 其他主 K 線標記不入帳本
    saved = journal.read_snapshot(limit=-1)
    (miss,) = [r for r in saved["rejects"] if is_outage_miss(r)]
    assert pd.Timestamp(miss["signal_time"]) == U("10:06") and miss["direction"] == "short"
    assert saved["status"]["network_outage_misses"]["count"] == 1
    assert saved["status"]["network_outage_misses"]["last"]["direction"] == "short"
    assert saved["status"]["execution"]["position"] is None
    # Mac 重放與 shadow compare：只讀帳本 ⟹ 一致
    assert reconcile(journal)["passed"] is True
    Pipeline(journal, live).close()                                    # 整段重放核對通過
    p.tick(now="2024-07-10T10:14:00Z")                                 # 接著跑，計數累計不重算
    assert journal.read_snapshot(limit=-1)["status"]["network_outage_misses"]["count"] == 1


def test_old_ledger_without_flags_replays_byte_identically(tmp_path):
    """無旗標的帳本：K 線列與加欄之前逐位元組相同（沒有 network_outage 鍵），重放逐筆不變。"""
    journal, _ = _journal(tmp_path)
    live = LiveStore(tmp_path / "live")
    live.write("sim", "EURUSD", _stream())
    Pipeline(journal, live).tick(now="2024-07-10T10:12:00Z")
    old_columns = [c for c in __import__("fx.shadow.execution", fromlist=["BAR_COLUMNS"]).BAR_COLUMNS if c != OUTAGE]
    market = journal.read_snapshot(limit=-1, replay=True)["market"]
    for (_, row), rec in zip(dump(journal.path)["bars"], market[old_columns].to_dict("records")):
        assert row == encode(rec)                                       # 舊程式寫出的同一行
    saved = journal.read_snapshot(limit=-1)
    assert reconcile(journal)["passed"] is True and not any(is_outage_miss(r) for r in saved["rejects"])
    # 同一份行情、同一份策略：舊路徑（沒有旗標欄）跑出的帳務與現在逐筆相同
    trades = [t for t in saved["trades"]]
    assert trades and saved["status"]["execution"]["position"]["direction"] == "short"
    assert "network_outage_misses" not in saved["status"]


def test_bar_row_and_flag_parsing():
    assert outage_from_flags(["", "network_outage", "a,network_outage,b", None, float("nan"), "network_outages"]) \
        == [None, True, True, None, None, None]
    assert bar_row({"x": 1, OUTAGE: None}) == {"x": 1}
    assert bar_row({"x": 1, OUTAGE: float("nan")}) == {"x": 1}
    assert bar_row({"x": 1, OUTAGE: np.bool_(True)}) == {"x": 1, OUTAGE: True}


def test_real_master_wrap_flag_reaches_the_ledger(tmp_path, policy):  # noqa: F811
    """真主 K 線：所有來源同時沉默 ⟹ 回補根標 network_outage；影子經 MasterLiveStore 讀到並寫進帳本、擋開倉。"""
    from test_master_bars import DEMO, REAL, SYM, Env, minute, rows
    from test_shadow import frozen_strategy
    pol = policy
    env = Env(tmp_path, pol)
    env.write(REAL, rows(range(-10, 0), recv=2))
    env.write(DEMO, rows(range(-10, 0), recv=1))
    env.advance(minute(8))
    back = minute(20) + pd.Timedelta(seconds=5)
    env.write(REAL, rows(range(0, 20), recv_at=back, backfill=True))
    env.write(DEMO, rows(range(0, 20), recv_at=back, backfill=True))
    env.advance(minute(21))
    from fx.master.adapters import MasterLiveStore
    live = MasterLiveStore(env.live, env.store, {**pol, "serve": {SYM: True}, "build_in_readers": False})
    strategy = frozen_strategy(tmp_path)
    journal = register(tmp_path / "shadow", "m1", strategy, REAL, symbols={SYM: config.symbol(SYM)},
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000, warmup_days=0,
                       now=minute(1), simulated=True)
    Pipeline(journal, live).tick(now=minute(21))
    rows_ = dump(journal.path)["bars"]
    m = env.master(kinds=("bar",))
    expected = {t.value for t, f in m["master_flags"].items() if "network_outage" in str(f).split(",")}
    got = {t for t, row in rows_ if '"network_outage": true' in row}
    assert got and got == expected & {t for t, _ in rows_}               # 帳本旗標＝主 K 線旗標，逐分鐘
    assert all("network_outage" not in row for t, row in rows_ if t not in got)
    saved = journal.read_snapshot(limit=-1)
    assert saved["trades"] == [] and saved["status"]["execution"]["position"] is None
    assert is_outage_miss(saved["rejects"][0]) and saved["rejects"][0]["direction"] == "long"
    assert reconcile(journal)["passed"] is True


# ── 協定 v1／v2 相容 ─────────────────────────────────────
def _delta(rows):
    return {"bars": rows, "ledger": [], "skips": [], "status": "{}", "config_sha256": "c", "strategy_sha256": "s",
            "counts": {}}


BASE = {k: 0 for k in sp.COUNT_KEYS}


def test_protocol_version_only_bumps_when_a_bar_carries_the_flag():
    plain = [[1, encode({"time": "t", "bid_open": 1.0})]]
    flagged = plain + [[2, encode({"time": "u", OUTAGE: True})]]
    (body,) = sp.commit_bodies("p1", BASE, _delta(plain))
    assert json.loads(body)["v"] == 1                                      # 沒有旗標 ⟹ 與舊版逐位元組相同
    bodies = sp.commit_bodies("p1", BASE, _delta(flagged), max_bars=1)
    assert [json.loads(b)["v"] for b in bodies] == [2, 2]                  # 同一組各片同一版
    for b in bodies:
        assert sp.parse_body(sp.KIND_COMMIT, b)["v"] == 2                  # 新讀者收 v2
    assert sp.parse_body(sp.KIND_COMMIT, body)["v"] == 1                   # 新讀者照收舊 v1


def test_old_reader_refuses_v2_and_v1_with_flags_is_refused(monkeypatch):
    flagged = [[2, encode({"time": "u", OUTAGE: True})]]
    (v2,) = sp.commit_bodies("p1", BASE, _delta(flagged))
    monkeypatch.setattr(sp, "ACCEPTED_VERSIONS", (1,))                     # 舊 Mac：只認 v1
    with pytest.raises(sp.ProtocolError, match="協定版本不對"):
        sp.parse_body(sp.KIND_COMMIT, v2)
    monkeypatch.undo()
    forged = json.loads(v2)
    forged["v"] = 1
    with pytest.raises(sp.ProtocolError, match="v1 記錄裡的 K 線帶斷網旗標"):
        sp.parse_body(sp.KIND_COMMIT, json.dumps(forged).encode())
    assert sp.bar_has_outage(encode({OUTAGE: True})) and not sp.bar_has_outage(encode({OUTAGE: None}))
    assert not sp.bar_has_outage('{"note": "network_outage"}')


def test_remote_worker_without_the_feature_is_not_given_outage_bars():
    worker = RemoteWorker(host=None)
    worker.ready = True
    worker._require_outage([{"time": 1}])                                   # 沒旗標：舊工作端照用
    with pytest.raises(RemoteError, match="worker_outdated"):
        worker._require_outage([{"time": 1, OUTAGE: True}])
    worker.features = ("network_outage",)
    worker._require_outage([{"time": 1, OUTAGE: True}])
    from fx.shadow.worker import dispatch
    assert "network_outage" in dispatch({"op": "ping"})["features"]


# ── E2 串接：工作站斷網 ⟹ v2 回傳、Mac 重放一致；Mac 斷網不影響 edge 管道 ──────
def _e2(tmp_path, ws_flags=(), mac_flags=()):
    from test_e2_end_to_end import Station, _world, pull
    from fx.edge.pull import Mirror
    w = _world(tmp_path)
    st = Station(tmp_path, w)
    edge_cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", st.remote, out=lambda *_: None)
    st.start()
    st.lane.feed.live = FlagLive(st.lane.feed.live, ws_flags)
    mirror = Mirror(w.data_dir / w.host / "outbox")
    applier = w.applier()
    seq, versions = 0, []
    for now in ("2024-07-10T10:08:00Z", "2024-07-10T10:12:00Z"):
        st.step(now)
        seq = pull(st, w, mirror, seq)
        applier.run_once(ea.read_registry(w.root))
    from fx.edge.outbox import Outbox, decode_body
    for rec in Outbox(st.edge / "outbox").read(1, 1000):
        if rec["kind"] == sp.KIND_COMMIT:
            versions.append(json.loads(decode_body(rec))["v"])
    assert not w.alarms()
    a, b = dump(st.edge / "shadow" / w.name / "ledger.sqlite3"), dump(w.journal.path)
    assert a["bars"] == b["bars"] and a["ledger"] == b["ledger"] and a["status"] == b["status"]
    # Mac 自己的行情（Mac 的主 K 線）在 edge 階段不參與：拿它建 Pipeline 也只在帳本上重放
    Pipeline(w.journal, FlagLive(LiveStore(tmp_path / "live"), mac_flags)).close()
    assert reconcile(w.journal)["passed"] is True                        # shadow compare
    st.close()
    return w, versions


def test_e2_workstation_outage_round_trip(tmp_path):
    w, versions = _e2(tmp_path, ws_flags=[U("10:05")])
    assert 2 in versions                                                  # 帶旗標的那組是 v2
    saved = w.journal.read_snapshot(limit=-1)
    (miss,) = [r for r in saved["rejects"] if is_outage_miss(r)]
    assert pd.Timestamp(miss["signal_time"]) == U("10:06")
    assert saved["status"]["execution"]["position"] is None
    assert saved["status"]["network_outage_misses"]["count"] == 1
    assert saved["status"]["executor"] == "edge"


def test_e2_mac_outage_does_not_touch_edge_pipeline_but_blocks_mac_local_one(tmp_path):
    w, versions = _e2(tmp_path, mac_flags=[U("10:05")])
    assert set(versions) == {1}                                            # 工作站沒斷網 ⟹ 全是 v1
    saved = w.journal.read_snapshot(limit=-1)
    assert not any(is_outage_miss(r) for r in saved["rejects"])
    assert saved["status"]["execution"]["position"]["direction"] == "short"   # 照開
    # 對照：Mac 本機 tick 的管道才用 Mac 本機主 K 線 ⟹ 它擋
    local = register(w.root, "p-local", tmp_path / "shadow_fixture", "sim",
                     symbols={"EURUSD": config.symbol("EURUSD")}, cost=CostModel(),
                     sizing=Sizing("fixed", lots=0.1), initial_balance=10000, warmup_days=1,
                     now="2024-07-10T10:02:00Z", simulated=True)
    p = Pipeline(local, FlagLive(w.live, [U("10:05")]))
    p.tick(now="2024-07-10T10:12:00Z")
    p.close()
    assert local.read_snapshot(limit=-1)["status"]["execution"]["position"] is None
    assert any(is_outage_miss(r) for r in local.read_snapshot(limit=-1)["rejects"])


def test_e2_old_mac_halts_on_v2_instead_of_replaying_without_the_flag(tmp_path, monkeypatch):
    from test_e2_end_to_end import Station, _world, pull
    from fx.edge.pull import Mirror
    w = _world(tmp_path)
    st = Station(tmp_path, w)
    edge_cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", st.remote, out=lambda *_: None)
    st.start()
    st.lane.feed.live = FlagLive(st.lane.feed.live, [U("10:05")])
    before = dump(w.journal.path)
    st.step("2024-07-10T10:08:00Z")
    pull(st, w, Mirror(w.data_dir / w.host / "outbox"), 0)
    monkeypatch.setattr(sp, "ACCEPTED_VERSIONS", (1,))                    # 舊 Mac
    w.applier().run_once(ea.read_registry(w.root))
    alarm = w.alarms()[w.name]
    assert "協定版本不對" in alarm["reason"] and "請先更新" in alarm["reason"]
    assert dump(w.journal.path)["ledger"] == before["ledger"]              # 沒有併進不完整的帳
    st.close()


# ── E3：目標單由帶旗標的快照推導，Mac 重算 intent 一致 ─────────────────
def test_e3_targets_recomputed_identically_with_outage(tmp_path):
    from test_e3_end_to_end import World as E3World
    from fx.live.target_book import decode_book
    w = E3World(tmp_path)
    try:
        w.lane.feed.live = FlagLive(w.lane.feed.live, [U("10:15")])     # pc 10:16 開空 ⟹ 擋
        w.release(["pa", "pc"])
        for hms in ("10:05:30", "10:07:00", "10:09:00", "10:11:00", "10:13:00", "10:17:00", "10:19:00"):
            w.both(hms)
        w.assert_synced(["pa", "pc"])
        books = [decode_book(x) for x in w.ws_targets("pc").splitlines()]
        assert books and all(b["positions"] == [] for b in books)
        saved = __import__("fx.shadow.journal", fromlist=["Journal"]).Journal(w.root / "pc").read_snapshot(limit=-1)
        assert [r["direction"] for r in saved["rejects"] if is_outage_miss(r)] == ["short"]
    finally:
        w.close()


# ── fx-next lane：同一判據 ─────────────────────────────────
def _fxnext_feed(flag_minutes):
    from test_fx_next_lane import FakeFeed, _bars
    hist = _bars("2025-12-01", "2025-12-06")
    live = _bars("2025-12-07T22:00Z", "2025-12-10")
    live[OUTAGE] = live["time"].isin(pd.DatetimeIndex([pd.Timestamp(m) for m in flag_minutes]))
    return FakeFeed(hist, live)


def _fxnext_books(tmp_path, flags):
    from test_fx_next_lane import _books, _run_lane
    lane = _run_lane(tmp_path, _fxnext_feed(flags), "2025-12-10T00:00Z")
    return lane, _books(tmp_path)


def _legs(book):
    return [leg["leg_id"] for leg in book["positions"] + book["pending"]]


def test_fxnext_last_minute_outage_blocks_new_position_and_never_chases(tmp_path):
    # 假引擎每逢 5 的倍數小時（紀元小時）開一筆多單、持 3 小時。2025-12-08T10:00Z 的紀元小時 = 491,050 ⟹ 開倉。
    entry = pd.Timestamp("2025-12-08T10:00Z")
    assert int(entry.timestamp() // 3600) % 5 == 0
    _, base = _fxnext_books(tmp_path / "base", [])
    lane, books = _fxnext_books(tmp_path / "cut", [entry - pd.Timedelta(minutes=1)])
    lid = "20251208T1000Z-L-1"
    assert any(lid in _legs(b) for b in base)
    assert not any(lid in _legs(b) for b in books)                        # 斷網那根不新增，之後也不補
    assert len(books) == len(base)
    for a, b in zip(base, books):                                           # 其他部位一字不差
        assert [x for x in _legs(a) if x != lid] == _legs(b)
        if lid not in _legs(a):
            assert a["intent_sha256"] == b["intent_sha256"]
    rows = [json.loads(x) for x in (tmp_path / "cut" / "lane" / "test-unit" / "outage_misses.jsonl")
            .read_text().splitlines()]
    assert [(r["leg_id"], r["as_of_bar"], r["side"]) for r in rows] == [(lid, entry.isoformat(), "long")]
    assert lane.status["network_outage_misses"]["count"] == 1
    # 重跑（崩潰後續跑同口徑）：不重記、目標不變
    from test_fx_next_lane import _books, _run_lane
    _run_lane(tmp_path / "cut", _fxnext_feed([entry - pd.Timedelta(minutes=1)]), "2025-12-10T00:00Z")
    assert _books(tmp_path / "cut") == books
    assert len((tmp_path / "cut" / "lane" / "test-unit" / "outage_misses.jsonl").read_text().splitlines()) == 1


def test_fxnext_mid_bar_outage_and_existing_position_are_untouched(tmp_path):
    entry = pd.Timestamp("2025-12-08T10:00Z")
    _, base = _fxnext_books(tmp_path / "base", [])
    # 中段斷網 ⟹ 照開；已持倉期間（10:00–13:00）的判定根最後一分鐘斷網 ⟹ 既有持倉照列
    _, books = _fxnext_books(tmp_path / "mid", [entry - pd.Timedelta(minutes=30), pd.Timestamp("2025-12-08T11:59Z")])
    assert books == base


def test_fxnext_market_feed_reads_master_flags(tmp_path):
    from fx.live.fx_next_lane import QUOTE_COLS, MarketFeed

    class Live:
        def read(self, source, symbol, start=None, end=None, **kw):
            t = pd.date_range("2025-12-08T10:00Z", periods=5, freq="min")
            df = pd.DataFrame({"time": t, "ticks": 3, "backfill": False,
                               "master_flags": ["", "network_outage", "", "a,network_outage", ""]})
            for c in QUOTE_COLS:
                df[c] = 1.1
            return df

    feed = MarketFeed(Live(), symbols=config.symbols(), history_dir=tmp_path)
    got, gap, _ = feed.admit("s", "EURUSD", pd.Timestamp("2025-12-08T10:00Z"), pd.Timestamp("2025-12-08T10:05Z"))
    assert gap is None and got[OUTAGE].tolist() == [False, True, False, True, False]


# ── 控制台注意 ─────────────────────────────────────────
def test_manager_snapshot_notes_recent_outage_misses(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot as ms
    from fx.shadow.journal import Journal
    root = tmp_path / "proj"
    j = Journal(root / "data" / "shadow" / "p1")
    j.create({"id": "p1"}, b"")
    recent = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)).isoformat()
    j.set_status({"state": "current", "network_outage_misses": {
        "count": 3, "last": {"signal_time": recent, "direction": "short", "kind": "open", "price": 1.1}}})
    old = Journal(root / "data" / "shadow" / "p2")
    old.create({"id": "p2"}, b"")
    old.set_status({"network_outage_misses": {"count": 1, "last": {"signal_time": "2024-01-01T00:00:00+00:00",
                                                                     "direction": "long"}}})
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    row = {"id": "shadow", "detail": "運行中"}
    ms._note_outage_misses(row, root)
    assert row["problem_level"] == "attention"
    text = row["error_summary"]
    assert "影子 p1 因斷網錯過信號" in text and "做空" in text and "累計 3 筆" in text and "p2" not in text
    for banned in ("/api", "§", "network_outage", "master_flags", "skips", "rejects"):
        assert banned not in text


def test_manager_snapshot_notes_recent_fxnext_outage_misses(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot as ms
    root = tmp_path / "fxnext"
    monkeypatch.setenv("FX_FXNEXT_LIVE_DIR", str(root))
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    now = pd.Timestamp.now(tz="UTC")
    (root / "n1").mkdir(parents=True)
    (root / "lane.json").write_text(json.dumps({"wall_clock": now.isoformat(), "pipelines": ["n1"]}))
    (root / "n1" / "status.json").write_text(json.dumps({"state": "current", "network_outage_misses": {
        "count": 2, "last": {"as_of_bar": (now - pd.Timedelta(hours=1)).isoformat(), "leg_id": "x", "side": "long"}}}))
    row = {"id": "fxnext-live"}
    ms._enrich_fxnext(row)
    assert "n1 因斷網錯過信號" in row["error_summary"] and "做多" in row["error_summary"]
    assert row["problem_level"] == "attention"
