"""真倉掛載：登記檔、資格規則、接口與頁面。掛載只登記，不碰下單網關與路由登記表。"""
from __future__ import annotations

import ast
import hashlib
import http.client
import json
import threading
from pathlib import Path

import pytest

from fx.data import config
from fx.live.mounts import MountError, MountStore
from fx.web.api import ApiError
from fx.web.live_mounts import LiveMounts, is_real_server, tradable_symbols, workstation_of
from fx.web.live_mounts import judge as real_judge
from fx.web.server import make_server
from m6_dom import run_dom

ROOT = Path(__file__).resolve().parents[1]
SEGS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"], "holdout": ["2024-01-01", None]}
TRADABLE = {"EURUSD", "XAUUSD"}


def row(code="good", *, version=2, lifecycle="passed", symbol="EURUSD", deps=(), load_error=None, screen=None,
        status="frozen"):
    return {"code": code, "name": "測試策略", "symbol": symbol, "timeframe": "H1", "load_error": load_error,
            "freeze": {"status": status, "label": f"已凍結 v{version}", "version": version, "deps_changed": list(deps)},
            "lifecycle": lifecycle, "lifecycle_label": {"passed": "首輪合格"}.get(lifecycle, lifecycle),
            "screen": screen or {"state": "current"}}


PIPES = [{"id": "p-good", "strategy": "good", "version": 2}, {"id": "p-old", "strategy": "old", "version": 1},
         {"id": "p-legacy", "strategy": "legacy", "version": 1}, {"id": "p-bad", "strategy": "bad", "version": 2}]
# 第二輪通過的（代號, 版本）與影子資格達標的（代號, 版本）；測試裡用替身，不讀真帳本、真影子。
R2_PASSED = {("good", 2), ("bad", 2)}
SHADOW_READY = {("good", 2), ("legacy", 1), ("bad", 2), ("good", 3)}


def fake_holdout(code, version):
    ok = (code, version) in R2_PASSED
    return {"passed": ok, "detail": "第二輪保留段驗證通過" if ok else "尚未進行第二輪保留段驗證"}


def fake_shadow(code, version):
    ok = (code, version) in SHADOW_READY
    return {"passed": ok, "detail": "影子資格達標" if ok else "影子尚未達標"}


def judge(r, pipes, tradable, **kw):
    kw.setdefault("holdout_fn", fake_holdout)
    kw.setdefault("shadow_fn", fake_shadow)
    return real_judge(r, pipes, tradable, **kw)


# ── 資格規則 ────────────────────────────────────────────
def test_judge_all_conditions_met():
    j = judge(row(), PIPES, TRADABLE)
    assert j["eligible"] and j["reasons"] == [] and j["shadow_pipelines"] == ["p-good"]
    assert [c["key"] for c in j["checks"]] == ["frozen", "screen", "holdout", "shadow", "symbol"]   # 直線上的順序


@pytest.mark.parametrize("kw, key", [
    ({"lifecycle": "frozen"}, "screen"),
    ({"lifecycle": "eliminated"}, "screen"),
    ({"status": "mismatch"}, {"frozen", "holdout", "shadow"}),   # 沒有可驗證的版本 ⟹ 後兩條不判
    ({"deps": ["engine.py"]}, {"frozen", "holdout", "shadow"}),   # 沒有可驗證的版本 ⟹ 後兩條不判
    ({"load_error": "boom"}, {"frozen", "holdout", "shadow"}),   # 沒有可驗證的版本 ⟹ 後兩條不判
    ({"version": 3}, {"shadow", "holdout"}),        # 影子跑的是 v2，凍結已到 v3（v3 也沒過第二輪）
    ({"symbol": "GBPUSD"}, "symbol"),
    ({"symbol": None}, "symbol"),
])
def test_judge_each_condition_blocks(kw, key):
    j = judge(row(**kw), PIPES, TRADABLE)
    assert not j["eligible"]
    assert {c["key"] for c in j["checks"] if not c["ok"]} == (key if isinstance(key, set) else {key})


def test_judge_no_shadow_and_unreadable_routing_block():
    assert not judge(row(), [], TRADABLE)["eligible"]
    assert not judge(row(), PIPES, set())["eligible"]


def legacy_row(disposition="preserved", passed=True, version=1):
    return row("legacy", version=version, lifecycle="historical", screen={
        "state": "none", "legacy_disposition": disposition, "archived": {"passed": passed, "version": 1}})


