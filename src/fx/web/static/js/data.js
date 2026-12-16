/* 數據頁：每個品種 × 週期的文件覆蓋與根數、三段分界；數據質量統計（後台計算、可重算）；按年點差中位數小圖。
   這頁只讀：導入、抓取、合成都在終端機運行。保留段只給根數、缺口、點差這類統計，不給 K 線。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const SEG = { tune: "調參段", validate: "驗證段", holdout: "保留段" };
  const SRC = { archive: "歷史包", oanda: "OANDA", mixed: "跨來源" };
  const NS = "http://www.w3.org/2000/svg";
  const fmtInt = (n) => FX.num(n, 0);

  function svg(tag, attrs, ...kids) {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) el.setAttribute(k, String(v));
    for (const k of kids.flat(Infinity)) if (k) el.appendChild(typeof k === "string" ? document.createTextNode(k) : k);
    return el;
  }
  function segOfYear(y, segs) {
    const t = `${y}-01-01`;
    for (const k of ["tune", "validate", "holdout"]) {
      const r = segs[k];
      if (r && t >= r[0] && (!r[1] || t < r[1])) return k;
    }
    return "out";
  }

  /** 按年的點差中位數柱狀圖；顏色按年份所在的段。 */
  function spreadChart(sym, years, segs, pip) {
    const ys = Object.keys(years).sort();
    if (!ys.length) return h("p.muted.small", null, "沒有數據。");
    const W = 420, H = 180, L = 34, R = 4, T = 22, B = 24;
    // 縱軸按數據最大值定：取「好看」的步長（1、2、5 × 10^k），頂端刻度不低於最大值，柱子和數值都畫得下
    const vmax = Math.max(0, ...ys.map((y) => +years[y].spread_median_pips || 0));
    let step = 0.1;
    for (const k of [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000]) { step = k; if (vmax / k <= 5) break; }
    while (vmax / step > 5) step *= 10;
    const top = Math.max(step, Math.ceil(vmax / step - 1e-9) * step);
    const bw = (W - L - R) / ys.length;
    const yv = (v) => T + (H - T - B) * (1 - Math.min(v, top) / top);
    const thin = [];
    for (let i = 0; i * step <= top + 1e-9; i++) thin.push(+(i * step).toFixed(6));
    const title = `${sym} 每年點差中位數（點）`;
    return svg("svg", { class: "spark", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": title },
      svg("title", null, title),
      thin.map((v) => [svg("line", { class: "gridl", x1: L, x2: W - R, y1: yv(v), y2: yv(v) }),
        svg("text", { x: L - 6, y: yv(v) + 3, "text-anchor": "end" }, FX.num(v, step < 1 ? 1 : 0))]),
      svg("line", { class: "axis", x1: L, x2: W - R, y1: H - B, y2: H - B }),
      ys.map((y, i) => {
        const v = years[y].spread_median_pips || 0;
        const x = L + i * bw + bw * 0.18, w = bw * 0.64;
        const seg = segOfYear(y, segs);
        return [svg("rect", { class: "bar " + seg, x, y: yv(v), width: w, height: Math.max(0, H - B - yv(v)), rx: 2 },
          svg("title", null, `${y}（${SEG[seg] || "段外"}）：中位 ${v} 點` + (pip === 0.01 ? `（${FX.num(v * pip, 2)} 美元）` : ""))),
        svg("text", { class: "val", x: x + w / 2, y: Math.max(11, yv(v) - 4), "text-anchor": "middle" }, FX.num(v, v >= 10 ? 0 : 1)),
        svg("text", { x: x + w / 2, y: H - B + 14, "text-anchor": "middle" }, "’" + String(y).slice(2))];
      }));
  }

  /** 來源分佈：顯示佔比，懸停看根數。 */
  function srcText(s) {
    const e = Object.entries(s || {}).sort((a, b) => b[1] - a[1]);
    if (!e.length) return "—";
    const tot = e.reduce((a, [, n]) => a + n, 0) || 1;
    return h("span.nowrap", { title: e.map(([k, n]) => `${SRC[k] || k} ${fmtInt(n)} 根`).join("\n") },
      e.map(([k, n]) => `${SRC[k] || k} ${n === tot ? "全部" : FX.num(n / tot * 100, 0) + "%"}`).join(" · "));
  }

  function inventoryTable(sym, tfs, order) {
    const rows = order.map((tf) => ({ tf, ...tfs[tf] }));
    return FX.sortableTable([
      { key: "tf", label: "週期", fmt: (v) => h("b.mono", null, v) },
      { key: "years", label: "文件年份", sortable: false, fmt: (v, r) => !v.length ? h("span.neg", null, r.tf === "M1" ? "沒有文件" : "沒有合成") : h("span.mono.nowrap", null, `${v[0]}–${v[v.length - 1]}`, h("span.muted", null, `（${r.files} 個）`)) },
      { key: "first", label: "起", get: (r) => FX.toSec(r.first), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)), optional: true },
      { key: "last", label: "止", get: (r) => FX.toSec(r.last), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)) },
      { key: "rows", label: "根數", num: true, fmt: fmtInt },
      { key: "tune", label: "調參段", num: true, get: (r) => (r.segments || {}).tune, fmt: fmtInt, optional: true },
      { key: "validate", label: "驗證段", num: true, get: (r) => (r.segments || {}).validate, fmt: fmtInt, optional: true },
      { key: "holdout", label: "保留段", num: true, get: (r) => (r.segments || {}).holdout, fmt: fmtInt },
      { key: "sources", label: "來源", sortable: false, fmt: (v) => h("span.small", null, srcText(v)), optional: true },
      { key: "updated", label: "文件更新", get: (r) => FX.toSec(r.updated), fmt: (v) => h("span.small.muted.nowrap", { title: FX.fmtTime(v, "sec") }, FX.ago(v)) },
    ], rows, { tableClass: "small" });
  }

  function segTable(segs, pip) {
    const rows = ["tune", "validate", "holdout"].filter((k) => segs[k]).map((k) => ({ k, ...segs[k] }));
    return FX.sortableTable([
      { key: "k", label: "段", fmt: (v) => h("span.badge.seg-" + v, null, SEG[v]) },
      { key: "rows", label: "M1 根數", num: true, fmt: fmtInt },
      { key: "gaps", label: "缺口", num: true, fmt: fmtInt, title: "交易時段內連續缺失超過門檻分鐘數的段數（節假日未排除）" },
      { key: "longest_gap_min", label: "最長缺口", num: true, fmt: (v) => FX.durationText(v * 60), optional: true },
      { key: "spread_median_pips", label: "點差中位", num: true, fmt: (v) => FX.num(v, 2) },
      { key: "spread_p95_pips", label: "點差 P95", num: true, fmt: (v) => FX.num(v, 2), optional: true },
      { key: "anomalies", label: "異常根數", num: true, fmt: (v) => h("span", { class: v ? "neg" : "" }, fmtInt(v)), title: "重複時刻、時間不遞增、最高價低於最低價、賣價低於買價" },
      { key: "sources", label: "來源", sortable: false, fmt: (v) => h("span.small", null, srcText(v)), optional: true },
    ], rows, { tableClass: "small" });
  }

  function yearTable(years, segs) {
    const rows = Object.entries(years).map(([y, r]) => ({ y, seg: segOfYear(y, segs), ...r }));
    return FX.sortableTable([
      { key: "y", label: "年", fmt: (v) => h("span.mono", null, v) },
      { key: "seg", label: "段", fmt: (v) => SEG[v] ? h("span.badge.seg-" + v, null, SEG[v]) : "段外" },
      { key: "rows", label: "根數", num: true, fmt: fmtInt },
      { key: "gaps", label: "缺口", num: true, fmt: fmtInt },
      { key: "longest_gap_min", label: "最長缺口", num: true, fmt: (v) => FX.durationText(v * 60), optional: true },
      { key: "spread_median_pips", label: "點差中位", num: true, fmt: (v) => FX.num(v, 2) },
      { key: "spread_p95_pips", label: "P95", num: true, fmt: (v) => FX.num(v, 2), optional: true },
      { key: "anomalies", label: "異常", num: true, fmt: (v) => h("span", { class: v ? "neg" : "" }, fmtInt(v)) },
      { key: "sources", label: "來源", sortable: false, fmt: (v) => h("span.small", null, srcText(v)), optional: true },
    ], rows, { sortKey: "y", tableClass: "small" });
  }

  FX.views.data = function (main) {
    FX.setTitle("數據");
    let meta = null, timer = null, dead = false, pullCleanup = null;
    const invBox = h("div", null, FX.loading());
    const qBox = h("div", null, FX.loading());
    const spreadReportBox = h("div", null, FX.loading());
    const feedBox = h("div");
    const qHead = h("div.toolbar");
    const msg = h("div");
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "數據"),
      h("div.sub", null, "查看 M1 原始數據與合成週期的覆蓋情況和數據質量。補到最近：按「更新行情與 COT」（OANDA 續傳並重算合成週期，與菜單欄同一操作）。"))),
    feedBox, h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, "補到最近"), pullBox()),
    h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, "文件與根數"), invBox),
    h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, "數據質量"), qHead, msg, qBox),
    h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, "跨來源點差報告"), spreadReportBox),
    h("section.panel", null, h("details", null, h("summary.plate", null, "進階：終端機命令（首次導入等）"), h("div.cmds#data-cmds"))));

    function reportTable(records, columns) {
      if (!records.length) return h("p.muted.small", null, "無可用樣本。");
      return FX.sortableTable(columns.map(([key, label, format]) => ({ key, label,
        fmt: (value) => format ? format(value) : (value == null ? "—" : String(value)) })), records, { tableClass: "small" });
    }
    function renderSpreadReports(data) {
      if (dead) return;
      FX.clear(spreadReportBox);
      if (!data.reports.length) {
        spreadReportBox.appendChild(FX.empty("尚無點差報告", "請先執行 fx data spread-report --symbol EURUSD。預設會把 JSON 報告寫到專案根目錄 reports/spread/，每個品種需指定 --symbol。"));
        return;
      }
      const sourceLabel = (v) => ({ archive: "歷史包", oanda: "OANDA", compared: "已比較",
        missing_group: "分組樣本缺失", missing_or_zero_baseline: "歷史基準為零或缺失" })[v] || v || "—";
      for (const report of data.reports) {
        spreadReportBox.append(h("h4", null, report.symbol, h("span.muted.small", null, `　${report.filename}`)),
          h("p.small.muted", null, `報告年份：${(report.years || []).join("、") || "全部可用年份"}　即時來源篩選：${report.live_source || "全部來源"}　依品種交易時段排除休市：${report.session_applied ? "是" : "否"}`),
          h("p.small.muted", null, `點差定義：${report.spread_definition}，單位 pip。歷史基準：${report.archive_baseline_status === "available" ? FX.num(report.archive_pooled_median, 3) + " pip" : "不可用"}`),
          h("p.small.muted", null, `比較規則：${report.comparison_rule}`),
          h("div.grid-2", null,
            h("div", null, h("h5", null, "歷史來源"), reportTable(report.archive, [["source", "來源", sourceLabel], ["year", "UTC 年"], ["spread_n", "點差樣本數"], ["spread_median", "中位數 (pip)", (v) => FX.num(v, 3)], ["spread_p99", "P99 (pip)", (v) => FX.num(v, 3)]])),
            h("div", null, h("h5", null, "實時來源"), reportTable(report.live, [["source", "來源", sourceLabel], ["year", "UTC 年"], ["spread_n", "點差樣本數"], ["spread_median", "中位數 (pip)", (v) => FX.num(v, 3)], ["spread_p99", "P99 (pip)", (v) => FX.num(v, 3)]]))),
          h("h5", null, "與歷史基準比較"), reportTable(report.comparison,
            [["source", "來源", sourceLabel], ["year", "UTC 年"], ["group_median", "分組中位數 (pip)", (v) => FX.num(v, 3)], ["ratio", "基準比值", (v) => v == null ? "—" : String(v)], ["different", "差異超過二倍", (v) => v == null ? "證據不足" : v ? "是" : "否"], ["comparison_status", "狀態", sourceLabel]]),
          ...(report.hints || []).map((hint) => h("p.small.muted", null, hint)), h("hr"));
      }
    }
    function loadSpreadReports() {
      if (dead) return;
      FX.get("/api/data/spread-reports").then(renderSpreadReports).catch((e) => {
        if (dead) return;
        FX.clear(spreadReportBox).appendChild(FX.errorBox("讀取點差報告失敗：" + (e.message || e), loadSpreadReports));
      });
    }
    loadSpreadReports();

    FX.load(invBox, "/api/data", (d) => {
      meta = d;
      if (d.market_feed && FX.marketFeed) FX.fill(feedBox, FX.marketFeed(d.market_feed));
      const segLine = h("p.small.muted", { style: { marginTop: 0 } }, "三段分界（左閉右開，UTC）：",
        ...Object.entries(d.segments).map(([k, [a, b]]) => h("span", { style: { marginRight: "12px" } }, h("span.badge.seg-" + k, null, SEG[k]), " ", h("span.mono", null, `${a} 至 ${b || "今"}`))));
      invBox.appendChild(segLine);
      for (const [sym, tfs] of Object.entries(d.inventory)) {
        invBox.append(h("h4", null, sym, h("span.muted.small", null, `　一點 = ${d.symbols[sym].pip_size}`)), h("div.table-wrap", null, inventoryTable(sym, tfs, d.timeframes)));
      }
      invBox.appendChild(h("p.small.muted", null, "保留段（2024 年起）在這裡只有根數和質量統計；平台不提供保留段的 K 線。歷史包的 volume 是成交量、OANDA 的是報價次數，不能跨來源比較。"));
      const cmds = document.getElementById("data-cmds");
      if (cmds) FX.clear(cmds).append(...d.commands.map((c) => h("div", null, h("code", null, ".venv/bin/" + c.cmd), h("span", null, c.what))));
      loadQuality(true);
    });

    // 一鍵拉取（控制台計劃 P0-3）：與菜單欄「更新行情與 COT」同一個後台操作
    function pullBox() {
      const status = h("span.small.muted", null, "");
      let pullTimer = null;
      const LABEL = { completed: "已完成，重新整理本頁即可看到新的「止」。", completed_with_errors: "已結束，但部分步驟有問題，請到總覽查看。",
        interrupted: "中途中斷，可重新更新。", quiesced: "已暫停，未完成。", failed: "未成功，可重新更新。", idle: "已結束。" };
      const stop = () => { clearTimeout(pullTimer); pullTimer = null; };
      const poll = async () => {
        if (dead || !btn.isConnected) return stop();
        try {
          const snap = await FX.get("/api/operations");
          const st = (snap.pull || {}).state;
          if (st === "running" || st === "queued") {
            const steps = (snap.pull.steps || []);
            const done = steps.filter((x) => !["queued", "running"].includes(x.state)).length;
            status.textContent = steps.length ? `更新中（${done}/${steps.length} 步）…` : "更新中…";
            pullTimer = setTimeout(poll, 3000); return;
          }
          status.textContent = LABEL[st] || "已結束。";
        } catch (e) { status.textContent = "查詢進度失敗：" + (e.message || e); }
        btn.disabled = false;
      };
      const btn = h("button.btn", { type: "button", onclick: async () => {
        btn.disabled = true; status.textContent = "已送出，更新中…";
        try { await FX.post("/api/operations/pull", {}); }
        catch (e) { status.textContent = "送出失敗：" + (e.message || e); btn.disabled = false; return; }
        stop(); pullTimer = setTimeout(poll, 1500);
      } }, "更新行情與 COT");
      pullCleanup = stop;
      return h("div", null, btn, " ", status);
    }

    function recalc(btn) {
      btn.disabled = true;
      FX.clear(msg);
      FX.post("/api/data/quality", {}).then(() => { FX.refreshStatus(); loadQuality(false); })
        .catch((e) => { msg.appendChild(FX.errorBox(e.message)); btn.disabled = false; });
    }
    function loadQuality(first) {
      if (dead) return;
      clearTimeout(timer);
      FX.get("/api/data/quality").then((q) => renderQuality(q)).catch((e) => FX.clear(qBox).appendChild(FX.errorBox(e.message, () => loadQuality(true))));
    }
    function renderQuality(q) {
      const running = q.state === "running";
      const btn = h("button.btn" + (q.result ? "" : ".primary"), { disabled: running, onclick: () => recalc(btn), title: "只讀數據文件做統計，不改任何數據；保留段也只算根數、缺口、點差" }, running ? "計算中…" : "重新計算");
      FX.fill(qHead,
        running ? h("span.badge.run", null, FX.dot("run"), "正在計算 " + (q.progress || "")) :
          q.computed_at ? h("span", null, "上次計算 ", h("b.mono", null, FX.fmtTime(q.computed_at)), h("span.muted", null, `（${FX.ago(q.computed_at)}）`)) : h("span.muted", null, "還沒有算過。"),
        q.stale && !running ? h("span.badge.warn", { title: "數據文件在上次計算之後改過" }, "數據已變，結果是舊的") : null,
        q.state === "failed" ? h("span.badge.fault", { title: q.error || "" }, "上次計算失敗") : null,
        h("span.grow"), btn);
      if (q.state === "failed" && q.error) FX.clear(msg).appendChild(FX.errorBox("計算失敗：" + q.error));
      if (running) timer = setTimeout(() => loadQuality(false), 1500);
      if (running && !q.result) { FX.clear(qBox).appendChild(FX.loading("正在計算，通常幾秒到一分鐘…")); return; }
      FX.clear(qBox);
      if (!q.result) { qBox.appendChild(FX.empty("還沒有質量統計", "點右上角「重新計算」：逐年統計缺口、點差、異常根數。只讀數據，不改數據。")); return; }
      const res = q.result, segs = meta ? meta.segments : {};
      qBox.appendChild(h("p.small.muted", { style: { marginTop: "4px" } },
        `缺口口徑：交易時段內連續缺失超過 ${res.gap_minutes} 分鐘算一個（週末、日內休市按品種設定排除，節假日未排除）。點差 = 收盤賣價 − 收盤買價，以點計。`));
      const charts = h("div.grid-2", { style: { margin: "8px 0 4px" } });
      for (const [sym, r] of Object.entries(res.symbols)) {
        charts.appendChild(h("div", null, h("h4", { style: { marginTop: 0 } }, sym + " 每年點差中位數",
          h("span.muted.small", null, r.pip_size === 0.01 ? "　（點；1 點 = 0.01 美元）" : "　（點）")),
        spreadChart(sym, r.years, segs, r.pip_size)));
      }
      qBox.append(charts, h("div.legend-row", null, ["tune", "validate", "holdout"].map((k) => h("span", null, h("span.swatch", { style: { background: `var(--seg-${k})` } }), SEG[k]))),
        h("p.small", null, "2024 年起改用 OANDA 報價，點差明顯變大：同一個策略放到保留段，成本是前兩段的兩到五倍。"));
      for (const [sym, r] of Object.entries(res.symbols)) {
        qBox.append(h("h4", null, sym + " 按段"), h("div.table-wrap", null, segTable(r.segments, r.pip_size)),
          h("details", null, h("summary.small", { style: { cursor: "pointer", margin: "6px 0" } }, sym + " 按年明細"), h("div.table-wrap", null, yearTable(r.years, segs))));
      }
    }
    const onTz = () => loadQuality(false);
    document.addEventListener("fx-tz", onTz);
    return { destroy() { dead = true; clearTimeout(timer); if (pullCleanup) pullCleanup(); document.removeEventListener("fx-tz", onTz); } };
  };
})();
