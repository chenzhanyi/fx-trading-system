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
      if (opts.focusJob) {
        const target = box.querySelector("#job-" + CSS.escape(String(opts.focusJob)));
        if (target) { target.scrollIntoView?.({ block: "center" }); target.setAttribute("tabindex", "-1"); target.focus?.(); opts.focusJob = null; }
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
      return h("div.job.st-" + j.status + "#job-" + j.id, { "data-job-id": j.id },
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

  FX.views.list = function (main, q) {
    FX.setTitle("回測列表");
    q = q || new URLSearchParams();
    const selected = new Set();
    const compareBtn = h("button.btn.primary", { disabled: true, onclick: () => FX.go("#/compare/" + [...selected].map(encodeURIComponent).join(",")) }, "對比所選");
    const hint = h("span.muted.small", null, "勾選 2 至 4 次回測可以並排對比。");
    const filterBox = h("div.filters.runs-filters");
    const tableBox = h("div", null, FX.loading());
    const jobs = FX.jobsPanel(null, { focusJob: q.get("job") });
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "回測列表"),
      h("div.sub", null, "手動與調優產生的每次回測。點一行打開 K 線複盤與統計；保留段的回測整行標紅。",
        h("br"), "篩選產生的回測不寫在這裡：到「策略篩選」點策略，可看該次篩選的逐筆圖表與按月結果。",
        " ", h("a", { href: "#/screen" }, "前往策略篩選")))), filterBox, tableBox, jobs);

    let rows = [];
    const flt = { source: q.get("source") || "", strategy: q.get("strategy") || "", symbol: q.get("symbol") || "", segment: q.get("segment") || "" };
    // 回測來源（控制台計劃 P1-8）：由運行標籤判斷
    const sourceKey = (r) => { const t = String(r.tag || r.run_id || ""); return /(^|_)opt-/.test(t) ? "optimize" : /(^|_)web-/.test(t) ? "console" : "cli"; };
    const SOURCE_LABEL = { optimize: "調優", console: "控制台手動", cli: "命令行手動" };
    function updateBtn() {
      const n = selected.size;
      compareBtn.disabled = n < 2 || n > 4;
      compareBtn.textContent = n ? `對比所選（${n}）` : "對比所選";
      hint.textContent = n > 4 ? "最多對比 4 次回測。" : "勾選 2 至 4 次回測可以並排對比。";
    }
    const segKey = (r) => (r.holdout ? "holdout" : (r.segment && r.segment.key) || "out");
    function buildFilters() {
      const uniq = (f) => [...new Map(rows.map((r) => [f(r)[0], f(r)[1]])).entries()].filter(([k]) => k).sort((a, b) => String(a[1]).localeCompare(String(b[1])));
      const sel = (name, label, opts) => {
        const s = h("select", { onchange: () => { flt[name] = s.value; syncHash(); render(); } },
          h("option", { value: "" }, "全部"), opts.map(([k, v]) => h("option", { value: k, selected: flt[name] === k }, v)));
        return h("label", null, label, s);
      };
      FX.clear(filterBox).append(
        sel("source", "來源", uniq((r) => [sourceKey(r), SOURCE_LABEL[sourceKey(r)]])),
        sel("strategy", "策略", uniq((r) => [r.strategy_key || r.strategy_title || "", r.strategy_title || r.strategy_key || "—"])),
        sel("symbol", "品種", uniq((r) => [r.symbol || "", r.symbol || "—"])),
        sel("segment", "段", uniq((r) => [segKey(r), r.holdout ? "保留段" : (r.segment && r.segment.label) || "段外"])),
        h("span.grow"), hint, compareBtn);
    }
    function syncHash() {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(flt)) if (v) qs.set(k, v);
      try { history.replaceState(null, "", "#/runs" + (qs.toString() ? "?" + qs : "")); } catch (e) { /* 忽略 */ }
    }
    function render() {
      const cols = [
        { key: "sel", label: "", sortable: false, fmt: (_, r) => h("label.pick", { title: "加入對比", onclick: (e) => e.stopPropagation() }, h("input", {
          type: "checkbox", checked: selected.has(r.run_id), "aria-label": "加入對比",
          onchange: (e) => { if (e.target.checked) selected.add(r.run_id); else selected.delete(r.run_id); updateBtn(); },
        })) },
        { key: "ran_at", label: "運行於", get: (r) => FX.toSec(r.ran_at), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)) },
        { key: "strategy_title", label: "策略", cls: () => "clip", fmt: (v, r) => {
          const name = v || r.strategy_key || "—";
          return h("a.strategy-table-link", { href: "#/run/" + encodeURIComponent(r.run_id), title: name,
            "aria-label": `打開回測：${name}`, onclick: (e) => e.stopPropagation() }, name);
        } },
        { key: "source", label: "來源", get: (r) => SOURCE_LABEL[sourceKey(r)], optional: true },
        { key: "freeze", label: "凍結", get: (r) => (r.freeze ? r.freeze.status : ""), fmt: (_, r) => FX.freezeBadge(r.freeze), optional: true },
        { key: "symbol", label: "品種" },
        { key: "timeframe", label: "週期" },
        { key: "start", label: "區間", get: (r) => FX.toSec(r.start), fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)), optional: true },
        { key: "segment", label: "段", get: (r) => (r.holdout ? "~" : "") + (r.segment && r.segment.label), fmt: (_, r) => FX.segBadge(r.segment, r.holdout) },
        { key: "n_trades", label: "筆數", num: true, fmt: (v) => FX.num(v, 0) },
        { key: "win_rate", label: "勝率", num: true, fmt: (v) => FX.pct(v) },
        { key: "net_pnl_usd", label: "淨盈虧（美元）", num: true, fmt: (v) => FX.usd(v, true), cls: FX.signClass },
        { key: "max_drawdown_usd", label: "最大回撤", num: true, optional: true, fmt: (v, r) => v === null || v === undefined ? "—" : FX.usd(v) + "（" + FX.pctRaw(r.max_drawdown_pct) + "）" },
        { key: "params", label: "參數（與預設不同）", sortable: false, optional: true, get: (r) => FX.paramText(r.strategy_params, r.param_labels), fmt: (_, r) => {
          const all = FX.paramText(r.strategy_params, r.param_labels), c = FX.costText(r) + "；" + FX.sizingText(r) + "；初始 " + FX.num(r.initial_balance, 0);
          const base = defaults[r.strategy_key];
          const changed = base ? Object.fromEntries(Object.entries(r.strategy_params || {}).filter(([k, v]) => base[k] !== v)) : r.strategy_params;
          const p = base && !Object.keys(changed).length ? "全部預設" : FX.paramText(changed, r.param_labels);
          return h("div.params", { title: "全部參數：" + all + "\n" + c }, h("div.clamp2", null, p || "—"), h("div.muted.clamp1", null, c));
        } },
        { key: "elapsed_seconds", label: "耗時", num: true, optional: true, fmt: (v) => v ? FX.num(v, 0) + " 秒" : "—" },
      ];
      FX.clear(tableBox);
      if (!rows.length) { tableBox.appendChild(FX.empty("還沒有回測結果", "先在終端機跑一次回測（只用調參段）。", "python -m fx backtest --segment tune")); return; }
      const view = rows.filter((r) => (!flt.source || sourceKey(r) === flt.source) && (!flt.strategy || (r.strategy_key || r.strategy_title) === flt.strategy)
        && (!flt.symbol || r.symbol === flt.symbol) && (!flt.segment || segKey(r) === flt.segment));
      if (!view.length) { tableBox.appendChild(FX.empty("沒有符合過濾條件的回測", "改一下上面的策略、品種或段。")); return; }
      tableBox.appendChild(h("p.small.muted", null, `${view.length} 次回測` + (view.length < rows.length ? `（共 ${rows.length} 次）` : "")));
      tableBox.appendChild(FX.sortableTable(cols, view, {
        sortKey: "ran_at", asc: false,
        rowClass: (r) => (r.holdout ? "row-holdout " : ""),
        onRow: (r) => FX.go("#/run/" + encodeURIComponent(r.run_id)),
      }));
    }
    const errBox = h("div");
    main.insertBefore(errBox, filterBox);
    let defaults = {};   // 策略代號 → 預設參數；參數欄只列與預設不同的（控制台計劃 P1-8）
    FX.meta().then((m) => {
      const list = Array.isArray(m.strategies) ? m.strategies : Object.values(m.strategies || {});
      defaults = Object.fromEntries(list.map((x) => [x.key, x.params || {}]));
      if (rows.length) render();
      const errs = Object.entries(m.strategy_errors || {});
      if (errs.length) errBox.appendChild(h("div.warn", null, "以下策略加載失敗，暫時不能使用（其他策略不受影響）：",
        ...errs.map(([k, why]) => h("div.small", null, `${k}：${why}`))));
    }).catch(() => {});
    const load = () => FX.get("/api/runs").then((d) => { rows = d.runs; buildFilters(); render(); })
      .catch((e) => FX.clear(tableBox).appendChild(FX.errorBox(e.message, () => { FX.clear(tableBox).appendChild(FX.loading()); load(); })));
    load();
    const onTz = () => render();
    document.addEventListener("fx-tz", onTz);
    return { destroy() { jobs.destroy(); document.removeEventListener("fx-tz", onTz); } };
  };
})();
