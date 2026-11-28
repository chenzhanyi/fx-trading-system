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
        gates: { "1": { status: "pass" }, "2": { status: "not_reached" }, A4: { status: "not_applicable" },
          correlation: { status: "statistical_fail" }, A5: { status: "future_gate_status" } } },
    ],
    gen: [
      { code: "g1", name: "可重新生成策略", state: "skipped", state_label: "可重新生成（COT 已接入）", updated: stamp },
      { code: "g2", name: "等裁定策略", state: "awaiting_ruling", state_label: "等裁定（2 題，其中必答 1）", updated: stamp },
      { code: "g3", name: "已知狀態策略", state: "awaiting_ruling", updated: stamp },
      { code: "g4", name: "未來狀態策略", state: "future_state", updated: stamp },
      { code: "g5", name: "空標籤策略", state: "future_empty", state_label: "", updated: stamp },
      { code: "g6", name: "原始狀態標籤策略", state: "future_state", state_label: "future_state", updated: stamp },
      { code: "g7", name: "可凍結策略", state: "freezable", updated: stamp },
      { code: "g8", name: "同值中文狀態策略", state: "等候人工覆核", state_label: "等候人工覆核", updated: stamp },
      { code: "g9", name: "空白標籤策略", state: "future_blank", state_label: "  \t ", updated: stamp },
      { code: "g10", name: "不同原始標籤策略", state: "future_state", state_label: "future_label", updated: stamp },
      { code: "g11", name: "已知狀態空標籤策略", state: "awaiting_ruling", state_label: "", updated: stamp },
      { code: "g12", name: "大寫原始狀態標籤策略", state: "FUTURE_STATE", state_label: "FUTURE_STATE", updated: stamp },
      { code: "g13", name: "混合大小寫原始狀態標籤策略", state: "Future_State", state_label: "Future_State", updated: stamp },
      { code: "g14", name: "已知狀態空白標籤策略", state: "awaiting_ruling", state_label: "  \t ", updated: stamp },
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
    { decision_id: "d3", channel: "alpha", phase: "future_phase", first_reason: "FUTURE_RISK_REASON" },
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
  "/api/risk/account/decision/d3": { decision: { decision_id: "d3", channel: "alpha", phase: "future_phase", first_reason: "FUTURE_RISK_REASON" } },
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
const genBadgeByCode = (node, code) => {
  const row = walk(node).find((child) => child.tagName === "li" && walk(child).some((link) =>
    link.tagName === "a" && link.attrs.href === "#/gen/" + encodeURIComponent(code)));
  return row && walk(row).find((child) => child.attrs?.class?.split(" ").includes("badge"));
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
  const futureDecision = walk(risk).find((child) => child.tagName === "details" && child.attrs?.class?.includes("risk-decision") && text(child).includes("d3"));
  if (futureDecision) { futureDecision.open = true; futureDecision.listeners.toggle(); await new Promise(setImmediate); }
  const futureDecisionDetail = futureDecision ? text(futureDecision.childNodes[1]) : "";
  fixtures["/api/risk/account?page=1&page_size=25"] = freshRisk;
  const riskFresh = await render("risk");
  const shadow = await render("shadow");
  const batchProjection = FX.projectionPanel("批次投影", { cards: [{ batch_id: "main:001", state: "fault",
    state_label: "halted", reason_code: "BATCH_HALTED", round: "first" }] });
  const workProjection = FX.projectionPanel("受控作業", { cards: [
      { id: "gen", state: "normal", state_label: "生成作業的人類可讀說明" },
      { id: "stale-card", title: "過舊投影", state: "stale", state_label: "來源標籤" },
    ], rounds: [{ round_id: "r1", state: "awaiting_ruling", state_label: "篩選輪次的人工標籤", as_of: stamp }], current: [
    ...["sheet", "ruling", "impl", "verify", "review", "freeze"].map((step) => ({ code: step, kind: "generation", status: "running", running_step: step })),
  ], awaiting_human: [{ code: "awaiting-test", kind: "generation", questions: 2, required: 1 }], source_errors: {
      generation: { message: "來源讀取失敗" }, gen: { message: "別名來源讀取失敗" }, screen: { message: "篩選來源讀取失敗" },
      pregate: { message: "預檢來源讀取失敗" }, shadow: { message: "影子來源讀取失敗" },
      scheduler: { message: "排程來源讀取失敗" }, admission: { message: "受理來源讀取失敗" },
      overview: { message: "總覽來源讀取失敗" }, system: { message: "系統來源讀取失敗" },
      batches: { message: "批次來源讀取失敗" }, work: { message: "作業來源讀取失敗" },
      screen_jobs: { message: "篩選任務來源讀取失敗" }, shadow_routes: { message: "路由來源讀取失敗" },
      risk: { message: "風控來源讀取失敗" }, offnetwork: { message: "網路來源讀取失敗" },
    } });
  const secondRoundProjection = FX.projectionPanel("批次", { cards: [{ batch_id: "main:002", state: "tracking",
    kind: "main", phase: "generation", second_round: { tracked: 3, state_counts: {
      identity_incomplete: 1, family_not_registered: 1, shadow_identity_ambiguous: 1,
      shadow_registration_time_unverified: 1, shadow_mature_for_full_qualification: 1,
      native_entry_started: 1, complete: 1, deferred_development_work: 1, cancelled_by_operator: 1,
      waiting_shadow_minimum_months: 3, future_projection_state: 2,
    } } }] });
  const phaseLabels = ["verify_lint", "verify_prepare", "verify_parameters", "verify_full_run_1", "verify_cut_points", "verify_full_run_2", "verify_truncation", "verify_write_record", "sample", "review_prepare", "review_calc", "review_conclusion"]
    .map((phase) => text(FX.projectionPanel("階段", { cards: [{ id: "gen", state: "normal" }], current: [{ code: phase, current_phase: phase, status: "running" }] })));
  const agents = { a: { name: "Agent", provider: "codex", model: "o3", available: false }, b: { name: "Only name" }, c: { name: "Only status", available: false } };
  const agentOptions = FX.genTool.agentOptions(agents, "a").map((option) => text(option));
  const chosenUnavailableOption = FX.genTool.agentOptions(agents, "c").map((option) => text(option));
  const genCodes = ["g1", "g2", "g3", "g4", "g5", "g6", "g7", "g8", "g9", "g10", "g11", "g12", "g13", "g14"];
  console.log(JSON.stringify({ overview: text(overview), validationRowPass, validationRowFail, decisionSummary, decisionDetail,
    futureDecisionSummary: futureDecision ? text(futureDecision.firstChild) : "", futureDecisionDetail,
    genBadges: genCodes.map((code) => {
      const badge = genBadgeByCode(overview, code);
      return badge ? text(badge) : null;
    }),
    genBadgeClasses: genCodes.map((code) => {
      const badge = genBadgeByCode(overview, code);
      return badge ? badge.attrs.class.split(" ") : null;
    }),
    risk: text(risk), riskFresh: text(riskFresh), shadow: text(shadow),
    agentOptions, chosenUnavailableOption, batchProjection: text(batchProjection),
    workProjection: text(workProjection), workProjectionBadges: badges(workProjection), secondRoundProjection: text(secondRoundProjection), phaseLabels,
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
    assert "已預約" in rendered["risk"]
    assert "future_phase" in rendered["futureDecisionSummary"]
    assert "FUTURE_RISK_REASON" in rendered["risk"]
    assert "future_phase" in rendered["futureDecisionDetail"] and "FUTURE_RISK_REASON" in rendered["futureDecisionDetail"]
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
    assert "A5（future_gate_status）" in rendered["overview"]
    assert rendered["genBadges"] == ["可重新生成（COT 已接入）", "等裁定（2 題，其中必答 1）", "等待裁定", "未知", "未知", "未知", "可凍結", "等候人工覆核", "未知", "未知", "等待裁定", "未知", "未知", "等待裁定"]
    assert "unknown" in rendered["genBadgeClasses"][0] and "warn" in rendered["genBadgeClasses"][1]
    assert "awaiting_ruling" not in rendered["overview"] and "future_state" not in rendered["overview"]
    assert "future_label" not in rendered["overview"]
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
    assert all(step in rendered["workProjection"] for step in ("寫規則單", "併入裁定", "寫實現", "重新校驗", "抽查", "凍結"))
    assert all(phase in " ".join(rendered["phaseLabels"]) for phase in ("檢查規則單", "準備校驗", "檢查參數", "首次完整回測", "準備截斷點", "第二次完整回測", "截斷驗證", "寫入校驗記錄", "平台抽樣", "準備核算腳本", "平台核算", "生成抽查結論"))
    assert "策略生成" in rendered["workProjection"]
    assert "生成作業的人類可讀說明" in rendered["workProjection"]
    assert "來源標籤" in rendered["workProjection"] and "篩選輪次的人工標籤" in rendered["workProjection"]
    assert "fault" in rendered["workProjectionBadges"]["資料過舊"]
    assert "等待裁定" in rendered["workProjection"] and "1/2 題必答" in rendered["workProjection"]
    assert "生成作業狀態：來源讀取失敗" in rendered["workProjection"]
    assert "生成作業狀態：別名來源讀取失敗" in rendered["workProjection"]
    assert "未知：" not in rendered["workProjection"]
    assert all(source in rendered["workProjection"] for source in ("頻率預檢", "影子作業狀態", "排程狀態", "入場狀態", "總覽狀態", "系統", "批次作業", "受控作業", "篩選任務", "影子行情路由", "帳戶風控", "家中網路狀態"))
    assert "等待影子滿最低月數 3" in rendered["secondRoundProjection"]
    assert "主批次 · 策略生成" in rendered["secondRoundProjection"]
    assert all(label in rendered["secondRoundProjection"] for label in ("身分資料不完整", "家族未註冊", "影子身分不唯一", "影子註冊時間未確認", "影子觀測已成熟"))
    assert all(label in rendered["secondRoundProjection"] for label in ("原生入場已開始", "已完成", "等待開發作業完成", "操作員已取消"))
    assert "future_projection_state 2" in rendered["secondRoundProjection"]
    assert all(rendered["controls"])
