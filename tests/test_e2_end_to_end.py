"""E2 端到端：Mac 帳本真 seed 到假工作站 → 工作站影子進程推進 → 發佈器寫寄件匣 → 鏡像（pull 的 Mirror）
→ Mac 併帳 ⟹ 帳本逐行相同、Mac 重放核對通過；parallel 與 Mac 自己的帳本比對一致；edge 階段 Mac 不推進。

全部在臨時目錄，不碰 data/、.edge/ 真目錄，不連工作站。"""
import pandas as pd

from fx.bridge.livestore import LiveStore
from fx.edge import shadow_protocol as sp
from fx.edge.outbox import Outbox
from fx.edge.publisher import Publisher
from fx.edge.pull import Mirror
from fx.edge.shadow_lane import ShadowLane
from fx.shadow import edge_apply as ea
from fx.shadow import edge_cmd
from fx.shadow.compose import build_feed
from fx.shadow.runner import Pipeline

from shadow_edge_fixtures import World, dump, stream
from test_shadow_edge_cmd import FakeRemote


class Clock:
    def __init__(self, t):
        self.t = pd.Timestamp(t)

    def __call__(self):
        return self.t


class Station:
    """假工作站：.edge/shadow（seed 目標）＋本機行情＋影子進程＋發佈器＋寄件匣。"""

    def __init__(self, tmp, world: World):
        self.base = tmp / "ws-root"
        self.remote = FakeRemote(self.base)
        self.edge = self.base / ".edge"
        self.clock = Clock("2024-07-10T10:04:00Z")
        self.t = 1_765_274_400.0
        self.outbox = None
        self.lane = None
        self.publisher = None
        self.world = world
        self.tmp = tmp

    def start(self):
        feed = build_feed({}, self.world.tmp / "ws-live", self.tmp / "ws-state.json", routes={},
                          policy_path=self.tmp / "no-policy.yaml")
        self.lane = ShadowLane(self.edge / "shadow", feed, status_file=self.edge / "state" / "shadow_status.json",
                               clock=self.clock, log=lambda m: None)
        self.outbox = Outbox(self.edge / "outbox", writer=True, now=lambda: self.t)
        self.publisher = Publisher(self.edge / "shadow", self.outbox, now=lambda: self.t)

    def step(self, now):
        self.clock.t = pd.Timestamp(now)
        self.t += 60
        self.lane.step()
        return self.publisher.run_once()

    def close(self):
        if self.lane is not None:
            self.lane.close()
        if self.outbox is not None:
            self.outbox.close()


def pull(station: Station, world: World, mirror: Mirror, from_seq: int) -> int:
    reader = Outbox(station.edge / "outbox")
    seq = from_seq
    while True:
        recs = reader.read(seq + 1, 100)
        if not recs:
            return seq
        for rec in recs:
            mirror.append(rec)
            seq = rec["seq"]


def _world(tmp_path):
    w = World(tmp_path, host="windows-office", mac_until="2024-07-10T10:04:00Z")
    w.outbox.close()                       # 夾具自帶的鏡像寫者不用：鏡像由 pull 的 Mirror 寫
    (w.data_dir / w.host / "outbox").exists() and [p.unlink() for p in (w.data_dir / w.host / "outbox").glob("*")]
    return w


def test_parallel_round_trip_identical_and_matches_mac(tmp_path):
    w = _world(tmp_path)
    st = Station(tmp_path, w)
    edge_cmd.seed(w.root, w.data_dir, w.name, w.host, "parallel", st.remote, out=lambda *_: None)
    assert (st.edge / "shadow" / w.name / ".ready").exists()
    st.start()
    mirror = Mirror(w.data_dir / w.host / "outbox")
    applier = w.applier()
    mac = Pipeline(w.journal, w.live)
    seq = 0
    for now in ("2024-07-10T10:08:00Z", "2024-07-10T10:12:00Z", "2024-07-10T10:16:00Z"):
        pub = st.step(now)
        assert pub["pipelines"][w.name]["error"] is None, pub
        mac.tick(now=now)
        seq = pull(st, w, mirror, seq)
        applier.run_once(ea.read_registry(w.root))
    assert not w.alarms()
    ws_ledger = st.edge / "shadow" / w.name / "ledger.sqlite3"
    mirror_ledger = w.parallel_target()
    a, b = dump(ws_ledger), dump(mirror_ledger)
    assert a["bars"] == b["bars"] and a["ledger"] == b["ledger"] and a["skips"] == b["skips"]
    assert a["status"] == b["status"] and a["counts"]["bars"] > 0
    assert '"executor": "edge"' in a["status"]
    cmp = edge_cmd.compare_ledgers(w.journal.path, mirror_ledger)
    assert cmp["bars"]["first_diff"] is None and cmp["bars"]["compared"] == a["counts"]["bars"]
    assert cmp["ledger"]["first_diff"] is None
    mac.close()
    st.close()


def test_outage_then_catch_up_still_identical(tmp_path):
    """Mac 長時間拉不到（鏡像不前進）：工作站照跑；連回後一次補齊，帳本仍逐行相同。"""
    w = _world(tmp_path)
    st = Station(tmp_path, w)
    edge_cmd.seed(w.root, w.data_dir, w.name, w.host, "parallel", st.remote, out=lambda *_: None)
    st.start()
    mirror = Mirror(w.data_dir / w.host / "outbox")
    applier = w.applier()
    for now in ("2024-07-10T10:06:00Z", "2024-07-10T10:09:00Z", "2024-07-10T10:12:00Z", "2024-07-10T10:16:00Z"):
        st.step(now)                        # 期間 Mac 什麼都沒拉
    pull(st, w, mirror, 0)
    applier.run_once(ea.read_registry(w.root))
    assert not w.alarms()
    assert dump(st.edge / "shadow" / w.name / "ledger.sqlite3")["bars"] == dump(w.parallel_target())["bars"]
    st.close()


def test_edge_phase_mac_ledger_follows_station(tmp_path):
    w = _world(tmp_path)
    st = Station(tmp_path, w)
    edge_cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", st.remote, out=lambda *_: None)
    assert ea.read_registry(w.root)[w.name]["phase"] == "edge"
    before = dump(w.journal.path)["counts"]["bars"]
    st.start()
    mirror = Mirror(w.data_dir / w.host / "outbox")
    applier = w.applier()
    seq = 0
    for now in ("2024-07-10T10:08:00Z", "2024-07-10T10:16:00Z"):
        st.step(now)
        seq = pull(st, w, mirror, seq)
        applier.run_once(ea.read_registry(w.root))
    assert not w.alarms()
    a, b = dump(st.edge / "shadow" / w.name / "ledger.sqlite3"), dump(w.journal.path)
    assert b["counts"]["bars"] > before
    assert a["bars"] == b["bars"] and a["ledger"] == b["ledger"] and a["status"] == b["status"]
    # Mac 端在帳本上整段重建：重放核對（持倉、成交）一致
    Pipeline(w.journal, LiveStore(tmp_path / "live")).close()
    st.close()
