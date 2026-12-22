"""E3 控制台：真倉頁「策略包」區塊的接口與畫面（臨時目錄＋假遠端；不碰 data/、不連工作站）。"""
from __future__ import annotations

import json
import re

import pytest

from fx.live.mounts import MountStore
from fx.web.packages import PackagesApi

from m6_dom import run_dom
from test_live_mounts import req, site  # noqa: F401 — 沿用掛載頁的臨時站台
from test_package_cmd import WS, Env

KW = dict(account="fxcm-usdreal03", server="FXCM-USDReal03", workstation=WS, symbol="EURUSD", timeframe="M15")


@pytest.fixture
def pk_site(site, tmp_path):  # noqa: F811
    (tmp_path / "pkg").mkdir()
    env = Env(tmp_path / "pkg")
    site["srv"].packages = PackagesApi(env.ctx)
    return site["srv"], env


def test_default_context_lives_under_the_instance_data_dir(site):  # noqa: F811
    ctx = site["srv"].packages.ctx
    assert ctx.packages_dir == site["tmp"] / "data" / "packages"
    assert ctx.mounts_dir == site["tmp"] / "data" / "live_mounts"


def test_overview_draft_approve_rollback_flow(pk_site):
    srv, env = pk_site
    env.pipe("p-eur", "yt_alpha")
    MountStore(env.ctx.mounts_dir).mount(strategy="yt_alpha", version=1, shadow_pipelines=["p-eur"], **KW)
    st, d = req(srv, "GET", "/api/packages")
    assert st == 200 and d["has_key"] is True
    assert [w["id"] for w in d["workstations"]] == [WS] and d["workstations"][0]["label"] == "辦公室工作站"
    assert d["workstations"][0]["can_rollback"] is False and d["workstations"][0]["drafts"] == []

    # 沒令牌 ⟹ 拒絕，且什麼都沒寫
    assert req(srv, "POST", "/api/packages/draft", {"workstation": WS}, token=None)[0] == 403
    assert req(srv, "POST", "/api/packages/draft", {"workstation": WS}, token="wrong")[0] == 403
    assert not (env.ctx.packages_dir / WS / "drafts").exists()
    assert req(srv, "POST", "/api/packages/draft", {"workstation": WS, "pipelines": ["../x"]})[0] == 400

    st, out = req(srv, "POST", "/api/packages/draft", {"workstation": WS})
    assert st == 200, out
    draft = out["draft"]
    view = req(srv, "GET", "/api/packages")[1]["workstations"][0]
    assert view["drafts"][0]["id"] == draft["id"] and view["drafts"][0]["entries"][0]["eligible"] is True

    assert req(srv, "POST", "/api/packages/approve", {"workstation": WS, "draft": draft["id"]}, token=None)[0] == 403
    st, out = req(srv, "POST", "/api/packages/approve", {"workstation": WS, "draft": draft["id"]})
    assert st == 200, out
    assert any(k.endswith("pkg-1.ready") for k in env.remote.files)
    view = req(srv, "GET", "/api/packages")[1]["workstations"][0]
    assert view["pushed_version"] == 1 and view["drafts"][0]["approved"]

    # 退回：沒確認 ⟹ 400；工作站還沒生效 ⟹ 拒；版本對不上 ⟹ 409
    assert req(srv, "POST", "/api/packages/rollback", {"workstation": WS})[0] == 400
    assert req(srv, "POST", "/api/packages/rollback", {"workstation": WS, "confirm": True})[0] >= 400
    env.report(active_version=1, staged_version=None, entries={}, rejected={})
    assert req(srv, "POST", "/api/packages/rollback", {"workstation": WS, "confirm": True, "from": 2})[0] == 409
    st, out = req(srv, "POST", "/api/packages/rollback", {"workstation": WS, "confirm": True, "from": 1})
    assert st >= 400 and "第一版" in out.get("error", json.dumps(out, ensure_ascii=False))
    assert not any(k.startswith(".edge/packages/inbox/ctl-") for k in env.remote.files)


def test_special_reason_required_when_not_eligible(pk_site):
    srv, env = pk_site
    env.pipe("p-eur", "yt_alpha")
    env.flags["yt_alpha"] = {"screen": False}
    st, out = req(srv, "POST", "/api/packages/draft", {"workstation": WS, "pipelines": ["p-eur"]})
    assert st == 200 and out["draft"]["eligible_all"] is False
    did = out["draft"]["id"]
    st, out = req(srv, "POST", "/api/packages/approve", {"workstation": WS, "draft": did})
    assert st == 409 and "特批" in json.dumps(out, ensure_ascii=False)
    assert req(srv, "POST", "/api/packages/approve", {"workstation": WS, "draft": did, "special": 3})[0] == 400
    assert not env.remote.files
    st, out = req(srv, "POST", "/api/packages/approve", {"workstation": WS, "draft": did, "special": "演練用"})
    assert st == 200, out
    assert any(k.endswith("pkg-1.ready") for k in env.remote.files)


