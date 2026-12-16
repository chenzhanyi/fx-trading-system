"""E3 總台：fx package keygen／draft／approve／push／rollback／status（臨時目錄＋假遠端，不連工作站、不碰 data/）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest
import yaml

from fx.edge import ed25519
from fx.edge import package as pk
from fx.live import package_cmd as pc
from fx.live.mounts import MountStore
from fx.shadow.journal import Journal

DEPS = "d" * 64
WS = "windows-office"
NOW = "2026-12-14T08:00:00+00:00"
RISK = {"per_trade_risk_pct": 1.0, "max_open_risk_pct": 4.0, "breaker": {"daily_loss_pct": 1.5},
        "risk_buffer_pips": {"EURUSD": 1.6}}
# 探測與路由登記表各佔掉保留區間的頭兩個號 ⟹ 自動配號從第三個開始
ROUTING = {"active_account": "demo02",
           "accounts": {"demo02": {"server": "FXCM-USDDemo02", "login": None, "require_demo": True}},
           "symbol_map": {"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}, "lot_policy": {"base_lots": 0.01},
           "probe": {"symbol": "EURUSD", "magics": [20263001, 20269902]},
           "strategies": [{"strategy_id": "yt_routed:v1", "pipeline": "routed-pipe", "magic": 20261005,
                           "enabled": True, "sizing": "fixed", "base_lots": 0.02, "priority": 7, "max_lots": 0.5,
                           "max_drawdown_pct": 4.0, "mode": "paper"},
                          {"strategy_id": "drill_x:v1", "pipeline": "drill-x", "magic": 20263002, "enabled": True}]}


class FakeRemote:
    def __init__(self):
        self.files, self.calls = {}, []
        self.corrupt = None

    def mkdir(self, rel):
        self.calls.append(("mkdir", rel))

    def upload(self, local, rel):
        data = Path(local).read_bytes()
        if self.corrupt and rel.endswith(self.corrupt):
            data += b"!"
        self.files[rel] = data
        self.calls.append(("upload", rel))

    def sha256(self, rel):
        self.calls.append(("sha256", rel))
        return hashlib.sha256(self.files[rel]).hexdigest() if rel in self.files else None

    def put_empty(self, rel):
        self.files[rel] = b""
        self.calls.append(("ready", rel))


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.shadow = tmp / "shadow"
        self.shadow.mkdir()
        self.remote = FakeRemote()
        self.flags: dict[str, dict] = {}            # 策略代號 → {檢查鍵: bool}
        self.versions: dict[str, int] = {}
        self.registry: dict[str, dict] = {}
        routing = tmp / "live_routing.yaml"
        routing.write_text(yaml.safe_dump(ROUTING, allow_unicode=True), encoding="utf-8")
        self.ctx = pc.Context(
            packages_dir=tmp / "packages", shadow_root=self.shadow, edge_dir=tmp / "edge", mounts_dir=tmp / "mounts",
            routing_path=routing, key_file=tmp / "secrets" / "package_ed25519.key", risk=RISK,
            source_workstations={"fxcm-usdreal03": WS, "fxcm-usddemo02": "windows-mt4"}, judge_fn=self.judge,
            tradable_fn=lambda: {"EURUSD", "XAUUSD"}, deps_fn=lambda: DEPS, remote_factory=self.remote_for,
            clock=lambda: NOW)
        self.public = bytes.fromhex(pc.keygen(self.ctx.key_file))

    def remote_for(self, host):
        assert host == WS
        return self.remote

    def judge(self, code):
        flags = self.flags.get(code, {})
        checks = [{"key": k, "ok": flags.get(k, True)} for k in ("frozen", "screen", "holdout", "shadow", "symbol")]
        return {"strategy": code, "version": self.versions.get(code, 1), "checks": checks,
                "reasons": [f"{c['key']} 不過" for c in checks if not c["ok"]], "symbol": "EURUSD"}

    def pipe(self, name, strategy, version=1, *, symbol="EURUSD", timeframe="M15", host=WS, phase="edge",
             deps=DEPS):
        cfg = {"id": name, "strategy": strategy, "version": version, "symbol": symbol, "timeframe": timeframe,
               "code_sha256": "b" * 64, "sheet_sha256": "c" * 64, "deps_sha256": deps}
        Journal(self.shadow / name).create(cfg, b"code")
        self.registry[name] = {"host": host, "phase": phase, "since": "2026-12-14T00:00:00Z"}
        (self.shadow / "_edge.json").write_text(json.dumps(self.registry), encoding="utf-8")
        return cfg

    def report(self, **state):
        d = self.tmp / "edge" / WS / "packages"
        d.mkdir(parents=True, exist_ok=True)
        (d / "state.json").write_text(json.dumps(state), encoding="utf-8")

    @property
    def desk(self):
        return pc.Desk(self.ctx, WS)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def ready_order(remote):
    return [c for c in remote.calls if c[0] in ("upload", "ready")]


# ── 金鑰 ─────────────────────────────────────────────────
def test_keygen_permissions_refuse_existing_and_public_matches(env):
    key = env.ctx.key_file
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    secret = pc.load_secret(key)
    assert len(secret) == 32 and ed25519.public_key(secret) == env.public
    assert pc.pub_path(key).read_text().strip() == env.public.hex()
    assert pc.public_hex(key) == env.public.hex()
    with pytest.raises(pc.PackageCmdError, match="已存在"):
        pc.keygen(key)
    assert pc.load_secret(key) == secret                         # 沒被動
    new = pc.keygen(key, force=True)
    assert new != env.public.hex() and pc.public_hex(key) == new
    os.chmod(key, 0o644)
    with pytest.raises(pc.PackageCmdError, match="權限"):
        pc.load_secret(key)


def test_keygen_never_prints_secret(env, capsys):
    ns = argparse.Namespace(package_action="keygen", force=True)
    out = pc.run(ns, env.ctx)
    assert set(out) == {"key_file", "public_key", "next"}
    assert pc.load_secret(env.ctx.key_file).hex() not in json.dumps(out)


# ── 草稿 ─────────────────────────────────────────────────
def test_draft_from_pipelines_fields_magic_allocation_and_routing(env):
    env.pipe("p-eur", "yt_alpha")
    env.pipe("p-xau", "yt_beta", symbol="XAUUSD", timeframe="H1")
    env.pipe("routed-pipe", "yt_routed")
    d = env.desk.draft(["p-eur", "p-xau", "routed-pipe"])
    by = {e["pipeline"]: e for e in d["entries"]}
    # 探測 20263001、路由登記表 20263002 已佔 ⟹ 依管道名排序配 20263003、20263004
    assert by["p-eur"]["magic"] == 20263003 and by["p-xau"]["magic"] == 20263004
    assert d["notes"]["p-eur"]["magic_from"] == "自動配號"
    r = by["routed-pipe"]
    assert (r["magic"], r["sizing"], r["base_lots"], r["max_lots"], r["priority"], r["max_drawdown_pct"]) == \
        (20261005, "fixed", 0.02, 0.5, 7, 4.0)
    e = by["p-xau"]
    assert (e["strategy_id"], e["symbol"], e["timeframe"], e["code_sha256"], e["sizing"], e["base_lots"],
            e["priority"], e["mode"]) == ("yt_beta:v1", "XAUUSD", "H1", "b" * 64, "risk", 0.01, 100, "paper")
    assert all(x["mode"] == "paper" for x in d["entries"])
    assert d["account"] == "fxcm-usdreal03" and d["prev_version"] == 0 and d["retiring"] == []
    assert d["risk"] == RISK and d["engine_deps_sha256"] == DEPS and d["eligible_all"]
    assert d["reserved_magics"] == [20263001, 20269902]
    assert json.loads((env.ctx.packages_dir / WS / "drafts" / f"{d['id']}.json").read_text()) == d


@pytest.mark.parametrize("setup,needle", [
    (lambda env: env.pipe("p-par", "yt_a", phase="parallel"), "不在這個工作站上"),
    (lambda env: env.pipe("p-par", "yt_a", host="windows-mt4"), "不在這個工作站上"),
    (lambda env: env.pipe("p-par", "yt_a", deps="e" * 64), "成交引擎指紋"),
    (lambda env: env.pipe("p-par", "yt_a", timeframe="W1"), "timeframe"),
])
def test_draft_rejections(env, setup, needle):
    setup(env)
    with pytest.raises(pc.PackageCmdError, match=needle):
        env.desk.draft(["p-par"])
    assert not (env.ctx.packages_dir / WS / "drafts").exists()


def test_draft_needs_entries_and_resolvable_account(env):
    with pytest.raises(pc.PackageCmdError, match="沒有可打包的條目"):
        env.desk.draft([])
    env.ctx.source_workstations = {"a": WS, "b": WS}
    env.pipe("p-eur", "yt_alpha")
    with pytest.raises(pc.PackageCmdError, match="請指定帳戶"):
        env.desk.draft(["p-eur"])
    assert env.desk.draft(["p-eur"], account="a")["account"] == "a"


def test_draft_from_active_mounts(env):
    env.pipe("p-eur", "yt_alpha")
    env.pipe("p-old", "yt_old", version=1)
    store = MountStore(env.ctx.mounts_dir)
    kw = dict(account="fxcm-usdreal03", server="FXCM-USDReal03", workstation=WS, symbol="EURUSD", timeframe="M15")
    store.mount(strategy="yt_alpha", version=1, shadow_pipelines=["p-eur"], **kw)
    paused = store.mount(strategy="yt_old", version=1, shadow_pipelines=["p-old"], **kw)
    store.set_state(paused["id"], "paused")
    store.mount(strategy="yt_other", version=1, shadow_pipelines=[], **{**kw, "workstation": "windows-mt4"})
    d = env.desk.draft()
    assert [e["pipeline"] for e in d["entries"]] == ["p-eur"]
    assert d["notes"]["p-eur"]["source"].startswith("掛載 m") and d["account"] == "fxcm-usdreal03"
    store.mount(strategy="yt_ghost", version=3, shadow_pipelines=[], **kw)
    with pytest.raises(pc.PackageCmdError, match="yt_ghost v3 在這個工作站上沒有影子管道"):
        env.desk.draft()
    # 指定管道蓋過同策略的掛載
    env.pipe("p-ghost", "yt_ghost", version=3)
    assert {e["pipeline"] for e in env.desk.draft()["entries"]} == {"p-eur", "p-ghost"}


# ── 核准、簽名、推送 ─────────────────────────────────────
def test_approve_review_signs_verifies_records_and_pushes_ready_last(env):
    env.pipe("p-eur", "yt_alpha")
    d = env.desk.draft(["p-eur"])
    out = env.desk.approve(d["id"])
    assert out["version"] == 1 and out["kind"] == "review" and out["pushed"]
    base = env.ctx.packages_dir / WS
    data, sig = (base / "pkg-1.json").read_bytes(), (base / "pkg-1.sig").read_bytes()
    m = pk.verify_signed(env.public, data, sig, reserved_magics=d["reserved_magics"])
    assert m["approval"]["kind"] == "review" and m["prev_version"] == 0 and m["entries"][0]["special"] is None
    assert pk.package_sha256(data) == out["package_sha256"]
    with pytest.raises(pk.PackageError, match="簽名不符"):
        pk.verify_signed(env.public, data.replace(b"20263003", b"20263009"), sig)
    appr = [json.loads(x) for x in (base / "approvals.jsonl").read_text().splitlines()]
    assert appr == [{"at": NOW, "by": "user", "kind": "review", "note": None, "version": 1,
                     "package_sha256": out["package_sha256"], "draft": d["id"], "workstation": WS}]
    inbox = pc.INBOX_REMOTE
    assert ready_order(env.remote) == [("upload", f"{inbox}/pkg-1.json"), ("upload", f"{inbox}/pkg-1.sig"),
                                       ("ready", f"{inbox}/pkg-1.ready")]
    assert env.remote.files[f"{inbox}/pkg-1.json"] == data and env.remote.files[f"{inbox}/pkg-1.ready"] == b""
    assert env.remote.calls[0] == ("mkdir", inbox)
    assert ("sha256", f"{inbox}/pkg-1.sig") in env.remote.calls
    with pytest.raises(pc.PackageCmdError, match="已核准為 v1"):
        env.desk.approve(d["id"])
    assert env.desk.status()["pushed_version"] == 1 and env.desk.expected_active() == 1


def test_approve_requires_special_reason_when_ineligible(env):
    env.pipe("p-eur", "yt_alpha")
    env.flags["yt_alpha"] = {"screen": False}
    d = env.desk.draft(["p-eur"])
    assert not d["eligible_all"] and d["entries"][0]["eligibility"] == {"frozen": True, "passed": False,
                                                                       "shadow": True, "symbol": True,
                                                                       "holdout": True}
    for special in (None, "   "):
        with pytest.raises(pc.PackageCmdError, match="特批理由"):
            env.desk.approve(d["id"], special=special)
    assert env.desk.signed_versions() == [] and env.remote.calls == []
    out = env.desk.approve(d["id"], special="E3 演練")
    m = env.desk.manifest(out["version"])
    assert out["kind"] == "special" and m["approval"]["note"] == "E3 演練"
    assert m["entries"][0]["special"] == "E3 演練"


def test_version_mismatch_between_pipeline_and_frozen_fails_eligibility(env):
    env.pipe("p-eur", "yt_alpha", version=1)
    env.versions["yt_alpha"] = 2
    e = env.desk.draft(["p-eur"])["entries"][0]
    assert e["eligibility"]["frozen"] is False and e["eligibility"]["shadow"] is False
    assert e["eligibility"]["holdout"] is False                   # 第二輪結論是凍結版本的，管道跑的是舊版


def test_first_round_pass_without_second_round_needs_special(env):
    """首輪合格但第二輪沒過：草稿寫五條、holdout 為 false；不寫特批理由不能核准。"""
    env.pipe("p-eur", "yt_alpha")
    env.flags["yt_alpha"] = {"holdout": False}
    d = env.desk.draft(["p-eur"])
    e = d["entries"][0]
    assert set(e["eligibility"]) == set(pk.ELIGIBILITY_KEYS) and len(pk.ELIGIBILITY_KEYS) == 5
    assert e["eligibility"]["holdout"] is False and e["eligibility"]["passed"] is True and not d["eligible_all"]
    with pytest.raises(pc.PackageCmdError, match="特批理由"):
        env.desk.approve(d["id"])
    out = env.desk.approve(d["id"], special="第二輪未完成，演練特批")
    m = env.desk.manifest(out["version"])
    assert out["kind"] == "special" and m["entries"][0]["eligibility"]["holdout"] is False


def test_second_round_pass_gives_review_with_five_keys(env):
    env.pipe("p-eur", "yt_alpha")
    d = env.desk.draft(["p-eur"])
    assert d["eligible_all"] and d["entries"][0]["eligibility"] == {k: True for k in pk.ELIGIBILITY_KEYS}
    out = env.desk.approve(d["id"])
    assert out["kind"] == "review"
    assert set(env.desk.manifest(out["version"])["entries"][0]["eligibility"]) == set(pk.ELIGIBILITY_KEYS)


def test_new_draft_on_top_of_a_four_key_package(env):
    """工作站上生效中的舊包（四條資格）照樣是新草稿的上一版：新草稿寫五條，交接照常成立。"""
    env.pipe("p-eur", "yt_alpha")
    d = env.desk.draft(["p-eur"])
    v1 = env.desk.approve(d["id"])["version"]
    path = env.desk.dir / f"pkg-{v1}.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    for e in old["entries"]:
        e["eligibility"] = {k: e["eligibility"][k] for k in pk.LEGACY_ELIGIBILITY_KEYS}
    data = pk.encode_manifest(old)                                  # 舊四條本身就驗得過
    path.write_bytes(data)
    (env.desk.dir / f"pkg-{v1}.sig").write_bytes(pk.sign_manifest(pc.load_secret(env.ctx.key_file), old))
    env.pipe("p-xau", "yt_beta", symbol="XAUUSD")
    d2 = env.desk.draft(["p-eur", "p-xau"])
    assert d2["prev_version"] == v1
    assert all(set(e["eligibility"]) == set(pk.ELIGIBILITY_KEYS) for e in d2["entries"])
    v2 = env.desk.approve(d2["id"], push=False)["version"]
    assert v2 == v1 + 1


def test_eligibility_change_after_draft_refuses_approve(env):
    env.pipe("p-eur", "yt_alpha")
    d = env.desk.draft(["p-eur"])
    env.flags["yt_alpha"] = {"frozen": False}
    with pytest.raises(pc.PackageCmdError, match="資格與草稿時不同"):
        env.desk.approve(d["id"])


def test_versions_increment_retiring_and_magic_stability(env):
    env.pipe("p-a", "yt_a")
    env.pipe("p-b", "yt_b")
    desk = env.desk
    v1 = desk.approve(desk.draft(["p-a", "p-b"])["id"])["version"]
    m1 = desk.manifest(v1)
    magic = {e["pipeline"]: e["magic"] for e in m1["entries"]}
    d2 = desk.draft(["p-a"])
    assert d2["prev_version"] == 1 and d2["entries"][0]["magic"] == magic["p-a"]
    assert d2["notes"]["p-a"]["magic_from"] == "上一版"
    assert d2["retiring"] == [{"strategy_id": "yt_b:v1", "pipeline": "p-b", "magic": magic["p-b"],
                               "since_version": None}]
    v2 = desk.approve(d2["id"])["version"]
    m2 = desk.manifest(v2)
    assert v2 == 2 and m2["prev_version"] == 1
    assert m2["retiring"] == [{"strategy_id": "yt_b:v1", "pipeline": "p-b", "magic": magic["p-b"],
                               "since_version": 2}]
    pk.plan_transition(m1, m2, strict=True)
    # 退役還沒完 ⟹ 下一版照列；新條目不得重用退役條目的 magic
    env.pipe("p-c", "yt_c")
    d3 = desk.draft(["p-a", "p-c"])
    assert [r["pipeline"] for r in d3["retiring"]] == ["p-b"] and d3["retiring"][0]["since_version"] == 2
    c_magic = next(e["magic"] for e in d3["entries"] if e["pipeline"] == "p-c")
    assert c_magic not in magic.values()
    # 工作站回報退役完畢 ⟹ 不再列
    env.report(active_version=2, entries={"p-b": {"status": "retired"}})
    assert desk.draft(["p-a", "p-c"])["retiring"] == []
    # 退役中的又加回來 ⟹ 沿用原 magic
    env.report(active_version=2, entries={})
    d4 = desk.draft(["p-a", "p-b"])
    assert next(e["magic"] for e in d4["entries"] if e["pipeline"] == "p-b") == magic["p-b"]
    v3 = desk.approve(d4["id"])["version"]
    assert v3 == 3 and desk.manifest(3)["prev_version"] == 2


def test_stale_draft_and_rejected_versions(env):
    env.pipe("p-a", "yt_a")
    env.pipe("p-b", "yt_b")
    desk = env.desk
    old = desk.draft(["p-a"])
    desk.approve(desk.draft(["p-a", "p-b"])["id"])
    with pytest.raises(pc.PackageCmdError, match="請重新建立草稿"):
        desk.approve(old["id"])
    # 工作站拒收 v1 ⟹ 應生效版本回到 0；下一版號仍往上（2），prev 0
    env.report(active_version=0, max_seen_version=1, rejected={"1": {"reasons": ["x"]}})
    assert desk.expected_active() == 0
    d = desk.draft(["p-a"])
    assert d["prev_version"] == 0 and d["retiring"] == []
    out = desk.approve(d["id"])
    assert out["version"] == 2 and desk.manifest(2)["prev_version"] == 0


def test_duplicate_push_rejection_does_not_revert_expected_version(env):
    """12-16 實例：v11 重送被工作站以「已收過」拒收，v11 其實在生效；總台不得退回以前一版為底。"""
    env.pipe("p-a", "yt_a")
    env.pipe("p-b", "yt_b")
    desk = env.desk
    desk.approve(desk.draft(["p-a"])["id"])
    env.report(active_version=1)
    desk.approve(desk.draft(["p-a", "p-b"])["id"])
    desk.push(2)
    dup = {"2": {"reasons": ["版本 2 不大於本機已收過的最大版本 2（退回後要重新核准成新版本）"]}}
    env.report(active_version=1, staged_version=2, max_seen_version=2, rejected=dup)
    assert desk.expected_active() == 2
    env.report(active_version=2, staged_version=None, max_seen_version=2, rejected=dup)
    assert desk.expected_active() == 2
    assert desk.draft(["p-a"])["prev_version"] == 2
    # 真的沒受理（生效的仍是 v1）⟹ 照舊不算
    env.report(active_version=1, staged_version=None, max_seen_version=2, rejected=dup)
    assert desk.expected_active() == 1


def test_no_push_then_push_and_failed_upload_never_marks_ready(env):
    env.pipe("p-a", "yt_a")
    desk = env.desk
    out = desk.approve(desk.draft(["p-a"])["id"], push=False)
    assert not out["pushed"] and env.remote.calls == [] and desk.pushes() == []
    env.remote.corrupt = ".sig"
    with pytest.raises(pc.PackageCmdError, match="核對不符"):
        desk.push(1)
    assert not any(c[0] == "ready" for c in env.remote.calls) and desk.pushes() == []
    env.remote.corrupt = None
    rec = desk.push(1)
    assert rec["version"] == 1 and ready_order(env.remote)[-1] == ("ready", f"{pc.INBOX_REMOTE}/pkg-1.ready")
    # 本機包被改過 ⟹ 不推
    p = env.ctx.packages_dir / WS / "pkg-1.json"
    p.write_bytes(p.read_bytes().replace(b'"paper"', b'"paper" '))
    with pytest.raises(pc.PackageCmdError, match="驗簽不過"):
        desk.push(1)


def test_rollback_signs_control_and_pushes(env):
    env.pipe("p-a", "yt_a")
    env.pipe("p-b", "yt_b")
    desk = env.desk
    with pytest.raises(pc.PackageCmdError, match="還沒有回報"):
        desk.rollback()
    desk.approve(desk.draft(["p-a"])["id"])
    env.report(active_version=1)
    with pytest.raises(pc.PackageCmdError, match="第一版"):
        desk.rollback()
    desk.approve(desk.draft(["p-a", "p-b"])["id"])
    env.report(active_version=2, staged_version=None)
    env.remote.calls.clear()
    out = desk.rollback()
    assert (out["from"], out["to"], out["pushed"]) == (2, 1, True)
    name = out["name"]
    assert name.startswith("ctl-") and name.endswith("-2-1")
    base = env.ctx.packages_dir / WS
    c = pk.verify_control(env.public, (base / f"{name}.json").read_bytes(), (base / f"{name}.sig").read_bytes())
    assert (c["action"], c["from"], c["to"], c["workstation"]) == ("rollback", 2, 1, WS)
    inbox = pc.INBOX_REMOTE
    assert ready_order(env.remote) == [("upload", f"{inbox}/{name}.json"), ("upload", f"{inbox}/{name}.sig"),
                                       ("ready", f"{inbox}/{name}.ready")]
    assert desk.pushes()[-1]["kind"] == "control" and desk.expected_active() == 1
    env.report(active_version=2, staged_version=3)
    with pytest.raises(pc.PackageCmdError, match="待生效"):
        desk.rollback()


def test_cli_run_draft_approve_status(env):
    env.pipe("p-a", "yt_a")
    d = pc.run(argparse.Namespace(package_action="draft", workstation=WS, pipeline=["p-a"], account=None), env.ctx)
    out = pc.run(argparse.Namespace(package_action="approve", draft=d["id"], workstation=None, special=None,
                                    no_push=True), env.ctx)
    assert out["version"] == 1 and not out["pushed"]
    st = pc.run(argparse.Namespace(package_action="status", workstation=None), env.ctx)
    assert [w["workstation"] for w in st["workstations"]] == [WS]
    assert st["workstations"][0]["signed_versions"] == [1]


def test_cli_parser_registered():
    from fx import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["package", "--help"])
    assert e.value.code == 0


# ── deploy_edge 推公鑰 ──────────────────────────────────
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_edge_deploy import ST_MAC, host, remote  # noqa: E402,F401


def test_deploy_push_uploads_package_public_key_with_sha_check(host, remote, monkeypatch, tmp_path):  # noqa: F811
    import deploy_edge
    key = tmp_path / "k" / "package_ed25519.key"
    monkeypatch.setenv(pc.KEY_ENV, str(key))
    out = []
    assert deploy_edge.cmd_push(host, ST_MAC, skip_backend=True, out=out.append) == 0
    assert deploy_edge.PACKAGE_PUB_REL not in remote.uploads and any("③b" in x and "略過" in x for x in out)
    public = pc.keygen(key)
    remote.uploads.clear()
    out = []
    assert deploy_edge.cmd_push(host, ST_MAC, skip_backend=True, out=out.append) == 0
    assert remote.uploads[deploy_edge.PACKAGE_PUB_REL] == public.encode() + b"\n"
    secret_hex = pc.load_secret(key).hex()
    blob = json.dumps(remote.calls) + "\n".join(remote.scripts) + "\n".join(out) + repr(remote.uploads)
    assert secret_hex not in blob
    assert any("sha256 核對一致" in x for x in out)


# ── E4：真倉開啟／撤銷、草稿 mode exec ─────────────────────
def test_arm_and_disarm_real_sign_and_push(env):
    desk = env.desk
    out = desk.arm_real(7000123)
    assert out["pushed"] and out["action"] == "arm_real" and out["name"].endswith("-arm-7000123")
    base = env.ctx.packages_dir / WS
    c = pk.verify_control(env.public, (base / f"{out['name']}.json").read_bytes(),
                          (base / f"{out['name']}.sig").read_bytes())
    assert (c["action"], c["login"], c["workstation"], c["issued_at"]) == ("arm_real", 7000123, WS, NOW)
    inbox = pc.INBOX_REMOTE
    assert ready_order(env.remote)[-1] == ("ready", f"{inbox}/{out['name']}.ready")
    assert desk.pushes()[-1]["kind"] == "real_arm" and desk.expected_active() == 0
    off = desk.arm_real(7000123, arm=False, push=False)
    assert off["action"] == "disarm_real" and not off["pushed"]
    with pytest.raises(pc.PackageCmdError, match="正整數"):
        desk.arm_real(0)


def test_cli_arm_real_requires_yes_and_draft_mode_exec(env):
    parser = argparse.ArgumentParser()
    pc.add_args(parser)
    with pytest.raises(pc.PackageCmdError, match="--yes"):
        pc.run(parser.parse_args(["arm-real", "--host", WS, "--login", "7000123"]), env.ctx)
    out = pc.run(parser.parse_args(["arm-real", "--host", WS, "--login", "7000123", "--yes"]), env.ctx)
    assert out["action"] == "arm_real" and out["pushed"]
    out = pc.run(parser.parse_args(["disarm-real", "--workstation", WS, "--login", "7000123", "--no-push"]), env.ctx)
    assert out["action"] == "disarm_real"
    env.pipe("p-a", "yt_a")
    d = pc.run(parser.parse_args(["draft", "--workstation", WS, "--pipeline", "p-a", "--mode", "exec"]), env.ctx)
    assert [e["mode"] for e in d["entries"]] == ["exec"]
    v = env.desk.approve(d["id"], special="E4 測試")
    assert env.desk.manifest(v["version"])["entries"][0]["mode"] == "exec"
