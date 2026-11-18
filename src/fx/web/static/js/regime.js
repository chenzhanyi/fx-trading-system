/* 市況頁：只讀取已產生的標籤 manifest 和策略報表，不觸發計算。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const API = "/api/regime/status";
  const QUADRANT = {
    trend_strong_volatility_high: "趨勢強・高波動", trend_strong_volatility_low: "趨勢強・低波動",
    trend_weak_volatility_high: "趨勢弱・高波動", trend_weak_volatility_low: "趨勢弱・低波動",
    unlabeled: "未標記",
  };
  const SESSION = {
    asia_only: "亞盤單獨", asia_europe_overlap: "亞歐重疊", europe_only: "歐盤單獨",
    europe_united_states_overlap: "歐美重疊", united_states_only: "美盤單獨",
    off_session: "盤外", unknown: "未知",
  };

  function hashText(value) { return value ? String(value).slice(0, 12) : "—"; }
  function manifestCell(row) {
    if (!row) return h("span.muted", null, "尚未產生");
    const label = { ready: "已產生", stale: "配置已變更", invalid_manifest: "manifest 無效" }[row.state] || row.state;
    const tone = row.state === "ready" ? "ok" : row.state === "stale" ? "warn" : "fault";
    return h("span", null, h("span.badge." + tone, null, label), row.years?.length
      ? h("span.small.muted", null, ` ${row.years[0]}–${row.years[row.years.length - 1]} · ${FX.num(row.rows || 0, 0)} 根`)
      : null);
  }

  function render(main, data) {
    FX.setTitle("市況標記");
    const status = data.enabled
      ? h("span.badge.ok", null, "標記已啟用")
      : h("span.badge.warn", null, "尚未啟用");
    const reportStatus = data.report_enabled
      ? h("span.badge.ok", null, "報表已啟用")
      : h("span.badge.idle", null, "報表尚未啟用");
    const info = h("section.panel", null,
      h("div.panel-head", null, h("div", null, h("h2", null, "市況標記"),
        h("p.small.muted", null, "價格因果標籤與策略分組報表；此頁只顯示既有產物。")),
        h("button.btn.ghost", { type: "button", onclick: () => FX.views.regime(main) }, "重新整理")),
      h("div.toolbar", null, status, reportStatus,
        h("span.small.muted", null, `規則 ${data.ruleset_id} · hash ${hashText(data.rules_hash)}`)),
      h("p.small.muted", null, `標籤區間 ${data.interval.start} 至 ${data.interval.end_exclusive}（UTC 半開）；保留段 ${data.holdout.start} 起不讀取、不標記、不報表。`),
      !data.enabled ? h("p.notice", null, "配置仍為停用狀態。啟用前不會讀取行情或執行標記。") : null);

    const rows = [];
    for (const [symbol, periods] of Object.entries(data.symbols || {})) {
      for (const [timeframe, manifest] of Object.entries(periods || {})) {
        rows.push({ symbol, timeframe, manifest });
      }
    }
    const labelTable = h("section.panel", null, h("h3", null, "標籤輸出"),
      rows.length ? FX.sortableTable([
        { key: "symbol", label: "品種" },
        { key: "timeframe", label: "週期" },
        { key: "manifest", label: "狀態", fmt: manifestCell },
      ], rows, { sortKey: "symbol", asc: true }) : FX.empty("沒有標籤配置", "請檢查 config/regime.yaml。"));

    const reports = data.reports || [];
    const reportTable = h("section.panel", null, h("h3", null, "已產生的策略報表"),
      data.stale_report_count ? h("p.small.warn", null, `${data.stale_report_count} 份報表的標籤配置 hash 已過期，已隱藏。`) : null);
    const groupRows = reports.flatMap((report) => (report.groups || []).map((group) => ({
      strategy: report.strategy, symbol: report.symbol, timeframe: report.timeframe,
      quadrant: group.quadrant, session: group.session, trade_count: group.trade_count,
      win_rate: group.win_rate, expectancy: group.weighted_expectancy_pips,
      max_drawdown: group.max_drawdown_pips,
    })));
    const distinct = (key) => [...new Set(groupRows.map((r) => r[key]).filter((x) => x !== null && x !== undefined))].sort();
    const filter = (label, key, labels = {}) => {
      const select = h("select", { "aria-label": label }, [h("option", { value: "" }, `全部${label}`),
        ...distinct(key).map((value) => h("option", { value }, labels[value] || value))]);
      select.addEventListener("change", drawGroups);
      filters[key] = select;
      return select;
    };
    const filters = {};
    const controls = h("div.toolbar", null,
      filter("策略", "strategy"), filter("品種", "symbol"), filter("週期", "timeframe"));
    const grid = h("div");
    function drawGroups() {
      const shown = groupRows.filter((r) => Object.entries(filters).every(([key, select]) => !select.value || r[key] === select.value));
      FX.clear(grid);
      if (!shown.length) {
        grid.appendChild(FX.empty("沒有符合的市況分組", reports.length ? "此報表期間沒有成交，或目前篩選條件沒有分組。" : "標籤與報表尚未啟用或尚未產生。"));
        return;
      }
      grid.appendChild(FX.sortableTable([
        { key: "strategy", label: "策略" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
        { key: "quadrant", label: "四象限", fmt: (v) => QUADRANT[v] || v },
        { key: "session", label: "時段", fmt: (v) => SESSION[v] || v },
        { key: "trade_count", label: "成交數", num: true, fmt: (v) => FX.num(v || 0, 0) },
        { key: "win_rate", label: "勝率", num: true, fmt: (v) => v == null ? "—" : FX.num(v * 100, 1) + "%" },
        { key: "expectancy", label: "期望值", num: true, fmt: (v) => v == null ? "—" : FX.num(v, 2) + " 點" },
        { key: "max_drawdown", label: "最大回撤", num: true, fmt: (v) => v == null ? "—" : FX.num(v, 2) + " 點" },
      ], shown, { sortKey: "strategy", asc: true }));
    }
    reportTable.append(controls, grid);
    drawGroups();
    FX.clear(main).append(info, labelTable, reportTable);
  }

  FX.views.regime = function (main) {
    FX.setTitle("市況標記");
    FX.clear(main).appendChild(FX.loading("讀取市況產物…"));
    FX.get(API).then((data) => render(main, data)).catch((error) => {
      FX.clear(main).appendChild(FX.errorBox(error.message, () => FX.views.regime(main)));
    });
  };
})();