def test_bad_workstation_and_unknown_path(pk_site):
    srv, _ = pk_site
    assert req(srv, "POST", "/api/packages/draft", {})[0] == 400
    assert req(srv, "POST", "/api/packages/draft", {"workstation": "BAD HOST"})[0] == 400
    assert req(srv, "POST", "/api/packages/nope", {"workstation": WS})[0] == 404
    assert req(srv, "GET", "/api/packages/nope")[0] == 404


def test_api_texts_avoid_mechanism_words():
    from fx.web import packages as wp
    texts = " ".join([*wp.EVENT_LABELS.values(), *wp.OUTCOME_LABELS.values()])
    for word in ("/api/", "§", "magic", "sha", "intent", "manifest", "SSH", "寄件匣"):
        assert word not in texts


OVERVIEW = {
    "has_key": True,
    "workstations": [{
        "id": WS, "label": "辦公室工作站", "active_version": 3, "staged_version": None, "pushed_version": 3,
        "expected_version": 3, "can_rollback": True,
        "gateway": {"login": 7000123, "trade_mode": "real", "trade_label": "真倉", "armed": False,
                    "send_state": "real_unarmed", "send_label": "真倉未開啟", "send_tone": "warn", "equity": 1000.0,
                    "currency": "USD", "positions": 0, "foreign": 1, "new_risk_block": None, "at": "2026-12-15T01:00:00+00:00"},
        "alerts": ["工作站 辦公室工作站 的 p-eur 目標單核對不符（近一天 1 份）"],
        "entries": [{"pipeline": "p-eur", "strategy_id": "yt_alpha:v1", "magic": 20263003, "status": "active", "version": 3},
                    {"pipeline": "p-old", "strategy_id": "yt_old:v1", "magic": 20263004, "status": "retiring",
                     "version": 2}],
        "checks": [{"pipeline": "p-eur", "match": 12, "mismatch": 1, "last_label": "不符", "last_reason": "與 Mac 重算不同"}],
        "events": [{"at": "2026-12-14T08:00:00+00:00", "event": "active", "label": "全部生效", "version": 3,
                    "pipeline": None, "reasons": []}],
        "drafts": [{"id": "d20261214T080000Z-abcdef", "created_at": "2026-12-14T08:00:00+00:00", "prev_version": 3,
                    "eligible_all": False, "approved": False,
                    "entries": [{"strategy_id": "yt_new:v1", "pipeline": "p-new", "symbol": "EURUSD", "timeframe": "M15",
                                 "magic": 20263005, "eligible": False, "reasons": ["當前版本沒有通過篩選"]}],
                    "retiring": [{"strategy_id": "yt_alpha:v1", "pipeline": "p-eur"}]}],
    }],
}


def test_package_panel_dom():
    run_dom("common.js", "real.js", code=r'''
FX.fmtTime = () => "time";
const posts = [];
FX.get = async () => (''' + json.dumps(OVERVIEW, ensure_ascii=False) + r''');
FX.post = async (path, body) => { posts.push([path, body]); return {}; };
let prompts = [], confirms = 0, answer = "";
window.prompt = (msg) => { prompts.push(msg); return answer; };
window.confirm = () => { confirms += 1; return true; };
window.alert = () => {};
const host = document.createElement("div");
const panel = FX.packagePanel(host);
await new Promise(setImmediate); await new Promise(setImmediate);
const text = host.textContent;
assert.ok(text.includes("真倉要另行開啟，未開啟時只算不送"));
assert.ok(text.includes("已有實單仍按原規則管理到出場"));
assert.ok(text.includes("新進場只在紙上成交"));
assert.ok(text.includes("領取指令時會再檢查帳戶"));
assert.ok(text.includes("按登入帳號分開記帳"));
for (const s of ["目前登入帳戶", "真倉 7000123", "真倉未開啟", "辦公室工作站", "v3", "生效中", "退役中", "20263003", "有不符", "目標單核對不符", "不符合：當前版本沒有通過篩選", "這一版移除、進入退役：yt_alpha:v1"])
  assert.ok(text.includes(s), s);
for (const bad of ["/api/", "§", "magic", "sha", "intent", "manifest", "SSH", "寄件匣"])
  assert.ok(!text.includes(bad), bad);
const btn = (label) => [...host.querySelectorAll("button")].find((b) => b.textContent === label);
assert.ok(btn("建立草稿") && btn("核准並推送") && btn("退回上一版"));
assert.ok(!btn("核准並推送").disabled && !btn("退回上一版").disabled);

// 資格不全：特批理由空白 ⟹ 不送出；填了 ⟹ 送出並帶理由
btn("核准並推送").click();
await new Promise(setImmediate);
assert.strictEqual(prompts.length, 1); assert.strictEqual(posts.length, 0);
answer = "演練"; btn("核准並推送").click();
await new Promise(setImmediate); await new Promise(setImmediate);
assert.deepStrictEqual(posts[0], ["/api/packages/approve", { workstation: "windows-office", draft: "d20261214T080000Z-abcdef", special: "演練" }]);

// 退回要確認兩次
await new Promise(setImmediate);
confirms = 0;
btn("退回上一版").click();
await new Promise(setImmediate); await new Promise(setImmediate);
assert.strictEqual(confirms, 2);
assert.deepStrictEqual(posts[1], ["/api/packages/rollback", { workstation: "windows-office", confirm: true, from: 3 }]);
panel.stop();
''')


