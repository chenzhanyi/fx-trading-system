/* Versioned regime view. The frozen regime.js remains available as read-only legacy UI. */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h, API = "/api/regime/status";
  const SESSION = { asia_only: "亞盤", asia_europe_overlap: "亞歐重疊", europe_only: "歐盤",
    europe_united_states_overlap: "歐美重疊", united_states_only: "美盤", off_session: "盤外", unknown: "未知" };
  const QUADRANT = { trend_strong_volatility_high: "趨勢強・高波動", trend_strong_volatility_low: "趨勢強・低波動",
    trend_weak_volatility_high: "趨勢弱・高波動", trend_weak_volatility_low: "趨勢弱・低波動",
    volatility_high: "高波動", volatility_low: "低波動", high: "高波動", low: "低波動", unlabeled: "未標記" };
  const title = (v) => ({ v1: "v1（九年）", v2: "v2（2015–2020）", v3: "v3（最後一次趨勢候選）", "v-final": "v-final（波動×時段終版）" }[v] || v);
  const val = (v, n = 3) => v == null ? "—" : FX.num(v, n);
  function nullComparisonText(value) {
    if (!value || typeof value !== "object") return "尚無比較產物";
    const format = (x) => {
      if (!x || typeof x !== "object") return "尚無數據";
      if (x.status !== "matched") return ({ input_hash_mismatch: "輸入 hash 不同", unavailable_frozen_v2_artifact: "凍結 v2 產物不可用", invalid_label_schema: "標籤格式無效" }[x.status] || "待比較");
      const pct = (n) => n == null ? "—" : FX.num(n * 100, 1) + "%";
      return `${FX.num(x.timestamp_count || 0, 0)} 個共同時間；v2 ${FX.num(x.v2_null_count || 0, 0)} 筆/${pct(x.v2_null_fraction)} → v3 ${FX.num(x.new_null_count || 0, 0)} 筆/${pct(x.new_null_fraction)}`;
    };
    const m15 = value.M15 || value.m15;
    const gold = value.XAUUSD_NY_17_first_H4 || value.xauusd_ny_17_first_h4;
    const h4 = value.H4_scheduled_open_common_keys || value.h4_scheduled_open_common_keys;
    return [`M15 ${format(m15)}`, h4 ? `H4 共通開市桶 ${format(h4)}` : null,
      gold ? `黃金 NY17 首 H4 ${format(gold)}` : null].filter(Boolean).join("；");
  }
  function load(host, state, version) {
    const generation = ++state.generation;
    state.requested = version;
    if (!state.data) FX.clear(host).appendChild(FX.loading("讀取市況產物…"));
    FX.get(API + "?version=" + encodeURIComponent(version)).then((data) => {
      if (state.dead || generation !== state.generation) return;
      state.data = data; state.observedAt = new Date();
      render(host, data, state);
    }).catch((error) => {
      if (state.dead || generation !== state.generation) return;
      if (state.data) {
        const select = host.querySelector(".regime-version-select");
        if (select) select.value = version === "default" ? state.data.version : version;
        FX.sourceFailure(host.querySelector(".regime-refresh-notice"), state.observedAt, "市況標記", error);
      } else FX.clear(host).appendChild(FX.errorBox(error.message, () => load(host, state, version)));
    });
  }
  function render(main, data, state) {
    const v = data.version, isFinal = v === "v-final", isV3 = v === "v3";
    const select = h("select.regime-version-select", { "aria-label": "市況版本", "data-focus-key": "regime:version", onchange: (e) => load(main, state, e.target.value) },
      ...["v1", "v2", "v3", "v-final"].map((x) => h("option", { value: x, selected: x === v }, title(x))));
    const header = h("section.panel", null,
      h("div.panel-head", null, h("div", null, h("h2", null, "市況標記"), h("p.small.muted", null, "只顯示既有標籤與報表產物。")),
        select, h("button.btn.ghost", { type: "button", "data-focus-key": "regime:refresh", onclick: () => load(main, state,
          state.requested === "default" ? "default" : state.requested || v) }, "重新整理")),
      h("div.toolbar", null, h("span.badge.ok", null, title(v)),
        h("span.badge." + (data.enabled ? "ok" : "warn"), null, data.enabled ? "標記已啟用" : "尚未啟用"),
        h("span.badge." + (data.report_enabled ? "ok" : "idle"), null, data.report_enabled ? "報表已啟用" : "報表尚未啟用"),
        (isV3 || v === "v2") ? h("span.badge." + (data.quality_status === "passed" ? "ok" : data.quality_status === "failed" ? "fault" : "warn"), null,
          data.quality_status === "passed" ? "品質門檻通過" : data.quality_status === "failed" ? "品質門檻未通過" : "品質證據待確認") : null,
        h("span.small.muted", null, `規則 ${data.ruleset_id || "—"} · hash ${(data.rules_hash || "").slice(0, 12) || "—"} `)),
      isFinal ? h("p.notice", null, "趨勢維度已永久退役；本版本只按波動高低與交易時段分組，不提供趨勢排名或 v4。") : null,
      v === "v2" && data.quality_status !== "passed" ? h("p.notice", null, data.quality_status === "failed" ? "v2 品質驗收不通過，不可作為已驗收推薦版本。" : "v2 品質報告尚未完成驗收。") : null,
      !data.enabled ? h("p.notice", null, "配置仍為停用狀態。") : null,
      h("p.small.muted", null, `標籤區間 ${String(data.interval?.start || "—").slice(0, 10)} 至 ${String(data.interval?.end_exclusive || "—").slice(0, 10)}（UTC，終點不含）。`));

    const symbols = Object.entries(data.symbols || {}).flatMap(([symbol, tfs]) => Object.entries(tfs || {}).filter(([tf]) => tf !== "H4").map(([timeframe, m]) => ({ symbol, timeframe, state: m?.state || "尚未產生", years: m?.years?.join("–") || "—", rows: m?.rows || 0 })));
    const labels = h("section.panel", null, h("h3", null, "標籤產物"), symbols.length ? FX.sortableTable([
      { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" }, { key: "state", label: "狀態" },
      { key: "years", label: "年份" }, { key: "rows", label: "筆數", num: true, fmt: (n) => FX.num(n, 0) },
    ], symbols, { focusScope: "regime:labels", sortKey: "symbol", asc: true }) : FX.empty("尚無標籤產物", "此頁不會觸發標記計算。"));

    const qualityRows = Object.values(data.quality_reports || {}).map((q) => ({
      symbol: q.symbol, passed: q.passed,
      ratio: q.future_metrics?.mean_ratio,
      difference: q.future_metrics?.mean_difference,
      auc: q.future_metrics?.mann_whitney_auc ?? q.future_metrics?.auc,
      strongN: q.future_metrics?.strong_count, weakN: q.future_metrics?.weak_count,
      gates: Object.entries(q.gates || {}).map(([key, okay]) => `${({ future_trend_separation: "趨勢區分", trend: "趨勢區分", segments: "H4 段長", h4_median_quadrant_run: "H4 段長", occupancy: "M15 象限佔比", m15_quadrant_occupancy: "M15 象限佔比" }[key] || key)}：${okay ? "通過" : "未通過"}`).join("／"),
      median: q.segment_length?.median_bars ?? q.h4_median_quadrant_run_bars,
      occupancy: q.quadrant_occupancy || {},
      occupancyText: Object.entries(q.quadrant_occupancy?.fractions || {}).map(([key, fraction]) =>
        `${QUADRANT[key] || key} ${fraction == null ? "—" : FX.num(fraction * 100, 1) + "%"}`).join("／"),
      nullComparison: q.v2_null_comparison || q.null_comparison || q.v2_v3_null_comparison || {},
    }));
    const quality = (isV3 || v === "v2") ? h("section.panel", null, h("h3", null, isV3 ? "v3 事前品質門檻與 v2 空標籤比較" : "價格品質摘要（v2）"),
      qualityRows.length ? FX.sortableTable([
        { key: "symbol", label: "品種", sortable: false }, { key: "passed", label: "整體", sortable: false, fmt: (x) => x ? "通過" : "未通過" },
        ...(isV3 ? [
          { key: "ratio", label: "趨勢 |t| 均值比（≥1.15）", sortable: false, num: true, fmt: (x) => val(x) },
          { key: "auc", label: "Mann–Whitney AUC（≥0.55）", sortable: false, num: true, fmt: (x) => val(x) },
          { key: "strongN", label: "strong 前瞻樣本（≥200）", sortable: false, num: true, fmt: (x) => val(x, 0) },
          { key: "weakN", label: "weak 前瞻樣本（≥200）", sortable: false, num: true, fmt: (x) => val(x, 0) },
          { key: "median", label: "H4 段長中位數（≥2）", sortable: false, num: true, fmt: (x) => val(x, 1) },
          { key: "gates", label: "逐項門檻（含 M15 各象限 5–70%）", sortable: false },
          { key: "occupancyText", label: "M15 各象限佔比（5–70%）", sortable: false },
          { key: "nullComparison", label: "v2／v3 空標籤", sortable: false, fmt: nullComparisonText },
        ] : [
          { key: "ratio", label: "未來 ER 均值比", sortable: false, num: true, fmt: (x) => val(x) },
          { key: "difference", label: "均值差", sortable: false, num: true, fmt: (x) => val(x) },
          { key: "median", label: "H4 象限段長中位數", sortable: false, num: true, fmt: (x) => val(x, 1) },
          ...Object.entries(qualityRows[0]?.occupancy || {}).map(([key]) => ({ key: "occ_" + key, label: (QUADRANT[key] || key) + " 佔比", sortable: false, num: true,
            fmt: (_x, row) => row.occupancy[key] == null ? "—" : FX.num(row.occupancy[key] * 100, 1) + "%" })),
          { key: "gates", label: "品質門檻", sortable: false },
        ]),
      ], qualityRows, { tableClass: "regime-version-quality", focusScope: "regime:quality" }) : FX.empty("品質證據尚未就緒", "需要兩個品種完整、且與目前規則及標籤產物綁定的品質報告。")) : null;

    const groupRows = (data.reports || []).flatMap((r) => (r.groups || []).map((g) => ({
      strategy: r.strategy, symbol: r.symbol, timeframe: r.timeframe,
      category: isFinal ? (g.volatility_level || g.volatility || g.quadrant) : g.quadrant,
      session: g.session, trade_count: g.trade_count, win_rate: g.win_rate,
      sufficient_sample: g.sufficient_sample, expectancy: g.weighted_expectancy_pips, drawdown: g.max_drawdown_pips,
    })));
    const filters = {};
    const controls = h("div.toolbar", null, ...[["strategy", "策略"], ["symbol", "品種"], ["timeframe", "週期"]].map(([key, label]) => {
      const values = [...new Set(groupRows.map((r) => r[key]).filter(Boolean))].sort();
      const el = h("select", { "aria-label": label, "data-focus-key": `regime:filter:${key}` }, h("option", { value: "" }, `全部${label}`), ...values.map((x) => h("option", { value: x }, x)));
      if (values.includes(state.filters[key])) el.value = state.filters[key];
      filters[key] = el; return el;
    }));
    const reportGrid = h("div");
    const cellGrid = h("div");
    // 單一策略的「波動 × 時段」方格（控制台計劃 P1-7）：每格成交數與期望值，樣本不足灰掉
    const SESSION_ORDER = ["asia_only", "asia_europe_overlap", "europe_only", "europe_united_states_overlap", "united_states_only", "off_session"];
    function drawCells(strategy, shown) {
      FX.clear(cellGrid);
      if (!strategy) { cellGrid.appendChild(h("p.small.muted", null, "在上方選一個策略，即可看它的「波動 × 時段」方格。")); return; }
      const rows = shown.filter((r) => r.strategy === strategy);
      const cats = [...new Set(rows.map((r) => r.category || "unlabeled"))].sort((a, b) =>
        ["volatility_high", "volatility_low", "unlabeled"].indexOf(a) - ["volatility_high", "volatility_low", "unlabeled"].indexOf(b));
      const cell = (cat, session) => {
        const g = rows.find((r) => (r.category || "unlabeled") === cat && r.session === session);
        if (!g || !g.trade_count) return h("td.regime-cell.empty", null, "—");
        return h("td.regime-cell" + (g.sufficient_sample ? "" : ".regime-small-sample"),
          { title: g.sufficient_sample ? "" : "成交少於 30 筆，樣本不足" },
          h("div", { class: FX.signClass(g.expectancy) }, val(g.expectancy, 1) + " 點"),
          h("div.small.muted", null, FX.num(g.trade_count, 0) + " 筆"));
      };
      cellGrid.appendChild(h("div.table-wrap", null, h("table.grid.regime-cells", null,
        h("thead", null, h("tr", null, h("th", null, "波動＼時段"), SESSION_ORDER.map((x) => h("th", null, SESSION[x] || x)))),
        h("tbody", null, cats.map((cat) => h("tr", null, h("th", null, QUADRANT[cat] || (cat === "unlabeled" ? "未標記" : cat)),
          SESSION_ORDER.map((x) => cell(cat, x))))))));
      cellGrid.appendChild(h("p.small.muted", null, "每格：每筆期望值（點）與成交數；灰色＝少於 30 筆，不作判斷。"));
    }
    function drawReports() {
      Object.entries(filters).forEach(([k, el]) => { state.filters[k] = el.value; });
      const shown = groupRows.filter((r) => Object.entries(filters).every(([k, el]) => !el.value || r[k] === el.value));
      drawCells(filters.strategy?.value, shown);
      FX.clear(reportGrid);
      if (!shown.length) { reportGrid.appendChild(FX.empty("沒有符合的分組", "檢查篩選條件或可用報表。")); return; }
      reportGrid.appendChild(FX.sortableTable([
      { key: "strategy", label: "策略" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
      { key: "category", label: isFinal ? "波動" : "市況", fmt: (x) => QUADRANT[x] || x || "未標記" },
      { key: "session", label: "時段", fmt: (x) => SESSION[x] || x || "—" },
      { key: "trade_count", label: "成交數", num: true, fmt: (x) => FX.num(x || 0, 0) },
      { key: "win_rate", label: "勝率", sortable: false, num: true, fmt: (x, r) => !r.sufficient_sample ? "樣本不足" : x == null ? "—" : FX.num(x * 100, 1) + "%" },
      { key: "expectancy", label: "期望值", num: true, fmt: (x) => val(x, 2) }, { key: "drawdown", label: "最大回撤", num: true, fmt: (x) => val(x, 2) },
      ], shown, { tableClass: "regime-version-reports", focusScope: "regime:reports-table", rowClass: (r) => r.sufficient_sample ? "" : "regime-small-sample" }));
    }
    let wanted = null;
    try { wanted = sessionStorage.getItem("fx.regime.strategy"); sessionStorage.removeItem("fx.regime.strategy"); } catch (_) { /* 忽略 */ }
    if (filters.strategy) {
      const values = [...filters.strategy.options].map((o) => o.value);
      const chosen = state.filters.strategy !== undefined && values.includes(state.filters.strategy) ? state.filters.strategy :
        wanted && values.includes(wanted) ? wanted : (values[1] || "");
      filters.strategy.value = chosen;
      state.filters.strategy = chosen;
    }
    Object.values(filters).forEach((el) => el.addEventListener("change", drawReports)); drawReports();
    const reports = h("section.panel", null, h("h3", null, "既有策略分組報表"), controls, cellGrid,
      h("details", { "data-refresh-key": "regime:reports" }, h("summary.small.muted", { "data-focus-key": "regime:reports-summary" }, "全部分組明細（表格）"), reportGrid));
    const stamp = h("p.small.muted.regime-refresh-time", null, FX.timeNode(state.observedAt, "sec", "讀取時間 "),
      h("span.regime-tz-label", null, `（${FX.tzLabel()}）`));
    const notice = h("div.regime-refresh-notice");
    FX.refreshDetails(main, header, stamp, notice, quality, labels, reports);
  }
  FX.views.regime = (main) => {
    FX.setTitle("市況標記");
    const host = h("div.regime-view-host"); FX.clear(main).appendChild(host);
    const state = { generation: 0, dead: false, data: null, filters: {} };
    const onTz = () => { const label = host.querySelector(".regime-tz-label"); if (label) label.textContent = `（${FX.tzLabel()}）`; };
    document.addEventListener("fx-tz", onTz);
    load(host, state, "default");
    return { destroy() { state.dead = true; state.generation += 1; document.removeEventListener("fx-tz", onTz); } };
  };
})();
