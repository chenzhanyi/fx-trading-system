"""E4 工作站下單網關（帳戶跟隨）：真 EdgeServer（127.0.0.1:0）+ 帳戶跟隨層 + 模擬下單 EA（2.04 host 守衛）+ 兩個模擬帳戶。

涵蓋：模擬帳戶照送；換到真倉未開啟不送；簽名開啟後送；撤銷；換回模擬帳戶續管；-8 舊帳號指令拒收後重發；
每帳號各一本帳；包 mode exec／paper；他人票據不動；執行器重啟重放不重複下單；券商規則缺 ⟹ 只停新增風險；
回傳總台（寄件匣 → edge pull → data/edge/<工作站>/gateway/）。
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pandas as pd
import pytest

from fx.bridge.receiver import BridgeConfig
from fx.data import config as data_config
from fx.edge.gateway_host import EVENT_KIND, SUMMARY_KIND, EdgeGateway
from fx.edge.outbox import Outbox, decode_body
from fx.edge.server import make_edge_server
from fx.live import drill
from fx.live.gateway import ACTIVE
from fx.live.sim_broker import Clock, SimBroker, SimLink, SimOrderEA, SimTerminal

TOKEN = "edge-gateway-token-0123456789"
DEMO, REAL = 52147990, 7000123
DEMO_SRV, REAL_SRV = "FXCM-USDDemo02", "FXCM-USDReal03"
MAGIC_A, MAGIC_B = 20263101, 20263102
WS = "windows-office"
SRC = Path(__file__).resolve().parents[1] / "src"


def write_rules(d: Path, server: str, mode="hedging"):
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{server}.json").write_text(json.dumps({"schema": "fx.broker_probe", "schema_version": 1,
                                                  "server": server, "mode": mode}), encoding="utf-8")


def entry(pipeline, magic, mode="exec", base_lots=0.01, role="active"):
    return {"strategy_id": drill.PIPELINES[pipeline], "pipeline": pipeline, "magic": magic, "sizing": "fixed",
            "base_lots": base_lots, "max_lots": None, "priority": 100, "max_drawdown_pct": None, "mode": mode,
            "symbol": "EURUSD", "timeframe": "M1", "role": role, "retired_done": False}


class FakePackages:
    """包管理器的三個介面（真的 PackageManager 另有測試）。"""

    def __init__(self, entries):
        self.entries = dict(entries)
        self.armed: set[int] = set()
        self.risk = None

    def routing_entries(self):
        return dict(self.entries)

    def risk_values(self):
        return self.risk

    def real_armed(self, login):
        return int(login) in self.armed


class Rig:
    def __init__(self, tmp: Path, *, modes=("exec", "exec"), rules=(DEMO_SRV, REAL_SRV), send=True):
        self.tmp = tmp
        self.clock = Clock()
        self.root = tmp / "edge"
        self.rules_dir = tmp / "rules"
        for srv in rules:
            write_rules(self.rules_dir, srv)
        self.routing_file = tmp / "live_routing.yaml"
        self.routing_file.write_text((data_config.ROOT / "config" / "live_routing.yaml").read_text(encoding="utf-8"),
                                     encoding="utf-8")
        self.packages = FakePackages({"drill-demo-a": entry("drill-demo-a", MAGIC_A, modes[0], base_lots=0.02),
                                      "drill-demo-b": entry("drill-demo-b", MAGIC_B, modes[1])})
        self.send = send
        self.outbox = Outbox(self.root / "outbox", writer=True, now=self.clock)
        self.demo = SimBroker(self.clock, login=DEMO, server=DEMO_SRV, trade_mode="demo")
        self.real = SimBroker(self.clock, login=REAL, server=REAL_SRV, trade_mode="real")
        self.real.next_ticket = 80000001
        self._start()
        for b in (self.demo, self.real):
            b.contract.update({s: float(sp["contract_size"]) for s, sp in self.host.parts["symbol_specs"].items()
                               if s in b.contract})
        self.terminal = SimTerminal(self.demo)
        self.link = SimLink(self.port, self.clock, TOKEN)
        self.ea = SimOrderEA(self.terminal, self.link, self.clock, guard="host")

    # ── 生命週期 ──
    def _start(self, port=0):
        self.host = EdgeGateway(self.root, self.outbox, self.packages, routing_file=self.routing_file,
                                rules_dir=self.rules_dir, send_enabled=self.send, workstation=WS, now=self.clock,
                                summary_every_s=60)
        bcfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
        self.srv = make_edge_server(bcfg, {"EURUSD": data_config.symbol("EURUSD")}, self.tmp / "live",
                                    self.tmp / "state" / "bridge.json", self.outbox, port=port, now=self.clock)
        self.srv.gateway = self.host
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.receiver.close()
        self.host.close()

    def restart(self):
        """執行器重啟：網關與 HTTP 服務重建（帳本重放），EA 不動。"""
        self.stop()
        self._start(port=self.port)

    def close(self):
        self.stop()
        self.outbox.close()

    def switch(self, broker):
        """用戶在 MT4 換登帳戶：終端換券商連線，EA 重新初始化（MT4 換帳號會重載 EA）。"""
        self.terminal.broker = broker
        self.ea = SimOrderEA(self.terminal, self.link, self.clock, guard="host")

    # ── 推進 ──
    def run(self, seconds=1):
        for _ in range(int(seconds)):
            self.demo.tick()
            self.real.tick()
            self.ea.on_timer()
            self.host.tick()
            self.clock.advance(1)

    def gw(self, login):
        return self.host.gateways[login]

    def wait_ready(self, login, max_s=60):
        for _ in range(0, max_s, 5):
            g = self.host.gateways.get(login)
            if g is not None and g.book is not None and g.ready_note() is None:
                return True
            self.run(5)
        return False

    def emit(self, step):
        now = pd.Timestamp(self.clock(), unit="s", tz="UTC")
        return drill.emit(self.root / "live_targets", step, ref_price=self.demo.symbols["EURUSD"]["bid"], now=now)

    def settle(self, login, max_s=90):
        self.run(2)
        for _ in range(max_s):
            g = self.gw(login)
            busy = any(c["state"] in ACTIVE for c in g.commands.values())
            if not busy and self.ea.unacked == []:
                st = g.status()
                if all(s["converged"] is not False for s in st["strategies"].values()):
                    self.run(2)
                    return True
            self.run(1)
        return False

    def mine(self, broker, magic):
        return [o for o in broker.orders.values() if o["magic"] == magic]

    def records(self, kind):
        return [r for r in self.outbox.read(1, 1000000) if r["kind"] == kind]

    def bodies(self, kind):
        return [json.loads(decode_body(r)) for r in self.records(kind)]


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()


# ── 模擬帳戶照送、每條指令帶 acct ─────────────────────
def test_demo_exec_sends_with_acct_and_per_account_ledger(rig):
    seen = []
    orig = SimOrderEA.execute

    def spy(self, cmd):
        seen.append(dict(cmd))
        return orig(self, cmd)
    SimOrderEA.execute = spy
    try:
        assert rig.wait_ready(DEMO)
        rig.emit(0)
        assert rig.settle(DEMO)
    finally:
        SimOrderEA.execute = orig
    mine = rig.mine(rig.demo, MAGIC_A)
    assert len(mine) == 1 and mine[0]["lots"] == 0.02 and mine[0]["comment"].startswith("fx2:")
    assert seen and all(c["acct"] == DEMO for c in seen)
    assert (rig.root / "gateway" / str(DEMO) / "journal.sqlite").exists()
    assert not (rig.root / "gateway" / str(REAL)).exists()
    s = rig.host.account_summary(DEMO)
    assert s["trade_mode"] == "demo" and s["current"] and s["send_state"] == "sending"
    assert [p["strategy"] for p in s["positions"]] == ["drill_demo_a:v1"]


def test_paper_entry_never_sends(tmp_path):
    r = Rig(tmp_path, modes=("paper", "paper"))
    try:
        assert r.wait_ready(DEMO)
        r.emit(0)
        r.run(20)
        assert r.demo.sends == [] and r.demo.orders == {}
        g = r.gw(DEMO)
        assert list(g.journal.events(kind="paper_fill")) and not list(g.journal.events(kind="command"))
    finally:
        r.close()


def test_send_switch_off_computes_but_never_sends(tmp_path):
    r = Rig(tmp_path, send=False)
    try:
        assert r.wait_ready(DEMO)
        r.emit(0)
        r.run(20)
        assert r.demo.sends == []
        assert r.host.account_summary(DEMO)["send_state"] == "disabled"
        assert any(e["data"]["dry"] for e in r.gw(DEMO).journal.events(kind="plan"))
    finally:
        r.close()


# ── 換帳號：真倉未開啟不送、開啟後送、撤銷、換回模擬續管 ──────
def test_demo_real_arm_disarm_and_back_to_demo(rig):
    assert rig.wait_ready(DEMO)
    rig.emit(0)
    assert rig.settle(DEMO)
    demo_ticket = rig.mine(rig.demo, MAGIC_A)[0]["ticket"]
    demo_cmds = len(rig.gw(DEMO).commands)

    rig.switch(rig.real)                              # 用戶把 MT4 換登到真倉
    assert rig.wait_ready(REAL)
    rig.emit(7)                                       # b 要開空
    rig.run(30)
    assert rig.real.sends == [] and rig.real.orders == {}
    real_gw = rig.gw(REAL)
    assert not list(real_gw.journal.events(kind="command"))
    assert any(e["data"]["dry"] for e in real_gw.journal.events(kind="plan"))
    s = rig.host.account_summary(REAL)
    assert s["trade_mode"] == "real" and s["send_state"] == "real_unarmed" and s["send_label"] == "真倉未開啟"
    assert any("真倉未開啟" in w for w in rig.host.warnings())
    assert rig.host.current == REAL and not rig.host.account_summary(DEMO)["current"]
    assert len(rig.gw(DEMO).commands) == demo_cmds    # 舊帳號的帳不動
    assert [e["data"]["to"] for e in real_gw.journal.events(kind="account_switch")] == [REAL]
    assert [e["data"]["to"] for e in rig.gw(DEMO).journal.events(kind="account_left")] == [REAL]

    rig.packages.armed.add(REAL)                      # 總台簽名開啟（包管理器記下；另有測試）
    rig.run(10)
    assert rig.real.sends == [] and not rig.real.orders
    assert all("尚未綁定" in v["entry_hold"] for v in rig.host.account_summary(REAL)["strategies"].values())
    for e in rig.packages.entries.values():
        e["account_binding"] = {"server": REAL_SRV, "logins": [REAL]}
    rig.host.tick()
    assert rig.wait_ready(REAL)
    assert rig.settle(REAL)
    real_gw = rig.gw(REAL)
    assert len(rig.mine(rig.real, MAGIC_A)) == 1 and len(rig.mine(rig.real, MAGIC_B)) == 1
    assert all(c.get("acct", REAL) == REAL for c in rig.gw(REAL).commands.values())
    assert list(real_gw.journal.events(kind="real_arm_state"))[-1]["data"]["armed"] is True

    rig.packages.armed.discard(REAL)                  # 撤銷：之後一律不送（減倉也不送，券商端止損照常）
    rig.run(3)
    n = len(rig.real.sends)
    rig.emit(8)                                       # 全平
    rig.run(30)
    assert len(rig.real.sends) == n and len(rig.mine(rig.real, MAGIC_A)) == 1
    assert rig.host.account_summary(REAL)["send_state"] == "real_unarmed"

    rig.switch(rig.demo)                              # 換回模擬：照帳本對賬續管，跟最新目標（全平）
    assert rig.wait_ready(DEMO)
    assert rig.settle(DEMO)
    assert rig.mine(rig.demo, MAGIC_A) == [] and demo_ticket not in rig.demo.orders
    assert rig.gw(DEMO).frozen == {}
    opens = [c for c in rig.gw(DEMO).commands.values() if c["action"] == "open"]
    assert len(opens) == 1                            # 沒有重開
    assert len(rig.mine(rig.real, MAGIC_A)) == 1      # 真倉的倉位留在真倉，不動


def test_stale_acct_command_rejected_minus8_then_reissued_after_switch_back(rig):
    assert rig.wait_ready(DEMO)
    rig.emit(0)
    cmd = None
    for _ in range(10):                                # 等網關排出指令，EA 自己取（不經 on_timer）
        rig.host.tick()
        if any(c["state"] == "queued" for c in rig.gw(DEMO).commands.values()):
            break
        rig.clock.advance(1)
    st, resp = rig.ea._post("commands", {**rig.ea.envelope(), "max": 1})
    assert st == 200 and len(resp["commands"]) == 1
    cmd = resp["commands"][0]
    assert cmd["acct"] == DEMO
    rig.terminal.broker = rig.real                     # 取到指令後、執行前換了帳號（EA 尚未重載）
    r = rig.ea.execute(cmd)
    assert (r["status"], r["err"]) == ("rejected", -8)
    rig.ea.unacked.append(r)
    rig.ea.flush_results()                             # 用真倉的信封回報舊帳號的指令 ⟹ 按 cid 回到模擬帳戶那本帳
    assert rig.ea.unacked == []
    c = rig.gw(DEMO).commands[cmd["cid"]]
    assert c["state"] == "cancelled" and c["result"]["err"] == -8
    assert rig.real.sends == [] and rig.demo.sends == []
    rig.switch(rig.real)
    rig.run(10)
    rig.switch(rig.demo)
    assert rig.wait_ready(DEMO)
    assert rig.settle(DEMO)
    assert len(rig.demo.sends) == 1 and len(rig.mine(rig.demo, MAGIC_A)) == 1
    assert rig.gw(DEMO).frozen == {}


# ── 他人票據、券商規則、重啟 ─────────────────────────
def test_foreign_tickets_never_touched_or_counted(rig):
    t1 = rig.demo.manual_order("EURUSD", 1, 0.05, 777, comment="TrendJudgeEA3")
    t0 = rig.demo.manual_order("EURUSD", 0, 0.03, 0)
    assert rig.wait_ready(DEMO)
    rig.emit(0)
    assert rig.settle(DEMO)
    rig.emit(8)
    assert rig.settle(DEMO)
    assert t1 in rig.demo.orders and t0 in rig.demo.orders
    assert all(c["ticket"] not in (t0, t1) for c in rig.gw(DEMO).commands.values())
    s = rig.host.account_summary(DEMO)
    assert s["foreign_tickets"] == 2 and s["positions"] == []
    assert {o["ticket"] for o in rig.gw(DEMO).orphans} == {t0, t1}


def test_missing_broker_rules_blocks_new_risk_only(tmp_path):
    r = Rig(tmp_path)
    try:
        assert r.wait_ready(DEMO)
        r.emit(0)
        assert r.settle(DEMO)
        (r.rules_dir / f"{DEMO_SRV}.json").unlink()
        r.run(2)
        assert r.gw(DEMO).rules_block() and any("券商規則" in w for w in r.host.warnings())
        r.emit(1)                                      # 加倉 = 新增風險 ⟹ 不送
        r.run(20)
        assert len(r.mine(r.demo, MAGIC_A)) == 1
        r.emit(8)                                      # 全平 = 減倉 ⟹ 照送
        assert r.settle(DEMO)
        assert r.mine(r.demo, MAGIC_A) == []
    finally:
        r.close()


def test_executor_restart_replays_ledger_without_duplicate_orders(rig):
    assert rig.wait_ready(DEMO)
    rig.emit(0)
    for _ in range(15):                                # 指令送到 EA 前後重啟
        rig.run(1)
        if any(c["state"] in ("sent", "done") for c in rig.gw(DEMO).commands.values()):
            break
    rig.restart()
    assert rig.wait_ready(DEMO)
    assert rig.settle(DEMO)
    rig.restart()
    rig.run(30)
    assert len(rig.demo.sends) == 1 and len(rig.mine(rig.demo, MAGIC_A)) == 1
    assert rig.gw(DEMO).frozen == {}


def test_known_accounts_reload_after_restart(rig):
    assert rig.wait_ready(DEMO)
    rig.switch(rig.real)
    assert rig.wait_ready(REAL)
    rig.restart()
    assert set(rig.host.gateways) == {DEMO, REAL} and rig.host.current == REAL
    assert json.loads((rig.root / "gateway" / str(REAL) / "account.json").read_text())["trade_mode"] == "real"


def test_routing_change_rebuilds_gateways_from_ledger(rig):
    assert rig.wait_ready(DEMO)
    rig.emit(0)
    assert rig.settle(DEMO)
    old = rig.gw(DEMO)
    rig.packages.entries["drill-demo-b"] = entry("drill-demo-b", MAGIC_B, "paper")
    rig.run(1)
    new = rig.gw(DEMO)
    assert new is not old and new.cfg.strategies["drill-demo-b"].paper
    assert new.legs.get("drill_demo_a:v1")                       # 帳本重放：持倉仍認得
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert len(rig.demo.sends) == 1


# ── 回傳總台 ─────────────────────────────────────────
def test_outbox_events_and_summaries_reach_mac_pull(rig, tmp_path):
    assert rig.wait_ready(DEMO)
    rig.emit(0)
    assert rig.settle(DEMO)
    rig.switch(rig.real)
    assert rig.wait_ready(REAL)
    rig.run(3)
    evs = rig.bodies(EVENT_KIND)
    assert {e["login"] for e in evs} == {DEMO, REAL}
    kinds = {e["kind"] for e in evs}
    assert {"command", "result", "account_switch", "account_left", "gateway_start"} <= kinds
    assert not kinds & {"book", "deliver", "plan", "risk_decision"}
    ids = [(e["login"], e["id"]) for e in evs]
    assert len(ids) == len(set(ids))
    sums = rig.bodies(SUMMARY_KIND)
    assert sums[-1]["login"] == REAL and sums[-1]["current"] and sums[-1]["send_state"] == "real_unarmed"
    assert any(s["login"] == DEMO and not s["current"] for s in sums)
    assert "TOKEN" not in json.dumps(sums) and TOKEN not in json.dumps(sums)

    from fx.edge.pull import Puller
    p = Puller(WS, tmp_path / "mac", forward=lambda *a: (200, b"{}"), now=rig.clock)
    try:
        for rec in rig.outbox.read(1, 1000000):
            p.handle(rec)
        for rec in rig.outbox.read(1, 1000000)[-5:]:  # 重拉：不重複
            p.cursor["seq"] = rec["seq"] - 1
            p.cursor["h"] = rec["prev"]
            p.handle(rec)
    finally:
        p._lock.release()
    g = tmp_path / "mac" / WS / "gateway"
    lines = [json.loads(x) for x in (g / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == len(evs)
    latest = json.loads((g / "latest.json").read_text(encoding="utf-8"))
    assert latest["login"] == REAL and latest["trade_mode"] == "real"
    assert json.loads((g / "accounts" / f"{DEMO}.json").read_text(encoding="utf-8"))["trade_mode"] == "demo"


def test_v2_answers_503_when_gateway_absent(tmp_path):
    from test_edge_server import post
    ob = Outbox(tmp_path / "ob", writer=True)
    bcfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
    srv = make_edge_server(bcfg, {"EURUSD": data_config.symbol("EURUSD")}, tmp_path / "live",
                           tmp_path / "state.json", ob, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st, out, _ = post(srv.server_address[1], "/bridge/v2/book", {"proto": 2}, token=TOKEN)
        assert st == 503 and out["error"] == "本機下單尚未啟用"
    finally:
        srv.shutdown()
        srv.server_close()
        srv.receiver.close()
        ob.close()


def test_import_chain_has_no_fcntl():
    code = ("import sys; sys.modules['fcntl'] = None\n"
            "import fx.edge.gateway_host, fx.edge.runner\n"
            "print('ok')")
    env = {**os.environ, "PYTHONPATH": str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


# ── 包管理器：真倉開啟／撤銷控制單、路由條目、mode exec ─────────
def _arm(env, login, arm, issued, stem, ws=None):
    from fx.edge.package import build_arm_control
    env.push_ctl(build_arm_control(workstation=ws or env_ws(), login=login, arm=arm, issued_at=issued), stem)


def env_ws():
    from test_edge_package_manager import WS as PM_WS
    return PM_WS


def test_package_manager_arm_disarm_replay_and_routing_entries(tmp_path):
    from test_edge_package_manager import Env, go_v1
    env = Env(tmp_path)
    assert env.pm.real_armed(REAL) is False and env.pm.routing_entries() == {} and env.pm.risk_values() is None
    go_v1(env)
    ents = env.pm.routing_entries()
    assert set(ents) == {"pa"} and ents["pa"]["magic"] == 20270001 and ents["pa"]["role"] == "active"
    assert env.pm.risk_values() == {"per_trade_risk_pct": 1.0}

    _arm(env, REAL, True, "2024-07-10T10:06:10+00:00", "ctl-a1")
    env.run("10:06:20")
    assert env.events()[-1]["event"] == "real_armed" and env.pm.real_armed(REAL) and not env.pm.real_armed(DEMO)
    assert env.state()["real_arm"][str(REAL)]["armed"] is True
    _arm(env, REAL, False, "2024-07-10T10:06:30+00:00", "ctl-d1")
    env.run("10:06:40")
    assert env.events()[-1]["event"] == "real_disarmed" and not env.pm.real_armed(REAL)
    _arm(env, REAL, True, "2024-07-10T10:06:10+00:00", "ctl-a1-replay")      # 舊的開啟單重放：拒收
    env.run("10:06:50")
    ev = env.events()[-1]
    assert ev["event"] == "control_rejected" and any("重放" in r for r in ev["reasons"])
    assert not env.pm.real_armed(REAL)
    _arm(env, REAL, True, "2024-07-10T10:07:00+00:00", "ctl-other", ws="other-ws")
    env.run("10:07:10")
    assert env.events()[-1]["event"] == "control_rejected" and not env.pm.real_armed(REAL)
    # 偽造簽名
    from fx.edge.package import build_arm_control, encode_control
    inbox = env.root / "packages" / "inbox"
    c = build_arm_control(workstation=env_ws(), login=REAL, arm=True, issued_at="2024-07-10T10:08:00+00:00")
    (inbox / "ctl-forged.json").write_bytes(encode_control(c))
    (inbox / "ctl-forged.sig").write_bytes(b"\0" * 64)
    (inbox / "ctl-forged.ready").write_bytes(b"")
    env.run("10:08:10")
    assert env.events()[-1]["event"] == "control_rejected" and not env.pm.real_armed(REAL)
    # 重啟後照舊（state.json）
    assert env.manager().real_armed(REAL) is False
    _arm(env, REAL, True, "2024-07-10T10:09:00+00:00", "ctl-a2")
    env.run("10:09:10")
    assert env.manager().real_armed(REAL) is True


def test_old_state_without_real_arm_still_loads(tmp_path):
    from test_edge_package_manager import Env, go_v1
    env = Env(tmp_path)
    go_v1(env)
    st = env.state()
    st.pop("real_arm")
    (env.root / "packages" / "state.json").write_text(json.dumps(st), encoding="utf-8")
    pm = env.manager()
    assert pm.fatal is None and pm.real_armed(REAL) is False and set(pm.routing_entries()) == {"pa"}


def test_package_exec_mode_accepted_and_routes_live(tmp_path):
    from test_edge_package_manager import Env
    env = Env(tmp_path)
    env.tick("10:05")
    env.push(env.manifest(1, 0, [env.entry("pa", 20270001, mode="exec"), env.entry("pb", 20270002)]))
    env.run("10:05:30")
    env.run("10:06:00")
    assert env.state()["active_version"] == 1
    ents = env.pm.routing_entries()
    assert ents["pa"]["mode"] == "exec" and ents["pb"]["mode"] == "paper"
    rf = tmp_path / "routing_full.yaml"
    rf.write_text((data_config.ROOT / "config" / "live_routing.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    host = EdgeGateway(env.root, env.outbox, env.pm, routing_file=rf, rules_dir=tmp_path / "rules",
                       send_enabled=False, workstation=WS, now=lambda: env.clock[0])
    try:
        s = host.summary()["strategies"]
        assert s["pa"]["mode"] == "exec" and s["pb"]["mode"] == "paper" and s["pa"]["magic"] == 20270001
        assert host._risk.per_trade_risk_pct == 1.0
    finally:
        host.close()


def test_manifest_modes_and_arm_control_validation():
    from fx.edge import ed25519
    from fx.edge.package import (PackageError, build_arm_control, encode_control, sign_control, validate_control,
                                 verify_control)
    c = build_arm_control(workstation=WS, login=REAL, arm=True, issued_at="2026-12-15T01:00:00+00:00")
    assert c == {"schema": "fx.package_control", "v": 1, "workstation": WS, "action": "arm_real", "login": REAL,
                 "issued_at": "2026-12-15T01:00:00+00:00"}
    sk, pkey = ed25519.generate_keypair()
    data, sig = encode_control(c), sign_control(sk, c)
    assert verify_control(pkey, data, sig) == c
    with pytest.raises(PackageError, match="簽名不符"):
        verify_control(pkey, data.replace(str(REAL).encode(), str(REAL + 1).encode()), sig)
    for bad in ({**c, "login": 0}, {**c, "login": True}, {**c, "from": 1}, {**c, "issued_at": "2026-12-15"}):
        with pytest.raises(PackageError):
            validate_control(bad)
    assert build_arm_control(workstation=WS, login=REAL, arm=False)["action"] == "disarm_real"


# ── 設定與執行器 ─────────────────────────────────────
def test_settings_gateway_section(tmp_path):
    from fx.edge.settings import EdgeConfig, EdgeConfigError
    base = {"edge": {"packages": {"enabled": True}}}
    c = EdgeConfig.from_settings(base, tmp_path)
    assert (c.gateway_enabled, c.gateway_send_enabled, c.gateway_every_s) == (False, False, 1.0)
    c = EdgeConfig.from_settings({"edge": {"packages": {"enabled": True},
                                           "gateway": {"enabled": True, "send_enabled": True, "every_s": 0.5}}},
                                 tmp_path)
    assert (c.gateway_enabled, c.gateway_send_enabled, c.gateway_every_s) == (True, True, 0.5)
    assert c.gateway_dir == c.root / "gateway"
    for bad in ({"gateway": {"enabled": "yes"}, "packages": {"enabled": True}},
                {"gateway": {"enabled": True}},                                  # 沒開包管理器
                {"gateway": {"enabled": True, "bogus": 1}, "packages": {"enabled": True}},
                {"gateway": {"every_s": 0}, "packages": {"enabled": True}}):
        with pytest.raises(EdgeConfigError):
            EdgeConfig.from_settings({"edge": bad}, tmp_path)


def test_runner_routes_v2_to_gateway_and_reports_status(tmp_path, monkeypatch):
    import time
    from fx.edge.runner import run
    from fx.edge.settings import EdgeConfig
    from test_edge_server import post
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "live_routing.yaml").write_text(
        (data_config.ROOT / "config" / "live_routing.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.05, periodic_every_s=0.1,
                      packages_enabled=True, packages_every_s=0.05, workstation=WS, gateway_enabled=True,
                      gateway_every_s=0.05)
    stop, ready, rc = threading.Event(), {}, {}
    t = threading.Thread(target=lambda: rc.setdefault("rc", run(
        ecfg, {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}},
        symbols={s: data_config.symbol(s) for s in ("EURUSD", "XAUUSD")},
        project_root=tmp_path, stop=stop, on_ready=lambda e, s: ready.update(mt4=e.server_address[1]))), daemon=True)
    t.start()
    try:
        deadline = time.time() + 15
        while "mt4" not in ready and time.time() < deadline:
            time.sleep(0.02)
        clock = Clock(time.time())
        broker = SimBroker(clock, login=DEMO, server=DEMO_SRV, trade_mode="demo")
        ea = SimOrderEA(SimTerminal(broker), SimLink(ready["mt4"], clock, TOKEN), clock, guard="host")
        assert ea.send_book("init") == 200
        st, out, _ = post(ready["mt4"], "/bridge/v2/commands", {**ea.envelope(), "max": 1}, token=TOKEN)
        assert st == 200 and out == {"ok": True, "commands": []}
        d = {}
        while time.time() < deadline:
            try:
                d = json.loads(ecfg.status_file.read_text())
            except (OSError, ValueError):
                d = {}
            if (d.get("gateway") or {}).get("current") == DEMO:
                break
            time.sleep(0.05)
        g = d["gateway"]
        assert g["enabled"] and g["send_enabled"] is False and g["accounts"][str(DEMO)]["trade_mode"] == "demo"
        assert g["accounts"][str(DEMO)]["send_state"] in ("disabled", "no_book")
        assert (ecfg.root / "gateway" / str(DEMO) / "journal.sqlite").exists()
        assert TOKEN not in ecfg.status_file.read_text()
    finally:
        stop.set()
        t.join(15)
    assert rc.get("rc") == 0


def test_manager_snapshot_gateway_attention(tmp_path):
    from fx.operations.manager_snapshot import gateway_alert_texts
    g = tmp_path / WS / "gateway"
    g.mkdir(parents=True)
    assert gateway_alert_texts(tmp_path) == []
    (g / "latest.json").write_text(json.dumps({"login": REAL, "send_state": "real_unarmed", "exec_strategies": 1,
                                               "rules": {"mode": None, "note": "尚無券商規則探測結果"},
                                               "risk": {"halted": {"at": 1}}}), encoding="utf-8")
    texts = gateway_alert_texts(tmp_path)
    assert len(texts) == 3 and "真倉未開啟" in texts[0] and "券商規則" in texts[1] and "全停" in texts[2]
    (g / "latest.json").write_text(json.dumps({"login": DEMO, "send_state": "sending", "exec_strategies": 1,
                                               "rules": {"mode": "hedging"}, "risk": {}}), encoding="utf-8")
    assert gateway_alert_texts(tmp_path) == []