def test_package_panel_dom_disables_without_draft_or_active():
    empty = json.loads(json.dumps(OVERVIEW))
    ws = empty["workstations"][0]
    ws.update(drafts=[], can_rollback=False, active_version=None, alerts=[], checks=[], entries=[], events=[])
    empty["has_key"] = False
    run_dom("common.js", "real.js", code=r'''
FX.fmtTime = () => "time";
FX.get = async () => (''' + json.dumps(empty, ensure_ascii=False) + r''');
let confirms = 0;
window.confirm = () => { confirms += 1; return false; };
const host = document.createElement("div");
FX.packagePanel(host);
await new Promise(setImmediate); await new Promise(setImmediate);
const text = host.textContent;
assert.ok(text.includes("尚未生效") && text.includes("還沒有簽名金鑰") && text.includes("還沒有收到工作站的目標單"));
const btn = (label) => [...host.querySelectorAll("button")].find((b) => b.textContent === label);
assert.ok(btn("核准並推送").disabled && btn("退回上一版").disabled && !btn("建立草稿").disabled);
''')


def test_js_source_has_no_mechanism_words_in_package_copy():
    from fx.data import config
    src = (config.ROOT / "src/fx/web/static/js/real.js").read_text(encoding="utf-8")
    block = src[src.index("/* ── 策略包"):src.index("FX.liveMountPanel = ")]
    strings = re.findall(r'"([^"\n]*)"|`([^`]*)`', block)
    visible = " ".join(a or b for a, b in strings if re.search(r"[一-鿿]", a or b))
    for word in ("§", "magic", "sha", "intent", "manifest", "SSH", "寄件匣"):
        assert word not in visible, word


def test_overview_shows_workstation_logged_in_account(pk_site):
    srv, env = pk_site
    env.pipe("p-eur", "yt_alpha")
    view = req(srv, "GET", "/api/packages")[1]["workstations"][0]
    assert view["gateway"] is None
    g = env.tmp / "edge" / WS / "gateway"
    g.mkdir(parents=True)
    (g / "latest.json").write_text(json.dumps({
        "login": 52147990, "trade_mode": "demo", "current": True, "armed": False, "send_state": "sending",
        "send_label": "可送單", "funds": {"equity": 5000.0}, "currency": "USD", "positions": [{"ticket": 1}],
        "foreign_tickets": 2, "at": "2026-12-15T01:00:00+00:00"}), encoding="utf-8")
    view = req(srv, "GET", "/api/packages")[1]["workstations"][0]
    gv = view["gateway"]
    assert (gv["trade_label"], gv["send_label"], gv["send_tone"], gv["positions"], gv["foreign"]) == (
        "模擬帳戶", "可送單", "ok", 1, 2)
    from fx.web import packages as wp
    texts = " ".join([*wp.TRADE_LABELS.values(), *wp.EVENT_LABELS.values()])
    for word in ("/api/", "§", "magic", "sha", "SSH", "寄件匣"):
        assert word not in texts


def test_packages_current_server_conflict_hides_previous_account_and_clears_on_recovery(pk_site):
    srv, env = pk_site
    env.pipe("p-eur", "yt_alpha")
    latest = env.tmp / "edge" / WS / "gateway" / "latest.json"
    latest.parent.mkdir(parents=True)
    conflict = "最近一份 EA 快照帳戶身份不符：EA 的服務器 B 不在白名單（A）"
    account = {"login": 7000123, "trade_mode": "demo", "current": True, "armed": True,
               "send_state": "no_book", "funds": {"equity": 5000}, "positions": [{"ticket": 1}],
               "gate_reasons": [conflict], "alerts": [conflict]}

    def read():
        latest.write_text(json.dumps(account), encoding="utf-8")
        return req(srv, "GET", "/api/packages")[1]["workstations"][0]

    blocked = read()
    gateway = blocked["gateway"]
    assert gateway["send_state"] == "account_conflict" and gateway["send_tone"] == "fault"
    assert all(gateway[k] is None for k in ("trade_mode", "equity", "positions", "armed"))
    assert gateway["new_risk_block"] in blocked["alerts"]
    account.update(gate_reasons=[], send_state="sending", armed=False)
    recovered = read()
    assert recovered["gateway"]["send_tone"] == "ok"
    assert gateway["new_risk_block"] not in recovered["alerts"]
