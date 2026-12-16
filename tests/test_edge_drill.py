"""E4 §13.3 驗收演練：演練條目（drill- 管道）與簽名的演練目標控制單、工作站唯讀觀測、總台演練包，
以及 scripts/p5_edge_acceptance.py 在模擬工作站（真包管理器 + 真網關 + 模擬券商／下單 EA）上整套跑通。

全部在臨時目錄；不碰真實 data/、.edge/、strategies/；不連工作站；只綁 127.0.0.1。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import threading
from pathlib import Path

import pytest

from fx.bridge.receiver import BridgeConfig
from fx.data import config as data_config
from fx.edge import drill_status
from fx.edge import package as pk
from fx.edge.gateway_host import EdgeGateway
from fx.edge.package_manager import PackageManager
from fx.edge.server import make_edge_server
from fx.live import package_cmd as pc
from fx.live.journal import iso
from fx.live.sim_broker import Clock, SimBroker, SimLink, SimOrderEA, SimTerminal

from test_edge_package_manager import WS, Env, T, U, go_v1

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "edge-drill-token-0123456789"
DEMO, DEMO_SRV = 52158008, "FXCM-USDDemo02"


def _load_script():
    spec = importlib.util.spec_from_file_location("p5_edge_acceptance", ROOT / "scripts" / "p5_edge_acceptance.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


acc_mod = _load_script()


def drill_entry(pipe="drill-t-a", code="drill_t_a", magic=20263951, **over):
    e = {"strategy_id": f"{code}:v1", "strategy": code, "version": 1, "pipeline": pipe,
         "code_sha256": "a" * 64, "sheet_sha256": "b" * 64, "symbol": "EURUSD", "timeframe": "M1", "magic": magic,
         "sizing": "fixed", "base_lots": 0.01, "max_lots": 0.01, "priority": 900, "max_drawdown_pct": None,
         "mode": "exec", "eligibility": {k: False for k in pk.ELIGIBILITY_KEYS}, "special": "演練"}
    e.update(over)
    return e


def pos(leg="L1", side="long", stop=1.09, target=1.2, symbol="EURUSD"):
    from fx.live import drill
    return drill._pos(leg, side, stop, target, symbol=symbol)


# ── 格式 ────────────────────────────────────────────────
def test_drill_entry_rules_in_manifest():
    env_kw = dict(workstation=WS, account="real03", version=2, prev_version=1, engine_deps_sha256="d" * 64,
                  approval={"kind": "special", "by": "user", "at": "2026-12-15T00:00:00+00:00", "note": "演練"},
                  risk={"max_positions": 4}, retiring=[], created_at="2026-12-15T00:00:00+00:00")
    pk.build_manifest(entries=[drill_entry()], **env_kw)
    bad = {
        "mode paper": drill_entry(mode="paper"),
        "sizing risk": drill_entry(sizing="risk"),
        "lots": drill_entry(base_lots=0.05),
        "max_lots null": drill_entry(max_lots=None),
        "no special": drill_entry(special=None),
        "code": drill_entry(strategy="yt_x", strategy_id="yt_x:v1"),
    }
    for name, e in bad.items():
        with pytest.raises(pk.PackageError):
            pk.build_manifest(entries=[e], **env_kw)
    # drill_ 代號只許用在演練管道
    with pytest.raises(pk.PackageError, match="drill_ 開頭"):
        pk.build_manifest(entries=[drill_entry(pipeline="real-pipe")], **env_kw)
    assert pk.is_drill("drill-x") and not pk.is_drill("fxcm-eur-ma") and not pk.is_drill(None)


def test_check_against_local_skips_ledger_for_drill_entries():
    old = pk.build_manifest(workstation=WS, account="real03", version=1, prev_version=0, engine_deps_sha256="d" * 64,
                            approval={"kind": "special", "by": "user", "at": "2026-12-15T00:00:00+00:00", "note": "x"},
                            risk={"max_positions": 4}, entries=[drill_entry()], created_at="2026-12-15T00:00:00+00:00")
    assert pk.check_against_local(old, local_deps_sha256="d" * 64, active_version=0, pipeline_configs={},
                                  workstation_id=WS) == []
    new = pk.build_manifest(workstation=WS, account="real03", version=2, prev_version=1, engine_deps_sha256="d" * 64,
                            approval={"kind": "special", "by": "user", "at": "2026-12-15T00:00:00+00:00", "note": "x"},
                            risk={"max_positions": 4}, entries=[], retiring=[{"strategy_id": "drill_t_a:v1", "pipeline": "drill-t-a",
                                                            "magic": 20263951, "since_version": 2}],
                            created_at="2026-12-15T00:00:00+00:00")
    assert pk.check_against_local(new, local_deps_sha256="d" * 64, active_version=1, pipeline_configs={},
                                  workstation_id=WS, active_manifest=old, seen_versions=[1]) == []


def test_drill_control_validation_and_signature():
    from fx.edge import ed25519
    c = pk.build_drill_control(workstation=WS, pipeline="drill-t-a", positions=[pos()], pending=[],
                               issued_at="2026-12-15T01:00:00+00:00")
    assert c["action"] == "drill_book" and c["valid_s"] == 3600
    sk, pub = ed25519.generate_keypair()
    data, sig = pk.encode_control(c), pk.sign_control(sk, c)
    assert pk.verify_control(pub, data, sig) == c
    with pytest.raises(pk.PackageError, match="簽名不符"):
        pk.verify_control(pub, data.replace(b"1.09", b"1.08"), sig)
    for bad in ({**c, "pipeline": "fxcm-eur-ma"}, {**c, "valid_s": 10}, {**c, "valid_s": 99999},
                {**c, "positions": [{**pos(), "lots": 0.5}]}, {**c, "positions": [pos()] * 5},
                {**c, "pending": "x"}, {**c, "extra": 1}, {**c, "issued_at": "2026-12-15"}):
        with pytest.raises(pk.PackageError):
            pk.validate_control(bad)


# ── 工作站包管理器 ──────────────────────────────────────
def _drill_entry_for(env, pipe="drill-t-a", magic=20263951, **over):
    return drill_entry(pipe=pipe, magic=magic, **over)


def _ctl(env, stem, issued, positions=(), pending=(), pipe="drill-t-a", ws=WS, valid_s=600):
    c = pk.build_drill_control(workstation=ws, pipeline=pipe, positions=list(positions), pending=list(pending),
                               issued_at=issued, valid_s=valid_s)
    env.push_ctl(c, stem)


def _go_drill(env):
    go_v1(env)
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), _drill_entry_for(env)]))
    env.run("10:06:10")
    assert env.state()["staged"]["entries"]["drill-t-a"]["change"] == "added"
    env.run("10:07:00")
    st = env.state()
    assert st["active_version"] == 2 and st["entry_state"]["drill-t-a"]["role"] == "active"


def test_package_with_drill_entry_staged_without_ledger_and_routed(tmp_path):
    env = Env(tmp_path)
    go_v1(env)
    _ctl(env, "ctl-early", U("10:06"), [pos()])                # 條目還沒生效：拒收
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), _drill_entry_for(env)]))
    env.run("10:06:10")
    ev = [e for e in env.events() if e["event"] == "drill_rejected"]
    assert ev and "不是已生效" in ev[-1]["reasons"][0]
    assert env.state()["drill"]["drill-t-a"]["rejected"]["issued_at"] == U("10:06")
    env.run("10:07:00")
    ents = env.pm.routing_entries()
    assert ents["drill-t-a"]["mode"] == "exec" and ents["drill-t-a"]["magic"] == 20263951
    assert not (env.root / "live_targets" / "drill-t-a").exists()        # 沒有控制單就沒有目標單


def test_drill_control_writes_book_and_guards(tmp_path):
    env = Env(tmp_path)
    _go_drill(env)
    _ctl(env, "ctl-d1", U("10:07"), [pos()])
    env.run("10:07:20")
    books = env.books("drill-t-a")
    assert len(books) == 1
    b = books[0]
    assert b["strategy_id"] == "drill_t_a:v1" and b["seq"] == 1 and b["pipeline"] == "drill-t-a"
    assert b["positions"][0]["leg_id"] == "L1" and b["as_of_bar"] == U("10:07")
    assert b["strategy_fingerprint"] == {"code_sha256": "a" * 64, "sheet_sha256": "b" * 64}
    assert b["valid_until"] == U("10:17")
    assert env.state()["drill"]["drill-t-a"]["issued_at"] == U("10:07")
    sent = [json.loads(__import__("fx.edge.outbox", fromlist=["decode_body"]).decode_body(r))
            for r in env.records("target_book") if r["path"] == "drill-t-a"]
    assert [x["seq"] for x in sent] == [1]                                # 同一輪就補送進寄件匣
    assert env.events()[-1]["event"] == "drill_book"
    # 同一時刻重放：拒收；判定根嚴格遞增
    _ctl(env, "ctl-d1-replay", U("10:07"), [pos()])
    env.run("10:07:30")
    assert env.events()[-1]["event"] == "drill_rejected" and "重放" in env.events()[-1]["reasons"][0]
    _ctl(env, "ctl-d2", "2024-07-10T10:07:31+00:00", [])
    env.run("10:07:40")
    b2 = env.books("drill-t-a")[-1]
    assert b2["seq"] == 2 and b2["positions"] == [] and b2["as_of_bar"] == U("10:08")
    # 太舊、別的工作站、品種不符、格式不對：都拒
    for stem, kw in (("ctl-old", dict(issued="2024-07-10T09:50:00+00:00")),
                     ("ctl-ws", dict(issued="2024-07-10T10:07:50+00:00", ws="other-ws")),
                     ("ctl-sym", dict(issued="2024-07-10T10:07:51+00:00", positions=[pos(symbol="XAUUSD")])),
                     ("ctl-bad", dict(issued="2024-07-10T10:07:52+00:00",
                                      positions=[{**pos(), "side": "up"}]))):
        _ctl(env, stem, kw.pop("issued"), **kw)
        env.run("10:08:00")
        assert env.events()[-1]["event"] == "drill_rejected", stem
    assert len(env.books("drill-t-a")) == 2
    # 普通管道不受影響
    assert env.books("pa")


def test_drill_retire_auto_flattens_then_done(tmp_path):
    env = Env(tmp_path)
    _go_drill(env)
    _ctl(env, "ctl-d1", U("10:07"), [pos()])
    env.run("10:07:20")
    retiring = [{"strategy_id": "drill_t_a:v1", "pipeline": "drill-t-a", "magic": 20263951, "since_version": 3}]
    env.push(env.manifest(3, 2, [env.entry("pa", 20270001)], retiring))
    env.run("10:07:30")
    _ctl(env, "ctl-nonflat", "2024-07-10T10:07:31+00:00", [pos()])     # 還沒退役生效：照收
    env.run("10:07:40")
    assert env.books("drill-t-a")[-1]["seq"] == 2
    env.run("10:08:00")                                                  # 退役生效 ⟹ 自動補空目標 ⟹ 退役完畢
    st = env.state()
    assert st["entry_state"]["drill-t-a"]["role"] == "retiring" and st["retiring"]["drill-t-a"]["done"] is True
    last = env.books("drill-t-a")[-1]
    assert last["seq"] == 3 and last["positions"] == [] and last["pending"] == []
    assert "retired_done" in env.names()
    _ctl(env, "ctl-after", "2024-07-10T10:08:05+00:00", [])
    env.run("10:08:10")
    assert env.events()[-1]["event"] == "drill_rejected" and "退役完畢" in env.events()[-1]["reasons"][0]
    assert env.state()["active_version"] == 3


def test_drill_retiring_rejects_non_flat_control(tmp_path):
    env = Env(tmp_path)
    _go_drill(env)
    _ctl(env, "ctl-d1", U("10:07"), [pos()])
    env.run("10:07:20")
    retiring = [{"strategy_id": "drill_t_a:v1", "pipeline": "drill-t-a", "magic": 20263951, "since_version": 3}]
    env.push(env.manifest(3, 2, [env.entry("pa", 20270001)], retiring))
    env.run("10:07:30")
    # 退役剛生效、還沒輪到產出（同一輪先收件再生效）：把 done 暫時拿掉，驗「退役中只收空目標」
    env.run("10:08:00")
    st = env.state()
    st["retiring"]["drill-t-a"]["done"] = False
    (env.root / "packages" / "state.json").write_text(json.dumps(st), encoding="utf-8")
    pm = env.manager()
    _ctl(env, "ctl-nf", "2024-07-10T10:08:01+00:00", [pos()])
    env.run("10:08:02", pm=pm)
    rej = [e for e in env.events() if e["event"] == "drill_rejected"]
    assert rej and "只收空目標" in rej[-1]["reasons"][0]


def test_mirror_does_not_recompute_drill_targets(tmp_path):
    from fx.shadow.package_mirror import HostMirror, PackageMirror
    m = PackageMirror(tmp_path / "shadow", tmp_path / "data", tmp_path / "packages")
    h = HostMirror(m, WS)
    item = {"pipeline": "drill-t-a", "seq": 1, "book": {"engine": "native"}, "record_at": None, "queued_at": None}
    out = h._verify(item)
    assert out[0] == "unknown" and "演練" in out[1]


# ── 工作站唯讀觀測 ──────────────────────────────────────
def test_drill_status_rejects_non_drill_names(capsys, tmp_path):
    assert drill_status.main(tmp_path, ["fxcm-eur-ma"]) == 2
    assert "drill-" in json.loads(capsys.readouterr().out)["error"]
    assert drill_status.main(tmp_path, ["drill-x"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["login"] is None and out["packages"]["active_version"] is None


def test_drill_status_cli_registered():
    import argparse
    from fx.edge import cli
    p = argparse.ArgumentParser()
    cli.add_args(p)
    a = p.parse_args(["drill-status", "--pipeline", "drill-p5-a", "--pipeline", "drill-p5-b", "--after-id", "7"])
    assert a.pipeline == ["drill-p5-a", "drill-p5-b"] and a.after_id == 7 and not a.replay


# ── 總台：演練包與演練控制單 ────────────────────────────
class FakeRemote:
    def __init__(self, root: Path | None = None):
        self.root, self.files = root, {}

    def _path(self, rel):
        assert rel.startswith(".edge/")
        return self.root / rel[len(".edge/"):]

    def mkdir(self, rel):
        if self.root is not None:
            self._path(rel).mkdir(parents=True, exist_ok=True)

    def upload(self, local, rel):
        data = Path(local).read_bytes()
        self.files[rel] = data
        if self.root is not None:
            self._path(rel).write_bytes(data)

    def sha256(self, rel):
        return hashlib.sha256(self.files[rel]).hexdigest() if rel in self.files else None

    def put_empty(self, rel):
        self.files[rel] = b""
        if self.root is not None:
            self._path(rel).write_bytes(b"")


def make_desk(tmp: Path, remote, clock=lambda: "2026-12-15T03:00:00+00:00", routing=None):
    routing_path = tmp / "desk_routing.yaml"
    routing_path.write_text(routing or (data_config.ROOT / "config" / "live_routing.yaml").read_text(encoding="utf-8"),
                            encoding="utf-8")
    ctx = pc.Context(packages_dir=tmp / "desk_packages", shadow_root=tmp / "desk_shadow", edge_dir=tmp / "desk_edge",
                     mounts_dir=tmp / "desk_mounts", routing_path=routing_path,
                     key_file=tmp / "desk_secrets" / "package_ed25519.key", risk={}, source_workstations={},
                     judge_fn=lambda code: {}, tradable_fn=lambda: {"EURUSD"}, deps_fn=lambda: "d" * 64,
                     remote_factory=lambda host: remote, clock=clock)
    pub = pc.keygen(ctx.key_file)
    return pc.Desk(ctx, WS), pub


def _base_package(desk, entries, risk=None, version=1):
    m = pk.build_manifest(workstation=WS, account="52158008", version=version, prev_version=0,
                          engine_deps_sha256="d" * 64,
                          approval={"kind": "special", "by": "user", "at": "2026-12-15T02:00:00+00:00", "note": "x"},
                          risk=risk or {"max_positions": 4}, entries=entries, created_at="2026-12-15T02:00:00+00:00")
    secret = pc.load_secret(desk.ctx.key_file)
    desk.dir.mkdir(parents=True, exist_ok=True)
    (desk.dir / f"pkg-{version}.json").write_bytes(pk.encode_manifest(m))
    (desk.dir / f"pkg-{version}.sig").write_bytes(pk.sign_manifest(secret, m))
    desk.push(version)
    return m


def _real_entry(pipe="fxcm-eur-ma", magic=20263001):
    return {"strategy_id": "ma_cross_demo:v3", "strategy": "ma_cross_demo", "version": 3, "pipeline": pipe,
            "code_sha256": "c" * 64, "sheet_sha256": "e" * 64, "symbol": "EURUSD", "timeframe": "M15",
            "magic": magic, "sizing": "risk", "base_lots": 0.01, "max_lots": None, "priority": 100,
            "max_drawdown_pct": None, "mode": "exec", "eligibility": {k: False for k in pk.ELIGIBILITY_KEYS},
            "special": "E4"}


def test_desk_drill_package_keeps_other_entries_and_retires_drill(tmp_path):
    remote = FakeRemote()
    desk, pub = make_desk(tmp_path, remote)
    base = _base_package(desk, [_real_entry()])
    out = desk.drill_package([acc_mod.drill_entry(acc_mod.A), acc_mod.drill_entry(acc_mod.B)], note="E4 演練")
    assert out["version"] == 2 and out["pushed"] and out["retiring"] == []
    m2 = desk.manifest(2)
    assert [e["pipeline"] for e in m2["entries"]] == ["drill-p5-a", "drill-p5-b", "fxcm-eur-ma"]
    assert next(e for e in m2["entries"] if e["pipeline"] == "fxcm-eur-ma") == base["entries"][0]
    assert m2["risk"] == base["risk"] and m2["approval"]["kind"] == "special" and m2["prev_version"] == 1
    assert pk.verify_signed(bytes.fromhex(pub), (desk.dir / "pkg-2.json").read_bytes(),
                            (desk.dir / "pkg-2.sig").read_bytes())
    assert ".edge/packages/inbox/pkg-2.ready" in remote.files
    out3 = desk.drill_package([], note="演練結束")
    m3 = desk.manifest(3)
    assert [e["pipeline"] for e in m3["entries"]] == ["fxcm-eur-ma"]
    assert sorted(r["pipeline"] for r in m3["retiring"]) == ["drill-p5-a", "drill-p5-b"]
    assert all(r["since_version"] == 3 for r in m3["retiring"]) and out3["prev_version"] == 2
    assert desk.expected_active() == 3
    approvals = [json.loads(x) for x in (desk.dir / "approvals.jsonl").read_text().splitlines()]
    assert approvals[-1]["drill"] == [] and approvals[-2]["drill"] == ["drill-p5-a", "drill-p5-b"]


def test_desk_drill_package_refuses_non_drill_and_magic_collision(tmp_path):
    desk, _ = make_desk(tmp_path, FakeRemote())
    with pytest.raises(pc.PackageCmdError, match="還沒有生效中的策略包"):
        desk.drill_package([acc_mod.drill_entry(acc_mod.A)], note="x")
    _base_package(desk, [_real_entry()])
    with pytest.raises(pc.PackageCmdError, match="只許演練條目"):
        desk.drill_package([_real_entry("fxcm-other", 20263005)], note="x")
    with pytest.raises(pc.PackageCmdError, match="特批理由"):
        desk.drill_package([acc_mod.drill_entry(acc_mod.A)], note=" ")
    with pytest.raises(pc.PackageCmdError, match="用過"):
        desk.drill_package([drill_entry(pipe="drill-p5-z", code="drill_p5_z", magic=20263001)], note="x")
    assert desk.signed_versions() == [1]


def test_desk_drill_book_signs_and_uploads(tmp_path):
    remote = FakeRemote()
    desk, pub = make_desk(tmp_path, remote)
    out = desk.drill_book("drill-p5-a", [pos()], [], valid_s=900)
    name = out["name"]
    data = remote.files[f".edge/packages/inbox/{name}.json"]
    c = pk.verify_control(bytes.fromhex(pub), data, remote.files[f".edge/packages/inbox/{name}.sig"])
    assert c["pipeline"] == "drill-p5-a" and c["valid_s"] == 900 and f".edge/packages/inbox/{name}.ready" in remote.files
    from fx.edge.package_manager import CTL_RE
    assert CTL_RE.fullmatch(name)
    with pytest.raises(pc.PackageCmdError):
        desk.drill_book("fxcm-eur-ma", [pos()], [])
    # 私鑰不出現在任何產物裡
    secret_hex = (tmp_path / "desk_secrets" / "package_ed25519.key").read_text().strip()
    for p in desk.dir.rglob("*"):
        if p.is_file():
            assert secret_hex.encode() not in p.read_bytes()


# ── 腳本：在模擬工作站上整套跑 ─────────────────────────
class World:
    """一台模擬工作站：真包管理器 + 真網關（帳戶跟隨）+ 真 EdgeServer（127.0.0.1:0）+ 模擬券商與下單 EA。
    執行器狀態檔 state/edge_status.json 每秒寫一次（hold 期間不寫 ⟹ 觀測到執行器停）。"""

    def __init__(self, tmp: Path, *, drift_every=10, drift_points=5):
        self.tmp = tmp
        self.env = Env(tmp)
        self.root = self.env.root
        self.clock = Clock(T("10:05:30"))
        self.routing = tmp / "routing_full.yaml"
        self.routing.write_text((data_config.ROOT / "config" / "live_routing.yaml").read_text(encoding="utf-8"),
                                encoding="utf-8")
        rules = tmp / "rules"
        rules.mkdir()
        (rules / f"{DEMO_SRV}.json").write_text(json.dumps({"schema": "fx.broker_probe", "schema_version": 1,
                                                             "server": DEMO_SRV, "mode": "hedging"}))
        self.rules = rules
        self.remote = FakeRemote(self.root)
        self.desk, pub = make_desk(tmp, self.remote, clock=lambda: _iso_s(self.clock()))
        (self.root / "secret" / "package_ed25519.pub").write_text(pub + "\n")
        self.pm = PackageManager(self.root, self.env.outbox, workstation=WS, now=self.clock,
                                 routing_file=self.routing)
        self.broker = SimBroker(self.clock, login=DEMO, server=DEMO_SRV, trade_mode="demo")
        self.pid, self.running, self.port = 4000, False, 0
        self.drift_every, self.drift_points = drift_every, drift_points
        self._start()
        self.broker.contract.update({s: float(sp["contract_size"])
                                     for s, sp in self.host.parts["symbol_specs"].items() if s in self.broker.contract})
        self.ea = SimOrderEA(SimTerminal(self.broker), SimLink(self.port, self.clock, TOKEN), self.clock, guard="host")
        self.n = 0

    def _start(self):
        self.host = EdgeGateway(self.root, self.env.outbox, self.pm, routing_file=self.routing, rules_dir=self.rules,
                                send_enabled=True, workstation=WS, now=self.clock, summary_every_s=60)
        bcfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
        self.srv = make_edge_server(bcfg, {"EURUSD": data_config.symbol("EURUSD")}, self.tmp / "live_ea",
                                    self.tmp / "state" / "bridge.json", self.env.outbox, port=self.port,
                                    now=self.clock)
        self.srv.gateway = self.host
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.running = True

    def hold(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.receiver.close()
        self.host.close()
        self.running = False

    def release(self):
        self.pid += 1
        self._start()

    def close(self):
        if self.running:
            self.hold()
        self.env.outbox.close()

    def run(self, seconds):
        for _ in range(max(1, math.ceil(seconds))):
            self.n += 1
            if self.drift_every and self.n % self.drift_every == 0:
                si = self.broker.symbols["EURUSD"]
                self.broker.set_price("EURUSD", si["bid"] + self.drift_points * si["point"])
            self.broker.tick()
            if self.running:
                self.pm.run_once()
                self.ea.on_timer()
                self.host.tick()
                d = self.root / "state"
                d.mkdir(parents=True, exist_ok=True)
                (d / "edge_status.json").write_text(json.dumps({"pid": self.pid, "now": iso(self.clock()),
                                                                "gateway": self.host.summary()}, default=str))
            self.clock.advance(1)

    def base_v1(self):
        self.env.tick("10:05")
        m = self.env.manifest(1, 0, [self.env.entry("pa", 20270001)])
        secret = pc.load_secret(self.desk.ctx.key_file)
        self.desk.dir.mkdir(parents=True, exist_ok=True)
        (self.desk.dir / "pkg-1.json").write_bytes(pk.encode_manifest(m))
        (self.desk.dir / "pkg-1.sig").write_bytes(pk.sign_manifest(secret, m))
        self.desk.push(1)
        for _ in range(60):
            self.run(1)
            if self.pm.state["active_version"] == 1:
                return
        raise AssertionError("v1 沒有生效")


def _iso_s(t: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


class SimOps:
    def __init__(self, world: World):
        self.w = world

    def status(self, after_id=0, replay=False):
        return drill_status.collect(self.w.root, acc_mod.PIPES, after_id=after_id, replay=replay)

    def hold(self):
        self.w.hold()

    def release(self):
        self.w.release()

    def now(self):
        return self.w.clock()

    def sleep(self, s):
        self.w.run(s)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def test_script_full_run_on_simulated_workstation(world):
    world.base_v1()
    lines = []
    acc = acc_mod.Acceptance(SimOps(world), world.desk, out=lines.append, expect_login=DEMO, tag="T1")
    assert acc_mod.print_plan(acc, out=lines.append) == 0
    assert "此刻預檢可過" in "\n".join(lines)
    rc = acc.run()
    text = "\n".join(lines)
    assert rc == 0, text
    names = [n for n, ok, _ in acc.results if ok]
    for want in ("券商止損 = 成交價 − 20 點、止盈 = 成交價 + 40 點（誤差 0.1 點）", "x0 在自己的止盈平倉",
                 "x0 兩輪後仍不重開", "r 仍在、止損止盈沒動", "trade_closed 帶 group",
                 "重啟＋重發同一份目標：沒有新單、沒有改單"):
        assert want in names, text
    assert world.pid == 4001                                   # 真的重啟過一次
    st = world.pm.state
    assert st["active_version"] == 3 and all(st["retiring"][p]["done"] for p in acc_mod.PIPES)
    assert not [o for o in world.broker.orders.values() if o["magic"] in acc_mod.MAGICS.values()]
    assert "不一致 0 筆" in text
    # 非演練條目原樣沿用
    m2, m3 = world.desk.manifest(2), world.desk.manifest(3)
    assert [e for e in m2["entries"] if e["pipeline"] == "pa"] == [e for e in m3["entries"] if e["pipeline"] == "pa"]


def test_script_tightens_x0_tp_again_in_quiet_market(world):
    """12-16 實跑：第一次改單後行情又往下飄，止盈差 0.2 點沒碰到而逾時 ⟹ 之後要繼續往現價收。"""
    world.base_v1()
    lines, si = [], world.broker.symbols["EURUSD"]

    class Quiet(acc_mod.Acceptance):
        def wait_with_move(self, desc, *args, **kwargs):
            if desc != "x0 觸及止盈平倉":
                return super().wait_with_move(desc, *args, **kwargs)
            world.drift_every = 0
            t0, base, run = world.clock(), si["bid"], world.run

            def scripted(seconds):
                el = world.clock() - t0                          # 650 秒再跌 0.4 點；850 秒回升 1.2 點（到不了第一次的 +1 點）
                pts = 0 if el < 650 else -4 if el < 850 else 8
                world.broker.set_price("EURUSD", base + pts * si["point"])
                run(seconds)
            world.run = scripted
            try:
                return super().wait_with_move(desc, *args, **kwargs)
            finally:
                world.run = run
    acc = Quiet(SimOps(world), world.desk, out=lines.append, expect_login=DEMO, tag="Q1")
    assert acc.run() == 0, "\n".join(lines)
    assert sum("x0 止盈改到" in ln for ln in lines) == 2


def test_script_preflight_refuses_real_account_and_cleanup_after_abort(world):
    world.base_v1()
    lines = []
    acc = acc_mod.Acceptance(SimOps(world), world.desk, out=lines.append, expect_login=DEMO + 1, tag="T2")
    assert acc.run() == 2
    assert any("不是指定的" in s for s in lines) and world.desk.signed_versions() == [1]
    # 中途放棄：演練包推了、掛了單之後沒收尾 ⟹ --cleanup 清倉並退役
    acc = acc_mod.Acceptance(SimOps(world), world.desk, out=lines.append, tag="T3")
    acc.started = True
    world.desk.drill_package([acc_mod.drill_entry(acc_mod.A), acc_mod.drill_entry(acc_mod.B)], note="中斷演練")
    acc.wait("演練條目生效", lambda: all(((acc.st["packages"].get("entry_state") or {}).get(p) or {}).get("role")
                                       == "active" for p in acc_mod.PIPES) and acc.sendable(), timeout=300)
    bid, ask = acc.quote()
    acc.issue(acc_mod.B, acc.tranche_legs(ask, 30))
    acc.wait("兩段開出", lambda: len(acc.orders(acc_mod.B)) == 2 and acc.idle(), timeout=120)
    assert acc.cleanup(), "\n".join(lines)
    assert not [o for o in world.broker.orders.values() if o["magic"] in acc_mod.MAGICS.values()]
    assert all(world.pm.state["retiring"][p]["done"] for p in acc_mod.PIPES)


def test_workstation_drill_modules_import_without_fcntl():
    import subprocess
    import sys
    code = ("import sys; sys.modules['fcntl'] = None; sys.modules['termios'] = None; "
            "import fx.edge.drill_status, fx.live.drill, fx.edge.package_manager, fx.live.risk_gate; print('ok')")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "src", capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


class InterruptedSimOps(SimOps):
    """SSH 中斷時，模擬工作站、券商時鐘與網關仍照常運作。"""

    def __init__(self, world):
        super().__init__(world)
        self.outage = None
        self.read_attempts = {}
        self.restart_calls = []

    def disconnect(self, name, seconds, error):
        assert self.outage is None and name not in self.read_attempts
        self.outage = (name, seconds, error)
        self.read_attempts[name] = []

    def status(self, after_id=0, replay=False):
        if replay and "帳本重算" not in self.read_attempts:
            self.disconnect("帳本重算", 15, TimeoutError)
        if self.outage is not None:
            name, seconds, error = self.outage
            attempts = self.read_attempts[name]
            attempts.append(self.now())
            if attempts[-1] - attempts[0] < seconds:
                raise error(f"{name}時 SSH 中斷")
            self.outage = None
        result = super().status(after_id, replay)
        result["held"] = not self.w.running
        return result

    def hold(self):
        self.restart_calls.append("hold")
        assert self.restart_calls == ["hold"]
        super().hold()
        raise TimeoutError("hold 已執行，SSH 回覆遺失")

    def release(self):
        self.restart_calls.append("release")
        assert self.restart_calls == ["hold", "release"]
        super().release()
        raise OSError("release 已執行，SSH 回覆遺失")


def test_script_recovers_from_ssh_outages_and_lost_restart_replies(world):
    world.base_v1()
    ops = InterruptedSimOps(world)
    lines = []
    trade_waits = {"買入停損成交": OSError, "x0 觸及止盈平倉": TimeoutError}

    class InterruptedAcceptance(acc_mod.Acceptance):
        def wait_with_move(self, desc, *args, **kwargs):
            if desc in trade_waits:
                ops.disconnect(desc, 180, trade_waits[desc])
            return super().wait_with_move(desc, *args, **kwargs)

        def cleanup(self):
            ops.disconnect("清倉", 20, OSError)
            return super().cleanup()

    acc = InterruptedAcceptance(ops, world.desk, out=lines.append, expect_login=DEMO, tag="NET", outage_timeout=600)
    assert acc.run() == 0, "\n".join(lines)
    for name, seconds in {"買入停損成交": 180, "x0 觸及止盈平倉": 180, "清倉": 20, "帳本重算": 15}.items():
        attempts = ops.read_attempts[name]
        elapsed = int(attempts[-1] - attempts[0])
        assert len(attempts) >= 3 and elapsed >= seconds, name
        start = _iso_s(attempts[0]).replace("+00:00", "Z")
        end = _iso_s(attempts[-1]).replace("+00:00", "Z")
        assert any(start in line and "斷線" in line for line in lines), name
        assert any(end in line and "恢復" in line and f"{elapsed} 秒" in line for line in lines), name

    assert ops.restart_calls == ["hold", "release"] and world.running and world.pid == 4001
    a, b = (acc_mod.MAGICS[p] for p in acc_mod.PIPES)
    assert [o["magic"] for o in world.broker.sends if o["magic"] in (a, b)] == [a, b, b]
    assert not any(o["magic"] in (a, b) for o in world.broker.orders.values())
    assert world.desk.signed_versions() == [1, 2, 3] and world.pm.state["active_version"] == 3
    assert all(world.pm.state["retiring"][p]["done"] for p in acc_mod.PIPES)
    assert any("不一致 0 筆" in line for line in lines)


def test_script_cleanup_deadline_prints_recovery_command(world):
    world.base_v1()
    world.desk.drill_package([acc_mod.drill_entry(p) for p in acc_mod.PIPES], note="中斷後待收尾")
    ops = InterruptedSimOps(world)
    lines = []
    ops.disconnect("清倉", math.inf, OSError)
    acc = acc_mod.Acceptance(ops, world.desk, out=lines.append, outage_timeout=23)
    assert not acc.cleanup()
    attempts = ops.read_attempts["清倉"]
    assert len(attempts) >= 2 and ops.now() - attempts[0] == 23
    assert any("scripts/p5_edge_acceptance.py" in line and "--cleanup" in line for line in lines)
    assert world.desk.signed_versions() == [1, 2]

    # 恢復連線後，從另一個驗收進程執行提示的收尾，同一個包與帳本仍可退役、重算。
    cleanup = acc_mod.Acceptance(SimOps(world), world.desk, out=lines.append)
    assert cleanup.cleanup(), "\n".join(lines)
    assert world.pm.state["active_version"] == 3 and all(world.pm.state["retiring"][p]["done"] for p in acc_mod.PIPES)


def test_package_activation_and_order_delivery_are_serialized(world):
    import copy
    from concurrent.futures import ThreadPoolExecutor

    world.base_v1()
    before = world.pm.state
    update = copy.deepcopy(before)
    started = threading.Event()

    def publish():
        started.set()
        world.pm._save(update)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with world.host.lock:
            task = pool.submit(publish)
            assert started.wait(2)
            assert world.host.lock is world.pm.route_lock
            assert not task.done() and world.pm.state is before
        task.result(timeout=5)
        assert world.pm.state is update
