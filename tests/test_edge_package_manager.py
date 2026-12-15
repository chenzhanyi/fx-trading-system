"""E3 工作站包管理器：收件匣核驗、生效、交接三條、退回、目標單（本機＋寄件匣）、崩潰與重啟、執行器開關。

真 Journal 小管道（M1 判定，2024-07-10 10:00 起的合成行情），臨時 edge root；金鑰在測試裡產生。
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

from fx.backtest import CostModel, Sizing
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.edge import ed25519
from fx.edge import package_manager as pm_mod
from fx.edge.outbox import Outbox, OutboxError, decode_body
from fx.edge.package import build_control, build_manifest, encode_control, encode_manifest, sign_control, \
    sign_manifest
from fx.edge.package_gate import derive_gated
from fx.edge.package_manager import PackageManager
from fx.edge.settings import EdgeConfig, EdgeConfigError
from fx.live.recorder import decision_bars
from fx.live.target_book import decode_book, intent_sha256
from fx.shadow.runner import Pipeline, register
from fx.stratgen.freeze import deps_sha256
from fx.stratgen.sheet import file_sha256, sheet_sha256

from test_bt_fills import m1

WS = "windows-office"
SPEC = config.symbol("EURUSD")
START = pd.Timestamp("2024-07-10T10:02:00Z")
APPROVAL = {"kind": "special", "by": "user", "at": "2024-07-10T09:00:00+00:00", "note": "E3 測試"}
RISK = {"per_trade_risk_pct": 1.0}
SRC = Path(__file__).resolve().parents[1] / "src"

ALPHA = """from fx.backtest import Open, Close, PlaceOrder
DEFAULTS = {}
class Strategy:
    def on_bar(self, ctx):
        hm = ctx.now.strftime("%H:%M")
        if hm == "10:03":
            return Open("long", stop=1.09)
        if hm == "10:08":
            return Close("flat")
        if hm == "10:10":
            return Open("short", stop=1.11)
        if hm == "10:24" and ctx.position is None and ctx.order is None:
            return PlaceOrder("limit", "short", price=1.12, stop=1.13)
"""
BETA = """from fx.backtest import Open, Close
DEFAULTS = {}
class Strategy:
    def on_bar(self, ctx):
        hm = ctx.now.strftime("%H:%M")
        if hm == "10:03":
            return Open("long", stop=1.09)
        if hm == "10:15":
            return Close("flat")
        if hm == "10:17":
            return Open("long", stop=1.09)