def failing(j):
    return [c["key"] for c in j["checks"] if not c["ok"]]


def test_judge_legacy_pass_keeps_screen_verdict_but_never_passes_second_round():
    """舊制通過「維持原判」只保留首輪篩選結論；舊制沒進過第二輪 ⟹ 不能直接掛載（要升版本或特批打包）。"""
    j = judge(legacy_row(), PIPES, TRADABLE)
    assert not j["eligible"] and failing(j) == ["holdout"]
    assert "舊制通過" in next(c for c in j["checks"] if c["key"] == "holdout")["detail"]
    assert failing(judge(legacy_row("review"), PIPES, TRADABLE)) == ["screen", "holdout"]
    assert failing(judge(legacy_row(passed=False), PIPES, TRADABLE)) == ["screen", "holdout"]
    j = judge(legacy_row(version=2), PIPES + [{"id": "p2", "strategy": "legacy", "version": 2}], TRADABLE)
    assert failing(j) == ["screen", "holdout", "shadow"]


def test_first_round_pass_without_second_round_is_not_eligible():
    j = judge(row(), PIPES, TRADABLE, holdout_fn=lambda c, v: {"passed": False, "detail": "第二輪保留段驗證進行中"})
    assert not j["eligible"] and failing(j) == ["holdout"]
    assert any("第二輪" in r for r in j["reasons"])


def test_second_round_pass_makes_first_round_pass_eligible():
    j = judge(row(), PIPES, TRADABLE, holdout_fn=lambda c, v: {"passed": True, "detail": "第二輪保留段驗證通過"})
    assert j["eligible"] and failing(j) == []


def test_running_shadow_is_not_enough_without_shadow_qualification():
    seen = []
    j = judge(row(), PIPES, TRADABLE, shadow_fn=lambda c, v: seen.append((c, v)) or {"passed": False, "detail": "x"})
    assert seen == [("good", 2)] and failing(j) == ["shadow"]
    j = judge(row(), [], TRADABLE, shadow_fn=lambda c, v: seen.append("no") or {"passed": True})
    assert failing(j) == ["shadow"] and "no" not in seen          # 沒有當前版本的管道就不判


def test_providers_that_raise_fail_closed():
    def boom(c, v):
        raise RuntimeError("x")
    j = judge(row(), PIPES, TRADABLE, holdout_fn=boom, shadow_fn=boom)
    assert failing(j) == ["holdout", "shadow"]


def test_unfrozen_strategy_never_queries_second_round_or_shadow():
    def boom(c, v):
        raise AssertionError("不該查")
    j = judge(row(status="mismatch"), PIPES, TRADABLE, holdout_fn=boom, shadow_fn=boom)
    assert failing(j) == ["frozen", "holdout", "shadow"]


def test_real_account_and_workstation_mapping():
    assert is_real_server("FXCM-USDReal03") and not is_real_server("FXCM-USDDemo02")
    assert not is_real_server("") and not is_real_server(None) and not is_real_server("Real-Demo")
    assert workstation_of("fxcm-usdreal03") == "windows-office"
    assert workstation_of("fxcm-usdreal03-i-af33c7706d24") == "windows-office"
    assert workstation_of("other") is None


def test_tradable_symbols_reads_routing_symbol_map(tmp_path):
    assert tradable_symbols(ROOT) >= {"EURUSD", "XAUUSD"}
    assert tradable_symbols(tmp_path) == set()


# ── 登記檔 ──────────────────────────────────────────────
def mount_kw(**kw):
    base = {"account": "fxcm-usdreal03", "server": "FXCM-USDReal03", "workstation": "windows-office",
            "strategy": "good", "version": 2, "symbol": "EURUSD", "timeframe": "H1", "shadow_pipelines": ["p-good"]}
    return {**base, **kw}


def test_store_lifecycle_and_history(tmp_path):
    s = MountStore(tmp_path / "m")
    m = s.mount(**mount_kw())
    assert m["state"] == "active" and len(s.list()) == 1
    with pytest.raises(MountError) as e:
        s.mount(**mount_kw())
    assert e.value.status == 409
    assert s.set_state(m["id"], "paused")["state"] == "paused"
    with pytest.raises(MountError):
        s.set_state(m["id"], "paused")
    assert s.set_state(m["id"], "active")["state"] == "active"
    s.unmount(m["id"])
    assert s.list() == []
    assert [e["action"] for e in s.history()] == ["unmount", "resume", "pause", "mount"]
    assert json.loads((tmp_path / "m" / "mounts.json").read_text())["schema"] == 1
    assert not list((tmp_path / "m").glob(".mounts.*"))     # 沒留下半寫的暫存檔


def test_store_rejects_bad_input(tmp_path):
    s = MountStore(tmp_path)
    for kw in ({"account": "../x"}, {"strategy": "Bad"}, {"version": 0}, {"version": True}):
        with pytest.raises(MountError):
            s.mount(**mount_kw(**kw))
    with pytest.raises(MountError) as e:
        s.unmount("m000000000000")
    assert e.value.status == 404


# ── 接口 ────────────────────────────────────────────────
class FakeConsole:
    def __init__(self):
        self.rows = {"good": row(), "bad": row("bad", lifecycle="frozen"), "legacy": legacy_row()}
        self.sources = [{"id": "fxcm-usdreal03", "server": "FXCM-USDReal03", "state": "online", "state_label": "EA 在線"},
                        {"id": "fxcm-usddemo02", "server": "FXCM-USDDemo02", "state": "online", "state_label": "EA 在線"}]

    def bridge_view(self):
        return {"sources": self.sources}

    def strategy_dir(self, code):
        if code not in self.rows:
            raise ApiError(404, "找不到這個策略")
        return code

    def _read_strategy(self, d, runs_by, lint_mode="full"):
        return self.rows[d]


@pytest.fixture
def site(tmp_path):
    (tmp_path / "strategies").mkdir()
    srv = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SEGS,
                      symbols={"EURUSD": config.symbol("EURUSD")}, registry={}, strategies_dir=tmp_path / "strategies",
                      gen=None, token="tok",
                      console_opts={"roadmap_path": config.ROOT / "config" / "roadmap.yaml", "holdout_log": tmp_path / "h",
                                    "validation_log": tmp_path / "v", "cache_dir": tmp_path / "cache", "settings": {},
                                    "git_root": tmp_path, "bridge_state": tmp_path / "status.json", "live_dir": tmp_path / "live"})
    con = FakeConsole()
    default_dir = srv.live_mounts.store.dir
    store = MountStore(tmp_path / "mounts")
    srv.live_mounts = LiveMounts(con, store, root=ROOT, pipelines_fn=lambda: PIPES, tradable_fn=lambda: TRADABLE,
                                 holdout_fn=fake_holdout, shadow_fn=fake_shadow)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield {"srv": srv, "con": con, "store": store, "dir": tmp_path / "mounts", "default_dir": default_dir,
           "tmp": tmp_path}
    srv.shutdown()
    srv.jobs.shutdown()
    srv.server_close()


def req(srv, method, path, body=None, token="tok"):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    headers = {"Host": f"127.0.0.1:{srv.server_address[1]}"}
    data = None
    if method == "POST":
        data = json.dumps(body if body is not None else {}).encode()
        headers.update({"Content-Type": "application/json", "Content-Length": str(len(data))})
        if token:
            headers["X-FX-Token"] = token
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse()
    out = json.loads(r.read())
    c.close()
    return r.status, out


def test_overview_lists_only_real_accounts_and_candidates(site):
    st, d = req(site["srv"], "GET", "/api/live-mounts")
    assert st == 200
    assert [a["id"] for a in d["accounts"]] == ["fxcm-usdreal03"]
    assert d["accounts"][0]["workstation_label"] == "辦公室工作站"
    assert sorted(c["strategy"] for c in d["candidates"]) == ["good"]     # 舊制通過沒過第二輪，不是候選


def test_mount_flow_end_to_end(site):
    srv = site["srv"]
    body = {"strategy": "good", "account": "fxcm-usdreal03"}
    assert req(srv, "POST", "/api/live-mounts/mount", body, token=None)[0] == 403
    assert req(srv, "POST", "/api/live-mounts/mount", body, token="wrong")[0] == 403
    st, out = req(srv, "POST", "/api/live-mounts/mount", body)
    assert st == 200, out
    mid = out["mount"]["id"]
    assert out["mount"]["version"] == 2 and out["mount"]["workstation"] == "windows-office"
    saved = json.loads((site["dir"] / "mounts.json").read_text())
    assert [m["strategy"] for m in saved["mounts"]] == ["good"]
    assert req(srv, "POST", "/api/live-mounts/mount", body)[0] == 409
    st, d = req(srv, "GET", "/api/live-mounts?account=fxcm-usdreal03")
    assert [m["strategy"] for m in d["mounts"]] == ["good"] and d["mounts"][0]["eligible_now"]
    assert [c["strategy"] for c in d["candidates"] if not c["mounted"]] == []
    st, v = req(srv, "GET", "/api/live-mounts/strategy/good")
    assert st == 200 and v["eligible"] and v["mounted_on"][0]["account"] == "fxcm-usdreal03"
    assert req(srv, "POST", f"/api/live-mounts/{mid}/pause")[1]["mount"]["state"] == "paused"
    assert req(srv, "POST", f"/api/live-mounts/{mid}/resume")[1]["mount"]["state"] == "active"
    assert req(srv, "POST", f"/api/live-mounts/{mid}/unmount")[0] == 200
    assert req(srv, "GET", "/api/live-mounts")[1]["accounts"][0]["n_mounts"] == 0
    assert req(srv, "POST", f"/api/live-mounts/{mid}/unmount")[0] == 404


def test_mount_rejects_demo_unknown_and_ineligible(site):
    srv = site["srv"]
    st, out = req(srv, "POST", "/api/live-mounts/mount", {"strategy": "good", "account": "fxcm-usddemo02"})
    assert st == 400 and "真倉" in out["error"]
    assert req(srv, "POST", "/api/live-mounts/mount", {"strategy": "good", "account": "nope"})[0] == 400
    st, out = req(srv, "POST", "/api/live-mounts/mount", {"strategy": "bad", "account": "fxcm-usdreal03"})
    assert st == 409 and "通過首輪篩選" in out["error"]
    assert req(srv, "POST", "/api/live-mounts/mount", {"strategy": "ghost", "account": "fxcm-usdreal03"})[0] == 404
    assert not (site["dir"] / "mounts.json").exists()


def test_resume_rechecks_eligibility_and_version(site):
    srv, con = site["srv"], site["con"]
    mid = req(srv, "POST", "/api/live-mounts/mount", {"strategy": "good", "account": "fxcm-usdreal03"})[1]["mount"]["id"]
    req(srv, "POST", f"/api/live-mounts/{mid}/pause")
    con.rows["good"] = row(lifecycle="eliminated")
    st, out = req(srv, "POST", f"/api/live-mounts/{mid}/resume")
    assert st == 409 and "不合資格" in out["error"]
    con.rows["good"] = row(version=3)
    st, out = req(srv, "POST", f"/api/live-mounts/{mid}/resume")
    assert st == 409 and "v3" in out["error"]
    mounts = req(srv, "GET", "/api/live-mounts")[1]["mounts"]
    assert mounts[0]["state"] == "paused" and not mounts[0]["eligible_now"] and "v3" in mounts[0]["issues"][0]


def test_mounted_account_stays_visible_when_feed_disappears(site):
    srv, con = site["srv"], site["con"]
    req(srv, "POST", "/api/live-mounts/mount", {"strategy": "good", "account": "fxcm-usdreal03"})
    con.sources = []
    accounts = req(srv, "GET", "/api/live-mounts")[1]["accounts"]
    assert [(a["id"], a["known"], a["n_mounts"]) for a in accounts] == [("fxcm-usdreal03", False, 1)]
    st, out = req(srv, "POST", "/api/live-mounts/mount", {"strategy": "legacy", "account": "fxcm-usdreal03"})
    assert st == 400                                         # 行情不在時不能再掛新的


# ── 守衛：掛載不接下單路徑 ──────────────────────────────
def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            out.add(("." * node.level) + (node.module or ""))
            out.update(("." * node.level) + (node.module or "") + "." + a.name for a in node.names)
        elif isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
    return out


@pytest.mark.parametrize("rel", ["src/fx/live/mounts.py", "src/fx/web/live_mounts.py"])
def test_mount_modules_do_not_reach_the_order_path(rel):
    banned = ("gateway", "gateway_http", "order_mt4", "routing", "risk_gate", "sim_broker", "drill", "target_book")
    hits = [m for m in _imports(ROOT / rel) if any(m.split(".")[-1] == b or f".{b}." in m + "." for b in banned)]
    assert hits == []


def test_mounting_leaves_routing_and_settings_untouched(site):
    files = [ROOT / "config" / "live_routing.yaml", ROOT / "config" / "settings.yaml"]
    before = [hashlib.sha256(f.read_bytes()).hexdigest() for f in files]
    mid = req(site["srv"], "POST", "/api/live-mounts/mount", {"strategy": "good", "account": "fxcm-usdreal03"})[1]["mount"]["id"]
    req(site["srv"], "POST", f"/api/live-mounts/{mid}/pause")
    assert [hashlib.sha256(f.read_bytes()).hexdigest() for f in files] == before
    assert {p.name for p in site["dir"].iterdir()} == {"mounts.json", "events.jsonl"}


# ── 頁面 ────────────────────────────────────────────────
OVERVIEW = {
    "accounts": [{"id": "fxcm-usdreal03", "server": "FXCM-USDReal03", "workstation": "windows-office",
                  "workstation_label": "辦公室工作站", "state": "online", "state_label": "EA 在線", "known": True, "n_mounts": 2}],
    "mounts": [
        {"id": "m000000000001", "strategy": "good", "version": 2, "symbol": "EURUSD", "timeframe": "H1", "state": "active",
         "mounted_at": "2026-12-10T00:00:00+00:00", "eligible_now": True, "issues": []},
        {"id": "m000000000002", "strategy": "stale", "version": 1, "symbol": "XAUUSD", "timeframe": "H4", "state": "paused",
         "mounted_at": "2026-12-10T00:00:00+00:00", "eligible_now": False, "issues": ["策略已升到 v2，掛載的是 v1"]}],
    "candidates": [{"strategy": "legacy", "version": 1, "symbol": "XAUUSD", "timeframe": "H1", "shadow_pipelines": ["p"], "mounted": False}],
    "history": [],
}


def test_real_page_dom():
    run_dom("common.js", "real.js", code=r'''
FX.setTitle = () => {};
FX.fmtTime = () => "time";
const posts = [];
FX.get = async () => (''' + json.dumps(OVERVIEW, ensure_ascii=False) + r''');
FX.post = async (path, body) => { posts.push(path); return {}; };
window.confirm = () => true;
const root = document.createElement("main");
FX.views.real(root, new URLSearchParams(""));
await new Promise(setImmediate); await new Promise(setImmediate);
const text = root.textContent;
assert.ok(text.includes("不會對真倉送出任何指令"));
assert.ok(text.includes("辦公室工作站") && text.includes("good") && text.includes("已暫停"));
assert.ok(text.includes("策略已升到 v2"));
const buttons = [...root.querySelectorAll("button")];
const label = (b) => b.textContent;
assert.ok(buttons.some((b) => label(b) === "暫停") && buttons.filter((b) => label(b) === "卸下").length === 2);
const resume = buttons.find((b) => label(b) === "恢復");
assert.ok(resume && resume.disabled, "不合資格的掛載不能恢復");
const mountBtn = buttons.find((b) => label(b) === "掛載到這個終端");
assert.ok(mountBtn && !mountBtn.disabled);
buttons.find((b) => label(b) === "卸下").click();
await new Promise(setImmediate);
assert.deepStrictEqual(posts, ["/api/live-mounts/m000000000001/unmount"]);
assert.ok(!text.includes("/api/"));
''')


def test_strategy_mount_panel_dom():
    run_dom("common.js", "real.js", code=r'''
const views = {
  ok: { eligible: true, version: 2, checks: [{ ok: true, label: "已凍結且之後沒有改動", detail: "凍結 v2" }], mounted_on: [],
        accounts: [{ id: "fxcm-usdreal03", server: "FXCM-USDReal03", workstation_label: "辦公室工作站", known: true }] },
  no: { eligible: false, version: 1, checks: [{ ok: false, label: "當前版本通過篩選", detail: "未篩選" }], mounted_on: [],
        accounts: [{ id: "fxcm-usdreal03", server: "FXCM-USDReal03", workstation_label: "辦公室工作站", known: true }] },
};
FX.get = async (path) => views[path.split("/").pop()];
for (const [code, enabled] of [["ok", true], ["no", false]]) {
  const host = document.createElement("div");
  await FX.liveMountPanel(host, code);
  const btn = [...host.querySelectorAll("button")].find((b) => b.textContent === "掛載到真倉");
  assert.ok(btn, "有掛載按鈕");
  assert.strictEqual(!btn.disabled, enabled);
  assert.ok(host.textContent.includes(enabled ? "不會對真倉送出任何指令" : "還不合資格"));
}
''')


def test_workstation_table_from_settings_and_longest_prefix():
    table = {"fxcm-usdreal03": "windows-office", "fxcm-usdreal03-i-af33": "office-two"}
    assert workstation_of("fxcm-usdreal03-i-af33", table) == "office-two"
    assert workstation_of("fxcm-usdreal03-i-af33-x", table) == "office-two"
    assert workstation_of("fxcm-usdreal03-other", table) == "windows-office"
    assert workstation_of("fxcm-usdreal039", table) is None
    assert workstation_of("anything", {}) is None


def test_mount_dir_follows_the_instance_data_dir(site, monkeypatch):
    monkeypatch.delenv("FX_LIVE_MOUNTS_DIR", raising=False)
    assert site["default_dir"] == site["tmp"] / "data" / "live_mounts"
    assert ROOT not in site["default_dir"].parents


def test_corrupt_registry_reports_the_reason(site):
    site["dir"].mkdir(parents=True, exist_ok=True)
    (site["dir"] / "mounts.json").write_text("{bad", encoding="utf-8")
    for path in ("/api/live-mounts", "/api/live-mounts/strategy/good"):
        st, out = req(site["srv"], "GET", path)
        assert st == 500 and "掛載記錄讀不出來" in out["error"], (path, out)


def test_overview_returns_tradable_symbols_for_the_rules_text(site):
    st, d = req(site["srv"], "GET", "/api/live-mounts")
    assert st == 200 and d["tradable"] == sorted(TRADABLE)



def test_legacy_mount_is_reserved_under_station_id_and_preserves_record(site):
    srv = site["srv"]
    body = {"strategy": "good", "account": "fxcm-usdreal03"}
    status, first = req(srv, "POST", "/api/live-mounts/mount", body)
    assert status == 200
    mid = first["mount"]["id"]
    assert req(srv, "POST", f"/api/live-mounts/{mid}/pause")[0] == 200
    before = (site["dir"] / "mounts.json").read_bytes()
    site["con"].sources = [
        {"id": "windows-office", "server": "FXCM-USDReal03", "workstation": "windows-office"},
        {"id": "windows-mt4", "server": "FXCM-USDReal04", "workstation": "windows-mt4"},
    ]
    status, detail = req(srv, "GET", "/api/live-mounts/strategy/good")
    assert status == 200 and detail["mounted_on"] == [
        {"id": mid, "account": "windows-office", "version": 2, "state": "paused"}]
    updated = {**body, "account": "windows-office"}
    assert req(srv, "POST", "/api/live-mounts/mount", updated)[0] == 409
    assert (site["dir"] / "mounts.json").read_bytes() == before
    assert req(srv, "POST", "/api/live-mounts/mount", {**body, "account": "windows-mt4"})[0] == 200
    assert req(srv, "POST", f"/api/live-mounts/{mid}/resume")[0] == 200
    assert req(srv, "POST", f"/api/live-mounts/{mid}/unmount")[0] == 200
    assert req(srv, "POST", "/api/live-mounts/mount", updated)[0] == 200


def test_alias_duplicate_check_happens_in_store(tmp_path):
    store = MountStore(tmp_path)
    store.mount(**mount_kw(account="legacy"))
    with pytest.raises(MountError) as exc:
        store.mount(**mount_kw(account="current"), alias_accounts={"legacy"})
    assert exc.value.status == 409 and len(store.list()) == 1


@pytest.mark.parametrize("office_first", [True, False])
def test_shared_broker_server_keeps_legacy_mount_on_recorded_device(site, office_first):
    srv = site["srv"]
    st, out = req(srv, "POST", "/api/live-mounts/mount", {"strategy": "good", "account": "fxcm-usdreal03"})
    assert st == 200
    saved = (site["dir"] / "mounts.json").read_bytes()
    devices = ["windows-office", "windows-mt4"]
    if not office_first:
        devices.reverse()
    site["con"].sources = [{"id": ws, "workstation": ws, "server": "FXCM-USDReal03"} for ws in devices]
    view = req(srv, "GET", "/api/live-mounts")[1]
    assert {a["id"]: a["n_mounts"] for a in view["accounts"]} == {"windows-office": 1, "windows-mt4": 0}
    assert req(srv, "GET", "/api/live-mounts?account=windows-mt4")[1]["mounts"] == []
    # The office disappears. Its existing mount may not follow the server to the home machine.
    site["con"].sources = [s for s in site["con"].sources if s["id"] == "windows-mt4"]
    view = req(srv, "GET", "/api/live-mounts")[1]
    assert {a["id"]: a["n_mounts"] for a in view["accounts"]} == {"fxcm-usdreal03": 1, "windows-mt4": 0}
    assert (site["dir"] / "mounts.json").read_bytes() == saved
