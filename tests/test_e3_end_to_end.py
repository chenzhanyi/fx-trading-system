"""E3 端到端：總台 package_cmd（draft→approve→push）→ 假遠端寫進工作站收件匣 → 工作站包管理器（核驗、生效、
交接、目標單、事件）→ 寄件匣 → 鏡像（pull 的 Mirror）→ Mac 併帳器（E2）＋策略包匯總（package_mirror）。

驗：事件與狀態、目標單逐字相同、Mac 重算核對 match；v2 增一條、退一條；退回；改一個位元組的包被拒且注意事項出現。
全部在臨時目錄，金鑰在測試裡產生；不碰 data/、.edge/ 真目錄，不連工作站。
"""
import json

import pandas as pd
import pytest
import yaml

from fx.backtest import CostModel, Sizing
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.edge.outbox import Outbox
from fx.edge.package_manager import PackageManager
from fx.edge.publisher import Publisher
from fx.edge.pull import Mirror
from fx.edge.shadow_lane import ShadowLane
from fx.live import package_cmd as pc
from fx.live.target_book import decode_book
from fx.operations import manager_snapshot as ms
from fx.shadow import edge_apply as ea
from fx.shadow import edge_cmd
from fx.shadow.compose import build_feed
from fx.shadow.package_mirror import PackageMirror
from fx.shadow.runner import Pipeline, register
from fx.stratgen.freeze import deps_sha256

from shadow_edge_fixtures import dump
from test_edge_package_manager import ALPHA, BETA, make_strategy, stream
from test_package_cmd import RISK, ROUTING
from test_shadow_edge_cmd import FakeRemote

WS = "windows-office"
ACCOUNT = "real03"
SPEC = config.symbol("EURUSD")
START = pd.Timestamp("2024-07-10T10:02:00Z")
GAMMA = """from fx.backtest import Open, Close
DEFAULTS = {}
class Strategy:
    def on_bar(self, ctx):
        hm = ctx.now.strftime("%H:%M")
        if hm == "10:16":
            return Open("short", stop=1.12)
        if hm == "10:30":
            return Close("flat")
"""


def T(hms: str) -> float:
    return pd.Timestamp(f"2024-07-10T{hms}Z").timestamp()


