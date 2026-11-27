"""DOM-level regressions for the M5 overview, risk and shadow views."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from test_console import DOM_SHIM


JS_DIR = Path(__file__).parents[1] / "src/fx/web/static/js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_m5_views_render_actual_gate_risk_and_shadow_source_evidence(tmp_path):
    shim = DOM_SHIM.replace("add: (c) => {}", "add: (c) => { this.attrs.class = ((this.attrs.class || '') + ' ' + c).trim(); }")
    scripts = [shim, *[(JS_DIR / name).read_text(encoding="utf-8")
                       for name in ("common.js", "overview.js", "risk.js", "shadow.js")]]
    scripts.append(r'''
Object.defineProperties(El_.prototype, {
  firstElementChild: { get() { return this.childNodes.find((node) => node.nodeType === 1); } },
  lastChild: { get() { return this.childNodes.at(-1); } },
});
El_.prototype.querySelectorAll = () => [];
El_.prototype.querySelector = () => null;
El_.prototype.addEventListener = function (type, callback) { this.listeners ||= {}; this.listeners[type] = callback; };
Object.defineProperty(El_.prototype, "isConnected", { get() { return true; } });
El_.prototype.insertBefore = function (node, next) {
  this.childNodes.splice(this.childNodes.indexOf(next), 0, node);
  node.parentNode = this;
};

const stamp = "2026-11-27T00:00:00Z";
const overviewData = {
  now: stamp, attention: [], roadmap: { stages: [] }, data: {}, segments: {}, gen: { enabled: false },
  strategies: { total: 0, lifecycle: ["passed", "eliminated", "frozen"].map((key) => ({ key, n: 0 })) },
  usage: { holdout: { count: 0 }, validation: { count: 1, last: { time: stamp, strategy: "驗證策略", version: "v3", result: "通過" } } },
  recent: {
    runs: [{ run_id: "r", strategy_title: "完整回測策略名稱", ran_at: stamp }],
    screens: [
      { code: "s", name: "完整篩選策略名稱", state: "stale", version: 7, ruleset_id: "future_rule_set", stopped_at: "A2",
        gates: { A1: { name: "樣本門", status: "pass" }, A2: { name: "成本門", status: "fail" }, correlation: { status: "candidate" } } },
      { code: "v2", name: "兩輪策略", state: "current", version: 8, ruleset_id: "two_round_v2", rules_revision: 2,
        passed: false,
        gates: { A1: { name: "第一輪", status: "pass" }, A2: { name: "成本", status: "pass" }, A4: { status: "redundant" } } },
      { code: "legacy", name: "舊規則策略", state: "current", ruleset_id: "legacy_five_gate_v1", stopped_at: "5" },
      { code: "unversioned", name: "版本未記錄", state: "current", passed: true,
        gates: { "1": { status: "pass" }, "2": { status: "not_reached" }, A4: { status: "not_applicable" }, correlation: { status: "statistical_fail" } } },
    ],
    gen: [
      { code: "g1", name: "可凍結策略", state: "freezable", state_label: "錯誤覆蓋", updated: stamp },
      { code: "g2", name: "未來狀態策略", state: "future_state", state_label: "future_state", updated: stamp },
      { code: "g3", name: "等裁定策略", state: "awaiting_ruling", updated: stamp },
    ],
  },
};
const staleRisk = {
  account: { state: "stale", label: "資料過舊", reason_code: "RISK_ACCOUNT_STALE", as_of: stamp, freshness_age_seconds: 500 },
  snapshot: { ready: true, halted: false, current_reservations: {}, historical_reservations: { old: { state: "open" } } },
  decisions: { items: [
    { decision_id: "d", channel: "alpha", phase: "reserved", first_reason: "max_drawdown",
      first_reason_label: "觸及峰值回撤全停線" },
    { decision_id: "d2", channel: "alpha", phase: "filled" },
  ], page: 1, pages: 2, total: 26 },
};
const freshRisk = {
  account: { state: "normal", label: "正常", reason_code: "RISK_ACCOUNT_CURRENT", as_of: stamp, freshness_age_seconds: 1 },
  snapshot: { ready: false, halted: true },
  decisions: { items: [], page: 1, pages: 0, total: 0 },
};
const pipeline = {
  id: "p1", strategy: "demo", strategy_title: "完整影子策略名稱", state: "normal", current_source: "backup-feed",
  last_source: "backup-feed", last_qualified_m1_at: stamp,
  cost: { estimated_quote: { spread_pips: 1.4, provenance: "frozen_gap_profile_estimated_cost", ask_rule: "frozen_gap_profile", backfill: true } },
  failover: { primary: "primary-feed", backup: "backup-feed", state: "backup", current_source: "backup-feed" },
};
const measuredPipeline = { ...pipeline, id: "p2", cost: { measured_quote: {
  spread_pips: 1.2, provenance: "canonical_source_view", ask_rule: "live_avg", backfill: false,
} } };
const fixtures = {
  "/api/overview": overviewData,
  "/api/projection/overview": { panels: {} },
  "/api/risk/account?page=1&page_size=25": staleRisk,
  "/api/risk/account/decision/d2": { decision: { decision_id: "d2", channel: "alpha", phase: "filled" } },
  "/api/shadow": [{ config: { id: "p1", strategy: "demo", version: 2, symbol: "EURUSD", timeframe: "M5", source: "primary-feed" },
    status: { state: "current", as_of: stamp }, offnetwork: true }],
  "/api/shadow/workers": null,
  "/api/shadow/_auto": null,
  "/api/projection/shadow": { panels: { shadow: { cards: [{ id: "shadow", state: "normal" }], pipelines: [pipeline, measuredPipeline],
    counts: { normal: { count: 1, ids: ["p1"] } } } } },
};
FX.setTitle = () => {};
FX.livePanel = () => FX.h("div");
FX.fmtTime = (value) => value || "—";
FX.get = async (path) => {
  if (!Object.hasOwn(fixtures, path)) throw new Error("Unexpected fixture request: " + path);
  return fixtures[path];
};
FX.post = () => { throw new Error("Rendering must not send a POST"); };
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const walk = (node) => [node, ...(node.childNodes || []).flatMap(walk)];
const text = (node) => walk(node).filter((child) => child.nodeType === 3).map((child) => child.data).join("");
const validationRowText = (main) => text(walk(main).find((child) => child.tagName === "div" && child.attrs?.class === "small muted" && text(child).includes("驗證策略")) || main);
const hasLink = (node, href) => walk(node).some((child) => child.tagName === "a" && child.attrs.href === href);
const hasControl = (node, type) => walk(node).some((child) => child.tagName === type);
const badges = (node) => Object.fromEntries(walk(node)
  .filter((child) => child.attrs?.class?.split(" ").includes("badge"))
  .map((child) => [text(child), child.attrs.class.split(" ")]));
const badgeByCode = (node, code) => {
  const row = walk(node).find((child) => child.tagName === "li" && text(child).includes(code));
  const badge = row && walk(row).find((child) => child.attrs?.class?.split(" ").includes("badge"));
  return badge ? text(badge) : null;
};
async function render(page) {
  const main = document.createElement("main");
  FX.views[page](main);
  await new Promise(setImmediate);
  return main;
}
(async () => {
  const overview = await render("overview");
  const validationRowPass = validationRowText(overview);
  overviewData.usage.validation.last.result = "不通過";
  const overviewFail = await render("overview");
  const validationRowFail = validationRowText(overviewFail);
  const risk = await render("risk");
  const decision = walk(risk).find((child) => child.tagName === "details" && child.attrs?.class?.includes("risk-decision") && text(child).includes("d2"));
  const decisionSummary = decision ? text(decision.firstChild) : "";
  if (decision) { decision.open = true; decision.listeners.toggle(); await new Promise(setImmediate); }
  const decisionDetail = decision ? text(decision.childNodes[1]) : "";
  fixtures["/api/risk/account?page=1&page_size=25"] = freshRisk;
  const riskFresh = await render("risk");
  const shadow = await render("shadow");
  const batchProjection = FX.projectionPanel("批次投影", { cards: [{ batch_id: "main:001", state: "fault",
    state_label: "halted", reason_code: "BATCH_HALTED", round: "first" }] });
  const agents = { a: { name: "Agent", provider: "codex", model: "o3", available: false }, b: { name: "Only name" }, c: { name: "Only status", available: false } };
  const agentOptions = FX.genTool.agentOptions(agents, "a").map((option) => text(option));
  const chosenUnavailableOption = FX.genTool.agentOptions(agents, "c").map((option) => text(option));
  console.log(JSON.stringify({ overview: text(overview), validationRowPass, validationRowFail, decisionSummary, decisionDetail, genBadges: ["g1", "g2", "g3"].map((code) => badgeByCode(overview, code)), risk: text(risk), riskFresh: text(riskFresh), shadow: text(shadow),
    agentOptions, chosenUnavailableOption, batchProjection: text(batchProjection),
    riskBadges: badges(riskFresh),
    controls: [hasLink(overview, "#/run/r"), hasControl(risk, "button"), hasControl(risk, "summary"), hasLink(shadow, "#/shadow/p1")] }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
''')
    script = tmp_path / "view_status.js"
    script.write_text("\n".join(scripts), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    rendered = json.loads(result.stdout)
    assert rendered["validationRowPass"] == "最近一次 2026-11-27T00:00:00Z · 驗證策略 v3 · 通過"
    assert rendered["validationRowFail"] == "最近一次 2026-11-27T00:00:00Z · 驗證策略 v3 · 不通過"
    assert "已處理成交，待確認" in rendered["decisionSummary"]
    assert "filled" not in rendered["decisionSummary"] and "未知" not in rendered["decisionSummary"]
    assert "已處理成交，待確認" in rendered["decisionDetail"]
    assert "filled" not in rendered["decisionDetail"] and "未知" not in rendered["decisionDetail"]
    assert "通過：樣本門" in rendered["overview"]
    assert "未通過：成本門" in rendered["overview"]
    assert "停止於：成本門" in rendered["overview"]
    assert "規則版本未知" in rendered["overview"] and "future_rule_set" not in rendered["overview"]
    assert "兩輪制 v2" in rendered["overview"] and "修訂 2" in rendered["overview"]
    assert "門 A4（已去重淘汰）" in rendered["overview"]
    assert "門 correlation（已入選）" in rendered["overview"]
    assert "門 correlation（統計檢查未通過）" in rendered["overview"]
    assert "舊版規則 v1" in rendered["overview"] and "停止於：門 5" in rendered["overview"]
    assert "門結果未知" in rendered["overview"] and "五道門全過" not in rendered["overview"]
    assert "未到此門" in rendered["overview"] and "A4（不適用）" in rendered["overview"]
    assert rendered["genBadges"] == ["可凍結", "未知", "等待裁定"]
    assert "future_state" not in rendered["overview"]
    assert "Agent（codex · o3 · 不可用）" in rendered["agentOptions"]
    assert "Only name" in rendered["agentOptions"]
    assert "Only status（不可用）" in rendered["chosenUnavailableOption"]
    assert "完整回測策略名稱" in rendered["overview"] and "完整篩選策略名稱" in rendered["overview"]
    assert "觸及峰值回撤全停線" in rendered["risk"]
    assert "上次記錄的作業狀態" in rendered["risk"]
    assert "歷史預約記錄" in rendered["risk"] and "目前狀態待確認" in rendered["risk"]
    assert "資料新鮮" in rendered["riskFresh"] and "已停止入場" in rendered["riskFresh"]
    assert "ok" in rendered["riskBadges"]["資料新鮮"]
    assert "warn" in rendered["riskBadges"]["已停止入場"] and "ok" not in rendered["riskBadges"]["已停止入場"]
    assert "完整影子策略名稱" in rendered["shadow"]
    assert "目前來源 · backup-feed" in rendered["shadow"]
    assert "backup-feed · 2026-11-27T00:00:00Z" in rendered["shadow"]
    assert "來源 凍結缺口設定估算成本" in rendered["shadow"]
    assert "報價規則 凍結缺口報價規則" in rendered["shadow"]
    assert "M1 報價估算" in rendered["shadow"] and "點差 pip 1.40" in rendered["shadow"]
    assert "回補資料 開" in rendered["shadow"]
    assert "M1 點差實測" in rendered["shadow"] and "點差 pip 1.20" in rendered["shadow"]
    assert "來源 canonical_source_view" in rendered["shadow"]
    assert "報價規則 實時均值" in rendered["shadow"]
    assert "回補資料 關" in rendered["shadow"]
    assert "已停止待處理" in rendered["batchProjection"]
    assert "已停入場" not in rendered["batchProjection"]
    assert all(rendered["controls"])