"""


def T(hm: str) -> float:
    return pd.Timestamp(f"2024-07-10T{hm}{':00' if hm.count(':') == 1 else ''}Z").timestamp()


def U(hm: str) -> str:
    return pd.Timestamp(f"2024-07-10T{hm}:00Z").isoformat()


def make_strategy(tmp: Path, name: str, body: str) -> Path:
    d = tmp / name
    d.mkdir()
    sheet = d / "規則單.md"
    sheet.write_text("# fixture\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | EURUSD |\n| 判定週期 | M1 |\n")
    code = d / "strategy.py"
    code.write_text(body)
    (d / "凍結.json").write_text(json.dumps({"current": {
        "version": 1, "frozen_at": "2024-07-10T09:59:00Z",
        "sheet_sha256": sheet_sha256(sheet), "code_sha256": file_sha256(code)}}))
    return d


def stream(n=40):
    data = m1(n=n, start="2024-07-10T10:00:00", over={22: (1.1, 1.111, 1.1, 1.1)})   # 10:22 打到空單止損 1.11
    return data.rename(columns={"volume": "ticks"}).assign(backfill=False,
                                                           recv_time=data["time"] + pd.Timedelta(minutes=1))


class Env:
    def __init__(self, tmp: Path):
        self.tmp = Path(tmp)
        self.root = self.tmp / "edge"
        self.live = LiveStore(self.tmp / "live")
        self.live.write("sim", "EURUSD", stream())
        self.journals = {}
        for name, code, body in (("pa", "pm_alpha", ALPHA), ("pb", "pm_beta", BETA)):
            self.journals[name] = register(self.root / "shadow", name, make_strategy(self.tmp, code, body), "sim",
                                           symbols={"EURUSD": SPEC}, cost=CostModel(),
                                           sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                                           warmup_days=1, now=START, simulated=True)
        self.pipes = {}
        self.secret, public = ed25519.generate_keypair()
        (self.root / "secret").mkdir(parents=True)
        (self.root / "secret" / "package_ed25519.pub").write_text(public.hex() + "\n")
        self.routing = self.tmp / "live_routing.yaml"
        self.routing.write_text("probe:\n  symbol: EURUSD\n  magics: [20269901, 20269902]\n")
        self.outbox = Outbox(self.root / "outbox", writer=True)
        self.clock = [T("10:05:30")]
        self.pm = self.manager()

    def manager(self, **kw) -> PackageManager:
        return PackageManager(self.root, self.outbox, workstation=WS, now=lambda: self.clock[0],
                              routing_file=self.routing, **kw)

    # 影子
    def tick(self, hm, *names):
        for n in names or tuple(self.journals):
            if n not in self.pipes:
                self.pipes[n] = Pipeline(self.journals[n], self.live)
            self.pipes[n].tick(now=f"2024-07-10T{hm}:00Z")

    def status(self, n):
        return self.journals[n].info()[1]

    # 包
    def entry(self, name, magic, **over):
        cfg, _ = self.journals[name].info()
        e = {"strategy_id": f"{cfg['strategy']}:v{cfg['version']}", "strategy": cfg["strategy"],
             "version": cfg["version"], "pipeline": name, "code_sha256": cfg["code_sha256"],
             "sheet_sha256": cfg["sheet_sha256"], "symbol": "EURUSD", "timeframe": "M1", "magic": magic,
             "sizing": "fixed", "base_lots": 0.01, "max_lots": None, "priority": 100, "max_drawdown_pct": None,
             "mode": "paper", "eligibility": {"frozen": True, "passed": False, "shadow": True, "symbol": True},
             "special": "E3 測試"}
        e.update(over)
        return e

    def manifest(self, version, prev, entries, retiring=(), **over):
        kw = dict(workstation=WS, account="real03", version=version, prev_version=prev,
                  engine_deps_sha256=deps_sha256()["combined"], approval=APPROVAL, risk=RISK, entries=entries,
                  retiring=list(retiring), created_at="2024-07-10T09:00:00+00:00")
        kw.update(over)
        return build_manifest(**kw)

    def retiring(self, name, magic, since):
        cfg, _ = self.journals[name].info()
        return {"strategy_id": f"{cfg['strategy']}:v{cfg['version']}", "pipeline": name, "magic": magic,
                "since_version": since}

    def push(self, m, *, tamper=False, stem=None):
        data = encode_manifest(m)
        sig = sign_manifest(self.secret, m)
        if tamper:
            data = data.replace(b'"priority":100', b'"priority":101')
        stem = stem or f"pkg-{m['version']}"
        inbox = self.root / "packages" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"{stem}.sig").write_bytes(sig)
        (inbox / f"{stem}.json").write_bytes(data)
        (inbox / f"{stem}.ready").write_bytes(b"")

    def push_ctl(self, c, stem):
        inbox = self.root / "packages" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"{stem}.sig").write_bytes(sign_control(self.secret, c))
        (inbox / f"{stem}.json").write_bytes(encode_control(c))
        (inbox / f"{stem}.ready").write_bytes(b"")

    def run(self, hm=None, pm=None):
        if hm is not None:
            self.clock[0] = T(hm)
        return (pm or self.pm).run_once()

    # 觀察
    def records(self, kind):
        return [r for r in self.outbox.read(1, 100000) if r["kind"] == kind]

    def events(self):
        return [json.loads(decode_body(r)) for r in self.records(pm_mod.EVENT_KIND)]

    def names(self):
        return [e["event"] for e in self.events()]

    def books(self, name):
        p = self.root / "live_targets" / name / "targets.jsonl"
        if not p.exists():
            return []
        return [decode_book(line) for line in p.read_text(encoding="utf-8").splitlines()]

    def state(self):
        return json.loads((self.root / "packages" / "state.json").read_text(encoding="utf-8"))

    def inbox_files(self):
        d = self.root / "packages" / "inbox"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []


def go_v1(env):
    env.tick("10:05")
    env.push(env.manifest(1, 0, [env.entry("pa", 20270001)]))
    env.run("10:05:30")
    env.run("10:06:00")
    assert env.state()["active_version"] == 1


# ── 全流程 ──────────────────────────────────────────────
def test_first_package_staged_effective_active_and_targets(tmp_path):
    env = Env(tmp_path)
    env.tick("10:05")
    env.push(env.manifest(1, 0, [env.entry("pa", 20270001)]))
    s = env.run("10:05:30")
    assert env.names() == ["received", "staged"]
    st = env.state()
    assert st["active_version"] == 0 and st["staged"]["version"] == 1
    assert st["staged"]["entries"]["pa"]["effective_at"] == U("10:06")       # M1 的下一根收盤
    assert st["seen_versions"] == [1] and s["staged"]["entries"]["pa"]["effective"] is False
    assert env.inbox_files() == [] and len(list((env.root / "packages" / "processed").iterdir())) == 3
    assert (env.root / "packages" / "store" / "pkg-1.json").exists()
    staged_ev = env.events()[-1]
    assert staged_ev["detail"]["entries"]["pa"]["change"] == "added" and staged_ev["version"] == 1
    assert env.records(pm_mod.EVENT_KIND)[-1]["path"] == "1"
    env.run("10:05:50")
    assert env.names() == ["received", "staged"] and env.books("pa") == []    # 還沒生效：不產出

    env.run("10:06:00")
    assert env.names() == ["received", "staged", "entry_effective", "active"]
    st = env.state()
    assert st["active_version"] == 1 and st["staged"] is None
    assert st["entry_state"]["pa"] == {"role": "active", "active_since": U("10:06"), "retire_at": None}
    books = env.books("pa")
    assert len(books) == 1 and books[0]["seq"] == 1
    assert env.status("pa")["execution"]["position"] is not None          # 影子有 10:03 決策的多單
    assert books[0]["positions"] == [] and books[0]["pending"] == []      # 生效前的決策不跟
    recs = env.records(pm_mod.TARGET_KIND)
    assert [r["path"] for r in recs] == ["pa"]
    assert decode_body(recs[0]).decode() == (env.root / "live_targets" / "pa" / "targets.jsonl").read_text().strip()
    ev = env.events()
    assert all(e["workstation"] == WS and e["v"] == 1 for e in ev)
    assert ev[-1]["version"] == 1 and ev[-1]["package_sha256"] == st["active_package_sha256"]
    assert json.loads((env.root / "packages" / "active.json").read_text())["active_version"] == 1

    env.tick("10:12")                                                     # 10:08 平多、10:10 開空
    s = env.run("10:12:10")
    books = env.books("pa")
    assert books[-1]["seq"] == 2 and [(p["leg_id"], p["side"]) for p in books[-1]["positions"]] == [("t2", "short")]
    assert s["entries"]["pa"]["last_seq"] == 2 and s["entries"]["pa"]["sent_seq"] == 2
    assert len(env.records(pm_mod.TARGET_KIND)) == 2
    env.run("10:12:20")                                                   # 帳本沒變：不重記
    assert len(env.books("pa")) == 2


def go_v3(env):
    """v1 [pa] → v2 [pa, pb] → v3 [pb]（pa 退役），中途斷言交接。"""
    go_v1(env)
    env.tick("10:12")
    env.run("10:12:10")
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20270002)]))
    env.run("10:12:30")
    staged = env.state()["staged"]
    assert {p: e["change"] for p, e in staged["entries"].items()} == {"pa": "kept", "pb": "added"}
    env.run("10:13:00")
    st = env.state()
    assert st["active_version"] == 2
    assert st["entry_state"]["pa"]["active_since"] == U("10:06")          # 保留：沿用
    assert st["entry_state"]["pb"]["active_since"] == U("10:13")          # 新增：生效時刻
    pb = env.books("pb")
    assert len(pb) == 1 and pb[0]["positions"] == []
    assert env.status("pb")["execution"]["position"]["signal_time"].startswith("2024-07-10T10:03")  # 影子有舊倉，不跟
    env.tick("10:18")                                                     # beta 10:15 平、10:17 新開多
    env.run("10:18:05")
    pb = env.books("pb")
    assert [(p["leg_id"], p["side"]) for p in pb[-1]["positions"]] == [("t2", "long")]   # 只認生效後的新決策
    assert all(leg["leg_id"] != "t1" for b in pb for leg in b["positions"])
    env.push(env.manifest(3, 2, [env.entry("pb", 20270002)], [env.retiring("pa", 20270001, 3)]))
    env.run("10:18:30")
    assert {p: e["change"] for p, e in env.state()["staged"]["entries"].items()} == {"pa": "removed", "pb": "kept"}
    env.run("10:19:00")
    st = env.state()
    assert st["active_version"] == 3
    assert st["entry_state"]["pa"] == {"role": "retiring", "active_since": U("10:06"), "retire_at": U("10:19")}
    assert st["retiring"]["pa"]["done"] is False


def test_v2_add_and_v3_retire_until_exit(tmp_path):
    env = Env(tmp_path)
    go_v3(env)
    env.tick("10:21")
    env.run("10:21:05")
    pa = env.books("pa")
    assert pa[-1]["as_of_bar"] >= U("10:19")
    assert [(p["leg_id"], p["side"]) for p in pa[-1]["positions"]] == [("t2", "short")]   # 退役：生效前的倉照管
    assert "retired_done" not in env.names()
    env.tick("10:26")                                                     # 10:22 止損出場、10:24 掛限價單
    env.run("10:26:05")
    snap = env.status("pa")["execution"]
    assert snap["position"] is None and (snap["order"] is not None or snap["pending"] is not None)
    last = env.books("pa")[-1]
    assert last["positions"] == [] and last["pending"] == []              # 掛單去掉
    ev = env.events()
    done = [e for e in ev if e["event"] == "retired_done"]
    assert len(done) == 1 and done[0]["pipeline"] == "pa" and done[0]["version"] == 3
    assert env.state()["retiring"]["pa"]["done"] is True
    n = len(env.books("pa"))
    env.tick("10:30")
    s = env.run("10:30:05")
    assert len(env.books("pa")) == n                                      # done 之後不再產出
    assert s["entries"]["pa"]["done"] is True and s["entries"]["pb"]["error"] is None
    assert len(env.books("pb")) >= 2


def test_rollback_control_rejected_then_accepted(tmp_path):
    env = Env(tmp_path)
    go_v3(env)
    env.push_ctl(build_control(workstation=WS, from_version=2, to_version=1,
                               issued_at="2024-07-10T10:19:00+00:00"), "ctl-bad")
    env.run("10:19:10")
    ev = env.events()[-1]
    assert ev["event"] == "control_rejected" and any("from=2" in r for r in ev["reasons"])
    assert env.state()["active_version"] == 3 and env.state()["staged"] is None
    env.push_ctl(build_control(workstation="other-ws", from_version=3, to_version=2,
                               issued_at="2024-07-10T10:19:00+00:00"), "ctl-other")
    env.run("10:19:15")
    assert env.events()[-1]["event"] == "control_rejected"

    env.push_ctl(build_control(workstation=WS, from_version=3, to_version=2,
                               issued_at="2024-07-10T10:19:00+00:00"), "ctl-r1")
    env.run("10:19:20")
    ev = env.events()[-1]
    assert ev["event"] == "rolled_back" and ev["version"] == 2 and ev["detail"]["from"] == 3
    st = env.state()
    assert st["staged"]["kind"] == "rollback"
    assert {p: e["change"] for p, e in st["staged"]["entries"].items()} == {"pa": "revived", "pb": "kept"}
    env.run("10:20:00")
    st = env.state()
    assert st["active_version"] == 2 and st["staged"] is None
    assert st["entry_state"]["pa"] == {"role": "active", "active_since": U("10:20"), "retire_at": None}
    assert "pa" not in st["retiring"] and st["active_retiring"] == []
    assert env.names()[-3:] == ["entry_effective", "entry_effective", "active"]
    n = len(env.books("pa"))
    env.tick("10:21")
    env.run("10:21:05")
    pa = env.books("pa")
    assert len(pa) == n + 1 and pa[-1]["seq"] == pa[-2]["seq"] + 1
    assert pa[-1]["positions"] == []                                      # 加回 = 新起算：生效前的舊倉不跟
    # 退回之後，總台的下一包以 v2 為 prev、版本號照舊遞增
    env.push(env.manifest(4, 2, [env.entry("pa", 20270001), env.entry("pb", 20270002)]))
    env.run("10:21:30")
    assert env.events()[-1]["event"] == "staged"


# ── 拒收 ────────────────────────────────────────────────
def test_four_key_package_then_five_key_package_and_rollback_to_the_four_key_one(tmp_path):
    """2026-12-16 前簽發的包（資格四條）照樣生效；新包寫五條（多 holdout）；退回舊包照常成立。"""
    from fx.edge import package as pk
    env = Env(tmp_path)
    go_v1(env)                                                            # v1：四條（env.entry 的舊格式）
    assert set(json.loads((env.root / "packages" / "store" / "pkg-1.json").read_text())["entries"][0]
               ["eligibility"]) == set(pk.LEGACY_ELIGIBILITY_KEYS)
    five = {**{k: True for k in pk.ELIGIBILITY_KEYS}, "holdout": False}
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001, eligibility=five),
                                 env.entry("pb", 20270002, eligibility=five)]))
    env.run("10:12:30")
    env.run("10:13:00")
    assert env.state()["active_version"] == 2
    env.push_ctl(build_control(workstation=WS, from_version=2, to_version=1,
                               issued_at="2024-07-10T10:13:10+00:00"), "ctl-back")
    env.run("10:13:20")
    ev = env.events()[-1]
    assert ev["event"] == "rolled_back" and ev["version"] == 1
    env.run("10:14:00")
    assert env.state()["active_version"] == 1 and env.state()["staged"] is None


@pytest.mark.parametrize("case,needle", [
    ("tamper", "簽名不符"),
    ("deps", "engine_deps_sha256"),
    ("prev", "prev_version"),
    ("old", "不大於本機已收過"),
    ("missing", "在本機不存在"),
    ("reserved", "保留的 magic"),
    ("workstation", "本機是"),
    ("filename", "檔名的版本"),
])
def test_rejections_keep_old_version(tmp_path, case, needle):
    env = Env(tmp_path)
    go_v1(env)
    before = env.state()
    good2 = [env.entry("pa", 20270001), env.entry("pb", 20270002)]
    if case == "tamper":
        env.push(env.manifest(2, 1, good2), tamper=True)
    elif case == "deps":
        env.push(env.manifest(2, 1, good2, engine_deps_sha256="e" * 64))
    elif case == "prev":
        env.push(env.manifest(3, 2, [env.entry("pa", 20270001)]))
    elif case == "old":
        env.push(env.manifest(1, 0, [env.entry("pa", 20270001)]))
    elif case == "missing":
        env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20270002, pipeline="nope")]))
    elif case == "reserved":
        env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20269901)]))
    elif case == "workstation":
        env.push(env.manifest(2, 1, good2, workstation="other-ws"))
    elif case == "filename":
        env.push(env.manifest(2, 1, good2), stem="pkg-5")
    env.run("10:06:30")
    ev = env.events()
    assert ev[-1]["event"] == "rejected" and ev[-2]["event"] == "received"
    assert any(needle in r for r in ev[-1]["reasons"]), ev[-1]["reasons"]
    st = env.state()
    assert st["active_version"] == 1 and st["staged"] is None and st["entry_state"] == before["entry_state"]
    assert st["seen_versions"] == [1] and env.inbox_files() == []
    assert sorted(p.name for p in (env.root / "packages" / "store").iterdir()) == ["pkg-1.json", "pkg-1.sig"]
    if case != "old":                                    # 被拒的版本沒記進 seen：修好後同一版本號可重送
        env.push(env.manifest(2, 1, good2))
        env.run("10:06:40")
        assert env.events()[-1]["event"] == "staged"


def test_package_while_staged_is_rejected_and_no_pubkey_disables(tmp_path):
    env = Env(tmp_path)
    env.tick("10:05")
    env.push(env.manifest(1, 0, [env.entry("pa", 20270001)]))
    env.run("10:05:30")
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20270002)]))
    env.run("10:05:40")
    ev = env.events()[-1]
    assert ev["event"] == "rejected" and any("正在生效中" in r for r in ev["reasons"])
    env.run("10:06:00")
    assert env.state()["active_version"] == 1

    (env.root / "secret" / "package_ed25519.pub").unlink()
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20270002)]))
    n = len(env.events())
    s = env.run("10:06:30")
    assert "公鑰" in s["error"] and len(env.events()) == n and "pkg-2.ready" in env.inbox_files()
    assert any("公鑰" in w for w in env.pm.warnings())


def test_routing_file_missing_rejects(tmp_path):
    env = Env(tmp_path)
    env.routing.unlink()
    env.tick("10:05")
    env.push(env.manifest(1, 0, [env.entry("pa", 20270001)]))
    env.run("10:05:30")
    ev = env.events()[-1]
    assert ev["event"] == "rejected" and any("live_routing.yaml" in r for r in ev["reasons"])


# ── 重啟與崩潰 ───────────────────────────────────────────
def test_restart_resumes_state_seq_and_resends(tmp_path, monkeypatch):
    env = Env(tmp_path)
    go_v1(env)
    env.tick("10:12")
    env.run("10:12:10")
    assert [b["seq"] for b in env.books("pa")] == [1, 2]

    pm2 = env.manager()                                                   # 重啟：從 state + store 重建
    assert pm2.fatal is None and pm2.summary()["active_version"] == 1
    path = env.root / "live_targets" / "pa" / "targets.jsonl"
    with open(path, "ab") as f:                                           # 寫到一半崩潰的半行
        f.write(b'{"schema":"fx.target_book","seq":3')
    env.tick("10:14")
    env.run("10:14:05", pm=pm2)
    assert [b["seq"] for b in env.books("pa")] == [1, 2, 3]               # 半行截掉、seq 接續

    # 寫了本機、沒寫寄件匣就崩潰 ⟹ 重啟補送，寄件匣裡每個 seq 恰好一份
    real = env.outbox.append

    def fail_targets(kind, *a, **k):
        if kind == pm_mod.TARGET_KIND:
            raise OutboxError("模擬寫失敗")
        return real(kind, *a, **k)
    monkeypatch.setattr(env.outbox, "append", fail_targets)
    env.tick("10:16")
    env.run("10:16:05", pm=pm2)
    assert env.books("pa")[-1]["seq"] == 4 and env.state()["targets_sent"]["pa"] == 3
    # 下一輪：開頭補送又失敗一次，接著新的一份寫成功 ⟹ 不可跳過 seq 4
    fails = [1]

    def fail_first(kind, *a, **k):
        if kind == pm_mod.TARGET_KIND and fails:
            fails.pop()
            raise OutboxError("模擬寫失敗")
        return real(kind, *a, **k)
    monkeypatch.setattr(env.outbox, "append", fail_first)
    env.tick("10:17")
    env.run("10:17:05", pm=pm2)
    assert env.books("pa")[-1]["seq"] == 5
    monkeypatch.setattr(env.outbox, "append", real)
    pm3 = env.manager()
    env.run("10:17:10", pm=pm3)
    seqs = [json.loads(decode_body(r))["seq"] for r in env.records(pm_mod.TARGET_KIND)]
    assert seqs == [1, 2, 3, 4, 5] and env.state()["targets_sent"]["pa"] == 5
    lines = [decode_body(r).decode() for r in env.records(pm_mod.TARGET_KIND)]
    assert lines == path.read_text().splitlines()                         # 寄件匣與本機逐份相同

    # 事件送不出去 ⟹ 留在 queue；下一輪補送
    def fail_events(kind, *a, **k):
        if kind == pm_mod.EVENT_KIND:
            raise OutboxError("模擬寫失敗")
        return real(kind, *a, **k)
    monkeypatch.setattr(env.outbox, "append", fail_events)
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20270002)]))
    n = len(env.events())
    env.run("10:17:20", pm=pm3)
    assert len(env.state()["queue"]) == 2 and len(env.events()) == n and env.state()["staged"]["version"] == 2
    monkeypatch.setattr(env.outbox, "append", real)
    env.run("10:17:25", pm=pm3)
    assert env.names()[n:] == ["received", "staged"] and env.state()["queue"] == []


def test_crash_while_moving_inbox_does_not_reprocess(tmp_path, monkeypatch):
    env = Env(tmp_path)
    go_v1(env)
    env.push(env.manifest(2, 1, [env.entry("pa", 20270001), env.entry("pb", 20270002)]))
    real = PackageManager._finish_move
    calls = []

    def crash_once(self, stem):
        if not calls:
            calls.append(stem)
            raise OSError("模擬搬檔時崩潰")
        return real(self, stem)
    monkeypatch.setattr(PackageManager, "_finish_move", crash_once)
    s = env.run("10:06:30")
    assert "模擬搬檔" in s["errors"]["steps"]["inbox"]
    assert "pkg-2" in env.state()["handled"] and "pkg-2.ready" in env.inbox_files()
    pm2 = env.manager()                                                   # 重啟
    env.run("10:06:40", pm=pm2)
    assert env.inbox_files() == [] and env.state()["handled"] == {}
    assert [e["event"] for e in env.events() if e["version"] == 2] == ["received", "staged"]   # 沒被當成重送
    env.run("10:07:00", pm=pm2)
    assert env.state()["active_version"] == 2


def test_corrupt_state_is_fatal_and_not_overwritten(tmp_path):
    env = Env(tmp_path)
    go_v1(env)
    path = env.root / "packages" / "state.json"
    path.write_text("{broken")
    pm2 = env.manager()
    s = env.run("10:07:00", pm=pm2)
    assert pm2.fatal and "state.json" in s["error"] and path.read_text() == "{broken"


# ── 總台重算 ────────────────────────────────────────────
def test_book_is_reproducible_from_ledger_and_entry_state(tmp_path):
    """同一份帳本＋事件裡的閘門狀態，用 package_gate.derive_gated 重算 ⟹ 與寫出的目標單相同（intent 相同）。"""
    env = Env(tmp_path)
    go_v3(env)
    env.tick("10:21")
    env.run("10:21:05")
    for name in ("pa", "pb"):
        book = env.books(name)[-1]
        es = [e for e in env.events() if e["event"] == "entry_effective" and e["pipeline"] == name][-1]
        es = es["detail"]["entry_state"]
        cfg, status = env.journals[name].info()
        with env.journals[name].connect() as db:
            times = [t for (t,) in db.execute("SELECT time FROM bars ORDER BY time")]
        market = pd.Series(pd.to_datetime(pd.Series(times, dtype="int64"), utc=True))
        as_of_bar, valid_until = decision_bars(market, cfg["timeframe"], cfg["start"],
                                               market.iloc[-1] + pd.Timedelta(minutes=1))
        again = derive_gated(status["execution"], cfg, es, seq=book["seq"], as_of_bar=as_of_bar,
                             valid_until=valid_until, recorded_at=book["recorded_at"],
                             shadow_as_of=status["as_of"])["book"]
        assert again["intent_sha256"] == book["intent_sha256"] == intent_sha256(book)
        assert again == book
        helper = pm_mod.derive_book(cfg, status, times, es, seq=book["seq"], recorded_at=book["recorded_at"])
        assert helper["book"] == book


# ── 設定、執行器、Windows ────────────────────────────────
def test_settings_packages_section(tmp_path):
    c = EdgeConfig.from_settings({"edge": {}}, tmp_path)
    assert (c.packages_enabled, c.packages_every_s, c.workstation) == (False, 5.0, None)
    c = EdgeConfig.from_settings({"edge": {"packages": {"enabled": True, "every_s": 2}, "workstation": WS}},
                                 tmp_path)
    assert (c.packages_enabled, c.packages_every_s, c.workstation) == (True, 2.0, WS)
    assert c.packages_inbox == c.root / "packages" / "inbox" and c.package_pubkey_file.name == "package_ed25519.pub"
    assert c.live_targets_dir == c.root / "live_targets" and c.packages_state_file.name == "state.json"
    for bad in ({"packages": {"enabled": "yes"}}, {"packages": {"every_s": 0}}, {"packages": "on"},
                {"workstation": "bad id!"}, {"workstation": 3}):
        with pytest.raises(EdgeConfigError):
            EdgeConfig.from_settings({"edge": bad}, tmp_path)
    repo = Path(__file__).resolve().parents[1]
    st = config.settings()
    # 倉庫設定：2026-12-14 E3 演練起開啟；只釘住格式合法且與解析結果一致
    assert set(st["edge"]["packages"]) == {"enabled", "every_s"}
    assert EdgeConfig.from_settings(st, repo).packages_enabled is st["edge"]["packages"]["enabled"]


def _runner_status(tmp_path, monkeypatch, ecfg):
    from test_edge_shadow_lane import TOKEN, _start_runner
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    stop = threading.Event()
    t, ready, rc = _start_runner(ecfg, tmp_path, stop)
    try:
        assert ready.get("up")
        deadline = time.time() + 15
        d = {}
        while time.time() < deadline:
            try:
                d = json.loads(ecfg.status_file.read_text())
            except (OSError, ValueError):
                d = {}
            if not ecfg.packages_enabled or (d.get("packages") or {}).get("runs"):
                if d:
                    break
            time.sleep(0.05)
        time.sleep(0.3)
        d = json.loads(ecfg.status_file.read_text())
    finally:
        stop.set()
        t.join(15)
    assert rc.get("rc") == 0
    return d


def test_runner_disabled_is_unchanged(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("packages disabled 時不該建包管理器")
    monkeypatch.setattr(pm_mod, "from_config", boom)
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.05, periodic_every_s=0.1)
    d = _runner_status(tmp_path, monkeypatch, ecfg)
    assert "packages" not in d and not (ecfg.root / "packages").exists()
    assert not any("包管理器" in w for w in d.get("warnings", []))


def test_runner_enabled_reports_packages_section(tmp_path, monkeypatch):
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.05, periodic_every_s=0.1,
                      packages_enabled=True, packages_every_s=0.05, workstation=WS)
    d = _runner_status(tmp_path, monkeypatch, ecfg)
    p = d["packages"]
    assert p["enabled"] is True and p["active_version"] == 0 and p["runs"] >= 1 and "公鑰" in p["error"]


def test_import_chain_has_no_fcntl():
    code = ("import sys; sys.modules['fcntl'] = None\n"
            "import fx.edge.package_manager, fx.edge.runner\n"
            "print('ok')")
    env = {**os.environ, "PYTHONPATH": str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr
