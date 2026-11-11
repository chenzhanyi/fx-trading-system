/* 回測列表頁，以及共用的「重跑任務」面板。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const STATUS = { queued: "排隊中", running: "運行中", done: "已完成", failed: "失敗" };

  /** 重跑任務面板：filter(job) 決定顯示哪些；有未完成的就每 2 秒刷新。 */
  FX.jobsPanel = function (filter, opts) {
    opts = opts || {};
    const box = h("div.jobs");
    let timer = null, dead = false, seen = {};
    const labels = {};
    async function refresh() {
      if (dead) return;
      let jobs = [];
      try {
        jobs = (await FX.get("/api/jobs")).jobs.filter(filter || (() => true));
        const meta = await FX.meta();
        for (const s of meta.strategies) labels[s.key] = s.param_labels || {};
      }
      catch (e) { FX.clear(box).appendChild(FX.errorBox(e.message)); schedule(5000); return; }
      FX.clear(box);
      if (!jobs.length) { if (opts.emptyText) box.appendChild(h("p.muted", null, opts.emptyText)); }
      else {
        box.appendChild(h("h3", null, "重跑任務"));
        for (const j of jobs) box.appendChild(jobCard(j));
      }
      for (const j of jobs) {
        if (seen[j.id] && seen[j.id] !== j.status && j.status === "done" && opts.onDone) opts.onDone(j);
        seen[j.id] = j.status;
      }
      if (jobs.some((j) => j.status === "queued" || j.status === "running")) schedule(2000);
    }
    function schedule(ms) { clearTimeout(timer); timer = setTimeout(refresh, ms); }
    function jobCard(j) {
      const r = j.request || {};
      const desc = `${r.symbol} ${r.tf}，${r.start} 至 ${r.end}，` + FX.paramText(r.params, labels[r.strategy]) +
        `，${FX.COST[r.cost] || ""}${r.cost === "fixed" ? " " + r.spread + " 點" : ""}` +
        `，${r.sizing === "risk" ? "每筆風險 " + r.size + "%" : "固定 " + r.size + " 手"}，初始資金 ${FX.num(r.balance, 0)}`;
      const actions = [];
      if (j.status === "done" && j.run_id) {
        actions.push(h("a.btn", { href: "#/run/" + encodeURIComponent(j.run_id) }, "打開新結果"));
        if (j.base_run) actions.push(h("a.btn", { href: "#/compare/" + [j.base_run, j.run_id].map(encodeURIComponent).join(",") }, "與原結果對比"));
      }
      return h("div.job.st-" + j.status, null,
        h("div.job-head", null, h("span.job-status", null, STATUS[j.status] || j.status),
          h("span.muted", null, "提交於 " + FX.fmtTime(j.created, "sec")),
          j.finished ? h("span.muted", null, "結束於 " + FX.fmtTime(j.finished, "sec")) : null),
        h("div.job-desc", null, desc),
        j.status === "failed" ? h("pre.job-err", null, j.message || "運行失敗") : null,
        actions.length ? h("div.job-actions", null, actions) : null);
    }
    box.refresh = refresh;
    box.destroy = () => { dead = true; clearTimeout(timer); };
    refresh();
    return box;
  };

  FX.views.list = function (main) {
    const selected = new Set();
    const compareBtn = h("button.btn.primary", { disabled: true, onclick: () => FX.go("#/compare/" + [...selected].map(encodeURIComponent).join(",")) }, "對比所選");
    const hint = h("span.muted", null, "勾選 2 至 4 次回測可以並排對比。");
    const tableBox = h("div", null, h("p.muted", null, "讀取中…"));
    const jobs = FX.jobsPanel(null);
    main.append(h("div.page-head", null, h("h2", null, "回測列表"), h("div.toolbar", null, hint, compareBtn)), tableBox, jobs);

    let rows = [];
    function updateBtn() {
      const n = selected.size;
      compareBtn.disabled = n < 2 || n > 4;
      compareBtn.textContent = n ? `對比所選（${n}）` : "對比所選";
      hint.textContent = n > 4 ? "最多對比 4 次回測。" : "勾選 2 至 4 次回測可以並排對比。";
    }
    function render() {
      const cols = [
        { key: "sel", label: "", sortable: false, fmt: (_, r) => h("input", {
          type: "checkbox", checked: selected.has(r.run_id), title: "加入對比",
          onclick: (e) => { e.stopPropagation(); if (e.target.checked) selected.add(r.run_id); else selected.delete(r.run_id); updateBtn(); },
        }) },
        { key: "ran_at", label: "運行於", get: (r) => FX.toSec(r.ran_at), fmt: (v) => FX.fmtTime(v) },
        { key: "strategy_title", label: "策略" },
        { key: "freeze", label: "凍結", get: (r) => (r.freeze ? r.freeze.status : ""), fmt: (_, r) => FX.freezeBadge(r.freeze) },
        { key: "symbol", label: "品種" },
        { key: "timeframe", label: "週期" },
        { key: "start", label: "區間", get: (r) => FX.toSec(r.start), fmt: (_, r) => FX.rangeText(r.start, r.end) },
        { key: "segment", label: "段", get: (r) => (r.holdout ? "~" : "") + (r.segment && r.segment.label), fmt: (_, r) => FX.segBadge(r.segment, r.holdout) },
        { key: "n_trades", label: "筆數", num: true, fmt: (v) => FX.num(v, 0) },
        { key: "win_rate", label: "勝率", num: true, fmt: (v) => FX.pct(v) },
        { key: "net_pnl_usd", label: "淨盈虧（美元）", num: true, fmt: (v) => FX.usd(v, true), cls: FX.signClass },
        { key: "max_drawdown_usd", label: "最大回撤", num: true, fmt: (v, r) => v === null || v === undefined ? "—" : FX.usd(v) + "（" + FX.pctRaw(r.max_drawdown_pct) + "）" },
        { key: "params", label: "參數", sortable: false, get: (r) => FX.paramText(r.strategy_params, r.param_labels), fmt: (_, r) => h("span.params", null,
          FX.paramText(r.strategy_params, r.param_labels), h("br"), h("span.muted", null, FX.costText(r) + "；" + FX.sizingText(r) + "；初始 " + FX.num(r.initial_balance, 0))) },
        { key: "elapsed_seconds", label: "耗時", num: true, fmt: (v) => v ? FX.num(v, 0) + " 秒" : "—" },
      ];
      FX.clear(tableBox);
      if (!rows.length) { tableBox.appendChild(h("p.muted", null, "還沒有回測結果。先在命令行跑一次回測。")); return; }
      tableBox.appendChild(FX.sortableTable(cols, rows, {
        sortKey: "ran_at", asc: false,
        rowClass: (r) => (r.holdout ? "row-holdout " : ""),
        onRow: (r) => FX.go("#/run/" + encodeURIComponent(r.run_id)),
      }));
    }
    const errBox = h("div");
    main.insertBefore(errBox, tableBox);
    FX.meta().then((m) => {
      const errs = Object.entries(m.strategy_errors || {});
      if (errs.length) errBox.appendChild(h("div.warn", null, "以下策略加載失敗，暫時不能使用（其他策略不受影響）：",
        ...errs.map(([k, why]) => h("div.small", null, `${k}：${why}`))));
    }).catch(() => {});
    FX.get("/api/runs").then((d) => { rows = d.runs; render(); })
      .catch((e) => FX.clear(tableBox).appendChild(FX.errorBox(e.message)));
    const onTz = () => render();
    document.addEventListener("fx-tz", onTz);
    return { destroy() { jobs.destroy(); document.removeEventListener("fx-tz", onTz); } };
  };
})();