class World:
    def __init__(self, tmp):
        self.tmp = tmp
        # ── Mac ──
        self.root = tmp / "shadow"                     # data/shadow
        self.data_dir = tmp / "edge"                   # data/edge
        self.packages = tmp / "packages"               # data/packages
        live = LiveStore(tmp / "mac-live")
        live.write("sim", "EURUSD", stream())
        for name, code, body in (("pa", "e3_alpha", ALPHA), ("pb", "e3_beta", BETA), ("pc", "e3_gamma", GAMMA)):
            j = register(self.root, name, make_strategy(tmp, code, body), "sim", symbols={"EURUSD": SPEC},
                         cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                         warmup_days=1, now=START, simulated=True)
            p = Pipeline(j, live)
            p.tick(now="2024-07-10T10:04:00Z")
            p.close()
        routing = tmp / "live_routing.yaml"
        routing.write_text(yaml.safe_dump(ROUTING, allow_unicode=True), encoding="utf-8")
        # ── 工作站 ──
        self.ws_base = tmp / "ws-root"
        self.remote = FakeRemote(self.ws_base)
        self.edge = self.ws_base / ".edge"
        for name in ("pa", "pb", "pc"):
            edge_cmd.seed(self.root, self.data_dir, name, WS, "edge", self.remote, out=lambda *_: None)
        LiveStore(tmp / "ws-live").write("sim", "EURUSD", stream())
        deps = deps_sha256()["combined"]
        self.ctx = pc.Context(
            packages_dir=self.packages, shadow_root=self.root, edge_dir=self.data_dir, mounts_dir=tmp / "mounts",
            routing_path=routing, key_file=tmp / "secrets" / "package_ed25519.key", risk=RISK,
            source_workstations={ACCOUNT: WS}, judge_fn=self.judge, tradable_fn=lambda: {"EURUSD"},
            deps_fn=lambda: deps, remote_factory=self.remote_for, clock=lambda: "2026-12-14T08:00:00+00:00")
        public = pc.keygen(self.ctx.key_file)
        (self.edge / "secret").mkdir(parents=True)
        (self.edge / "secret" / "package_ed25519.pub").write_text(public + "\n")   # deploy_edge 推公鑰的位置
        self.t = T("10:04:00")
        feed = build_feed({}, tmp / "ws-live", tmp / "ws-state.json", routes={}, policy_path=tmp / "no-policy.yaml")
        self.lane = ShadowLane(self.edge / "shadow", feed, status_file=self.edge / "state" / "shadow_status.json",
                               clock=lambda: pd.Timestamp(self.t, unit="s", tz="UTC"), log=lambda m: None)
        self.outbox = Outbox(self.edge / "outbox", writer=True, now=lambda: self.t)
        self.publisher = Publisher(self.edge / "shadow", self.outbox, now=lambda: self.t)
        self.pm = PackageManager(self.edge, self.outbox, workstation=WS, now=lambda: self.t, routing_file=routing)
        # ── Mac 的回傳管線 ──
        self.mirror = Mirror(self.data_dir / WS / "outbox")
        self.pulled = 0
        self.summary = PackageMirror(self.root, self.data_dir, self.packages)
        self.applier = ea.EdgeApplier(self.root, self.data_dir, observer=self.summary.observe)

    # Mac
    def judge(self, code):
        """資格四條：都不是正式通過篩選的策略（screen 不過）⟹ 演練用特批。"""
        checks = [{"key": k, "ok": k != "screen"} for k in ("frozen", "screen", "holdout", "shadow", "symbol")]
        return {"strategy": code, "version": 1, "checks": checks, "reasons": ["screen 不過"], "symbol": "EURUSD"}

    def remote_for(self, host):
        assert host == WS
        return self.remote

    @property
    def desk(self):
        return pc.Desk(self.ctx, WS)

    def release(self, pipelines):
        d = self.desk.draft(pipelines, account=ACCOUNT)
        return self.desk.approve(d["id"], special="E3 演練")

    # 工作站一輪：影子推進 → 發佈 → 包管理器
    def station(self, hms):
        self.t = T(hms)
        self.lane.step()
        pub = self.publisher.run_once()
        assert all(v["error"] is None for v in pub["pipelines"].values()), pub
        return self.pm.run_once()

    # Mac 一輪：拉鏡像 → 併帳 → 匯總
    def mac(self):
        reader = Outbox(self.edge / "outbox")
        while True:
            recs = reader.read(self.pulled + 1, 200)
            if not recs:
                break
            for rec in recs:
                self.mirror.append(rec)
                self.pulled = rec["seq"]
        reg = ea.read_registry(self.root)
        self.applier.run_once(reg)
        self.summary.run_once(reg)
        assert not ea.read_alarms(self.data_dir / WS)

    def both(self, hms):
        out = self.station(hms)
        self.mac()
        return out

    # 觀察
    @property
    def pdir(self):
        return self.data_dir / WS / "packages"

    def state(self):
        return json.loads((self.pdir / "state.json").read_text(encoding="utf-8"))

    def checks(self):
        return json.loads((self.pdir / "checks.json").read_text(encoding="utf-8"))

    def events(self):
        return [json.loads(x) for x in (self.pdir / "events.jsonl").read_text(encoding="utf-8").splitlines()]

    def ws_targets(self, p):
        return (self.edge / "live_targets" / p / "targets.jsonl").read_text(encoding="utf-8")

    def mac_targets(self, p):
        return (self.data_dir / WS / "live_targets" / p / "targets.jsonl").read_text(encoding="utf-8")

    def ws_state(self):
        return json.loads((self.edge / "packages" / "state.json").read_text(encoding="utf-8"))

    def assert_synced(self, pipes):
        """目標單逐字相同、帳本逐行相同、核對只有 match。"""
        for p in pipes:
            assert self.mac_targets(p) == self.ws_targets(p), p
            a, b = dump(self.edge / "shadow" / p / "ledger.sqlite3"), dump(self.root / p / "ledger.sqlite3")
            assert a["bars"] == b["bars"] and a["ledger"] == b["ledger"] and a["status"] == b["status"], p
        # 設計：同一輪工作站先送目標單、後送閘門事件 ⟹ 最近一輪（工作站時鐘 = 現在）的目標單要等鏡像讀到
        # 之後的記錄才核對；更早的必須全部核對完，且結果都是 match。
        ck = self.checks()
        now = pd.Timestamp(self.t, unit="s", tz="UTC")
        assert all(pd.Timestamp(x["record_at"]) == now for x in ck["pending"]), ck["pending"]
        assert ck["mismatches"] == []
        for p in pipes:
            row = ck["pipelines"][p]
            n = len(self.ws_targets(p).splitlines()) - sum(x["pipeline"] == p for x in ck["pending"])
            assert n > 0 and set(row) == {"match", "last"} and row["match"] == n, (p, row)

    def close(self):
        self.lane.close()
        self.outbox.close()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def test_package_round_trip_v1_v2_rollback_and_tamper(world, monkeypatch):
    w = world
    # ── v1：pa、pb ──
    out = w.release(["pa", "pb"])
    assert out["version"] == 1 and out["kind"] == "special" and out["pushed"]
    assert sorted(p.name for p in (w.edge / "packages" / "inbox").iterdir()) == ["pkg-1.json", "pkg-1.ready",
                                                                                 "pkg-1.sig"]
    w.both("10:05:30")
    assert w.ws_state()["staged"]["version"] == 1
    st = w.state()
    assert st["staged_version"] == 1 and {st["entries"][p]["status"] for p in ("pa", "pb")} == {"pending"}
    for hms in ("10:07:00", "10:09:00", "10:11:00", "10:13:00"):
        w.both(hms)
    st = w.state()
    assert st["active_version"] == 1 and st["staged_version"] is None
    assert {p: e["status"] for p, e in st["entries"].items()} == {"pa": "active", "pb": "active"}
    assert [e["event"] for e in w.events()] == ["received", "staged", "entry_effective", "entry_effective", "active"]
    assert all(isinstance(e["seq"], int) and e["workstation"] == WS for e in w.events())
    books = [decode_book(x) for x in w.ws_targets("pa").splitlines()]
    assert [(p["side"]) for p in books[-1]["positions"]] == ["short"]           # 10:10 開空（生效後）
    w.assert_synced(["pa", "pb"])
    assert w.desk.status()["reported"]["active_version"] == 1

    # ── v2：加 pc、移除 pb（退役）──
    out = w.release(["pa", "pc"])
    assert out["version"] == 2 and out["prev_version"] == 1
    m2 = w.desk.manifest(2)
    assert [r["pipeline"] for r in m2["retiring"]] == ["pb"] and m2["retiring"][0]["since_version"] == 2
    w.both("10:14:30")                                                       # staged：生效 10:15
    for hms in ("10:16:00", "10:18:00", "10:20:00"):
        w.both(hms)
    st = w.state()
    assert st["active_version"] == 2
    assert {p: e["status"] for p, e in st["entries"].items()} == {"pa": "active", "pb": "retired", "pc": "active"}
    assert "retired_done" in [e["event"] for e in w.events()]
    w.assert_synced(["pa", "pb", "pc"])
    assert w.desk.status()["entries"][1]["status_label"] == "已退役"

    # ── 退回 v2 → v1 ──
    rb = w.desk.rollback()
    assert (rb["from"], rb["to"], rb["pushed"]) == (2, 1, True)
    w.both("10:20:30")
    st = w.state()
    assert st["rolled_back"]["from"] == 2 and st["rolled_back"]["to"] == 1
    for hms in ("10:22:00", "10:24:00"):
        w.both(hms)
    st = w.state()
    assert st["active_version"] == 1 and st["staged_version"] is None
    assert w.ws_state()["active_version"] == 1
    assert {p: e["status"] for p, e in st["entries"].items()} == {"pa": "active", "pb": "active", "pc": "retiring"}
    assert w.desk.expected_active() == 1
    for hms in ("10:31:00", "10:33:00", "10:35:00"):                         # pc 10:30 平倉 ⟹ 退役完畢
        w.both(hms)
    assert w.state()["entries"]["pc"]["status"] == "retired"
    w.assert_synced(["pa", "pb", "pc"])
    assert w.state()["alerts"] == []

    # ── 改一個位元組的包：工作站拒收，Mac 注意事項 ──
    d = w.desk.draft(["pa"], account=ACCOUNT)
    out = w.desk.approve(d["id"], special="E3 演練", push=False)
    assert out["version"] == 3

    class Tamper(FakeRemote):
        def upload(self, local, rel):
            super().upload(local, rel)
            if rel.endswith("pkg-3.json"):
                self.good = self.sha256(rel)
                path = self._p(rel)
                raw = bytearray(path.read_bytes())
                raw[len(raw) // 2] ^= 1
                path.write_bytes(bytes(raw))

        def sha256(self, rel):                                              # 傳輸中被改、核對沒抓到（最壞情況）
            return getattr(self, "good", None) if rel.endswith("pkg-3.json") and hasattr(self, "good") \
                else super().sha256(rel)

    w.remote = Tamper(w.ws_base)
    w.desk.push(3)
    w.both("10:36:00")
    w.both("10:38:00")
    assert w.ws_state()["active_version"] == 1
    st = w.state()
    assert st["active_version"] == 1 and "3" in st["rejected"]
    assert any("拒收策略包 v3" in a for a in st["alerts"])
    assert w.desk.expected_active() == 1
    monkeypatch.setenv("FX_EDGE_PULL_DIR", str(w.data_dir))
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    row = {"id": "shadow", "detail": "運行中"}
    ms._note_package_alerts(row, w.root)
    assert "工作站 windows-office 拒收策略包 v3" in (row["error_summary"] or "")


def test_mac_offline_then_catch_up_still_matches(world):
    """Mac 長時間沒拉（鏡像不前進）：工作站照常生效、產出；連回後一次補齊，核對仍全部 match（靠併帳時記下的各時刻快照）。"""
    w = world
    w.release(["pa", "pc"])
    for hms in ("10:05:30", "10:07:00", "10:10:00", "10:12:00", "10:17:00", "10:19:00", "10:21:00"):
        w.station(hms)
    assert w.ws_state()["active_version"] == 1
    w.mac()
    st = w.state()
    assert st["active_version"] == 1 and {p: e["status"] for p, e in st["entries"].items()} == {
        "pa": "active", "pc": "active"}
    w.assert_synced(["pa", "pc"])
    assert w.checks()["pipelines"]["pa"]["match"] >= 4
