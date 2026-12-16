(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const names = {
    entries: "策略清單", retiring: "退役清單", order: "排列次序", risk: "整包風控", trial: "試行中",
    automatic: "自動策略數", days_since_addition: "距上次新增日數", approval: "基準包核准記錄",
    schema: "文件種類", v: "格式版本", version: "版本", prev_version: "前版", created_at: "建立時間",
    created_by: "建立者", strategy_id: "策略版本", strategy: "策略", account: "整包帳戶", workstation: "工作站",
    symbol: "品種", timeframe: "週期", magic: "下單編號", priority: "優先序", mode: "執行方式",
    account_binding: "帳戶綁定", entry_cap: "整次入場上限", max_lots: "手數上限", max_risk_pct: "淨值風險（%）",
    server: "伺服器", logins: "帳號", pipeline: "影子管道", sizing: "手數計算", base_lots: "基準手數",
    paper: "紙上", exec: "工作站執行", fixed: "固定", eligibility: "掛載資格", special: "特批理由",
    code_sha256: "程式指紋", sheet_sha256: "規則單指紋", engine_deps_sha256: "成交引擎指紋",
    max_drawdown_pct: "回撤上限", holdout: "第二輪", passed: "首輪", frozen: "凍結", shadow: "影子"
  };
  const title = (s) => String(s).split(".").map((x) => names[x] || x).join(" · ");
  function value(v) {
    if (v == null) return "無資料";
    if (v === true || v === false) return v ? "是" : "否";
    if (Array.isArray(v)) return v.map(value).join("、") || "空白";
    if (typeof v === "object") return Object.entries(v).map(([k, n]) => title(k) + " " + value(n)).join("，");
    if (typeof v === "number") return v.toLocaleString("zh-TW", { maximumFractionDigits: 8, useGrouping: false });
    return names[v] || String(v);
  }
  function table(columns, rows) {
    return h("div.table-wrap", null, h("table.grid.small", null,
      h("thead", null, h("tr", null, ...columns.map((s) => h("th", { scope: "col" }, s)))),
      h("tbody", null, ...rows.map((r) => h("tr", null, ...r.map((v) => h("td", null, v)))))));
  }
  function detail(row) {
    const d = row.draft, e = row.evidence || {};
    const checks = table(["檢查", "觀察值", "門檻", "證據來源", "結果"], (row.checks || []).map((c) =>
      [c.label, value(c.value), value(c.threshold), c.source, h("span", null, c.passed ? "通過" : "未通過",
        c.detail ? h("div.small.muted", null, c.detail) : null)]));
    const draft = d ? h("div", null, h("p.small", null, "生效基準 v" + d.base_version + " · " + d.base_sha256),
      table(["變更欄位", "原值", "試算值"], d.changes.map((c) => [title(c.field), value(c.before), value(c.after)])),
      h("details", null, h("summary", null, "檢視整包逐欄核對"),
        table(["欄位", "核對", "原值指紋", "試算值指紋"], d.fields.map((f) =>
          [title(f.field), f.same ? "相同" : "目標變更", f.before_sha256 || "新增", f.after_sha256]))))
      : h("p.small.muted", null, "未能建立草稿，請查看基準與草稿核對結果。");
    return h("details", { style: { overflowWrap: "anywhere", marginBlock: "8px" } },
      h("summary", null, row.strategy + " · " + row.pipeline + " · " + (row.workstation || "工作站待核") +
        " · " + (row.server || "帳戶待核") + (row.login ? " " + row.login : "") + " · " + (row.passed ? "符合試算條件" : "未通過")),
      checks, h("p.small.muted", null, "家族 " + (e.family || "待核") + " · 影子資料截至 " + (e.as_of ? FX.fmtTime(e.as_of) : "未知")),
      h("h4", null, "草稿差異"), draft);
  }
  FX.autoRealPreview = function (host) {
    const output = h("div", { "aria-live": "polite" });
    let sequence = 0;
    async function load() {
      const id = ++sequence;
      try {
        const r = await FX.get("/api/diag/auto-real-preview", { token: true });
        if (!host.isConnected || id !== sequence) return;
        FX.fill(output, r.cutoff ? h("p.small", null, "評估截點 " + FX.fmtTime(r.cutoff) + " · 建議值，未裁定") : null,
          ...(r.errors || []).map((err) => h("p.warn", null, err)),
          ...(r.candidates || []).map(detail),
          (r.candidates || []).length ? null : h("p.small.muted", null, r.cutoff ? "目前沒有可供試算的候選。" : "等待每日評估。"));
      } catch (err) {
        if (host.isConnected && id === sequence) FX.fill(output, FX.errorBox("評估記錄暫時無法讀取", load));
      }
    }
    FX.fill(host, h("div.toolbar", null, h("h3", null, "自動評估"),
      h("button.btn", { type: "button", onclick: load }, "重新讀取評估")),
      h("p.small.muted", null, "只供查看，不會下單。每日 UTC 00 時評估，缺少證據會待補重評。"), output);
    load();
  };
})();
