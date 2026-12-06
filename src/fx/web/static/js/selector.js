/* 策略排序頁：只讀取穩定度排序結果，不觸發任何回測或篩選。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const API = "/api/selector/stability";
  const METHODS = [
    { key: "top_k", label: "逐年重選前 k" }, { key: "fixed", label: "固定前 k" },
    { key: "equal_all", label: "全體平均" }, { key: "random_k", label: "隨機 k 中位數" },
  ];
  const num = (v, d = 2) => v == null ? "—" : FX.num(v, d);
  const pct = (v) => v == null ? "—" : FX.num(v * 100, 0) + "%";

  function rankingTable(report) {
    const rows = (report.ranking || []).slice().sort((a, b) => {
      const ra = a.rank == null ? 1 : 0, rb = b.rank == null ? 1 : 0;
      return ra - rb || (a.rank || 0) - (b.rank || 0);
    }).map((r) => ({ ...r, ...(r.metrics || {}) }));
    return FX.sortableTable([
      { key: "rank", label: "名次", num: true, sortable: false, fmt: (v) => v == null ? "—" : String(v) },
      { key: "code", label: "策略", sortable: false,
        fmt: (v) => h("a.mono", { href: "#/strategies/" + encodeURIComponent(v) }, v) },
      { key: "symbol", label: "品種", sortable: false },
      { key: "score", label: "穩定度", num: true, sortable: false, fmt: (v) => num(v, 3) },
      { key: "adjusted_score", label: "調整後", num: true, sortable: false, fmt: (v) => num(v, 3) },
      { key: "max_corr_with_picked", label: "最大相關", num: true, sortable: false, fmt: (v) => num(v, 2) },
      { key: "active_months", label: "有成交月數", num: true, sortable: false, fmt: (v) => v == null ? "—" : FX.num(v, 0) },
      { key: "positive_month_share", label: "盈利月占比", num: true, sortable: false, fmt: pct },
      { key: "positive_year_share", label: "盈利年占比", num: true, sortable: false, fmt: pct },
      { key: "reason", label: "說明", sortable: false },
    ], rows, { tableClass: "selector-ranking-table", rowClass: (r) => r.rank == null ? "muted" : "" });
  }

  function walkForward(wf) {
    if (!wf || !wf.ok) return h("p.notice", null, "無法做逐年檢驗：" + ((wf && wf.reason) || "資料不足"));
    const years = wf.years || [];
    const cell = (m, y) => (wf.methods?.[m]?.[String(y)]) || {};
    const rows = years.map((y) => {
      const row = { year: String(y) };
      for (const m of METHODS) {
        const c = cell(m.key, y);
        row[m.key] = c.mean_return;
        row[m.key + "_pos"] = c.positive_month_share;
      }
      return row;
    });
    const cols = [{ key: "year", label: "年份", sortable: false }];
    for (const m of METHODS) {
      cols.push({ key: m.key, label: m.label + "・月均報酬", num: true, sortable: false, fmt: (v) => num(v, 3) });
      cols.push({ key: m.key + "_pos", label: m.label + "・盈利月占比", num: true, sortable: false, fmt: pct });
    }
    return h("div", null, FX.sortableTable(cols, rows, { tableClass: "selector-wf-table" }),
      wf.verdict ? h("p", null, "結論：" + wf.verdict) : null);
  }

  function render(main, report, state) {
    FX.setTitle("策略排序");
    const reload = () => load(main, state);
    const modeSelect = h("select", { "aria-label": "候選範圍", onchange: (e) => { state.all = e.target.value === "1"; reload(); } },
      h("option", { value: "0", selected: !state.all }, "只看通過第一輪的策略"),
      h("option", { value: "1", selected: state.all }, "含未通過（研究用）"));
    const kSelect = h("select", { "aria-label": "挑選個數", onchange: (e) => { state.k = Number(e.target.value); reload(); } },
      [1, 2, 3, 4, 5].map((k) => h("option", { value: String(k), selected: state.k === k }, "前 " + k + " 名")));
    const head = h("section.panel", null,
      h("div.panel-head", null, h("div", null, h("h2", null, "策略排序"),
        h("p.small.muted", null, "分數只看比例與風險標準化後的數字，EURUSD 與 XAUUSD 可以直接比較；只用 2015–2020 調參段。")),
        h("button.btn.ghost", { type: "button", onclick: reload }, "重新整理")),
      ...(report.warnings || []).map((w) => h("p.notice", null, w)),
      h("div.toolbar", null, modeSelect, kSelect,
        h("span.small.muted", null, `候選 ${report.candidates || 0} 個` + ((report.skipped || []).length ? `，略過 ${report.skipped.length} 個` : ""))));
    const body = report.candidates
      ? h("section.panel", null, h("h3", null, "穩定度排名"), rankingTable(report))
      : h("section.panel", null, FX.empty("沒有候選策略", "目前沒有通過第一輪的策略，可切換到研究用檢視方法"));
    const wfPanel = report.candidates
      ? h("section.panel", null, h("h3", null, "逐年檢驗"),
        h("p.small.muted", null, "每年年初只用當時已有的數據排序，再看該年實際表現，與其他選法比較。"), walkForward(report.walk_forward))
      : null;
    FX.fill(main, head, body, wfPanel);
  }

  function load(main, state) {
    FX.clear(main).appendChild(FX.loading("讀取排序結果…"));
    FX.get(API + "?all=" + (state.all ? 1 : 0) + "&k=" + state.k).then((data) => render(main, data, state))
      .catch((error) => FX.clear(main).appendChild(FX.errorBox(error.message, () => load(main, state))));
  }
  FX.views.selector = function (main) { load(main, { all: false, k: 3 }); };
})();
