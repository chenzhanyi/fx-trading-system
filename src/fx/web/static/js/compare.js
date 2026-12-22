/* 對比頁：2–4 次回測並排統計、參數差異、資金曲線。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const LWC = window.LightweightCharts;

  // better: 1 = 越大越好，-1 = 越小越好，0 = 不評好壞
  const METRICS = [
    ["n_trades", "成交筆數", (v) => FX.num(v, 0), 0],
    ["win_rate", "勝率", (v) => FX.pct(v), 1],
    ["payoff_ratio", "盈虧比", (v) => FX.num(v, 2), 1],
    ["net_pnl_usd", "淨盈虧（美元）", (v) => FX.usd(v, true), 1],
    ["final_balance", "最終資金", (v) => FX.usd(v), 1],
    ["expectancy_usd", "每筆期望（美元）", (v) => FX.usd(v, true), 1],
    ["expectancy_pips", "每筆期望（點）", (v) => (v > 0 ? "+" : "") + FX.num(v, 2), 1],
    ["avg_win_usd", "平均盈利", (v) => FX.usd(v), 1],
    ["avg_loss_usd", "平均虧損", (v) => FX.usd(v), 1],
    ["max_drawdown_usd", "最大回撤（美元）", (v) => FX.usd(v), -1],
    ["max_drawdown_pct", "最大回撤（%）", (v) => FX.pctRaw(v), -1],
    ["cost_total", "成本合計（美元）", (v) => FX.usd(v), -1],
    ["n_rejects", "被拒指令", (v) => FX.num(v, 0), -1],
  ];

  FX.views.compare = function (main, ids) {
    const cleanups = []; let destroyed = false;
    FX.setTitle("回測對比", "回測");
    main.appendChild(h("div.page-head", null, h("h2", null, "回測對比"), h("div.toolbar", null, h("a.btn", { href: "#/runs" }, "返回列表"))));
    if (ids.length < 2 || ids.length > 4) { main.appendChild(FX.errorBox("請在列表裡勾選 2 至 4 次回測再對比。")); return null; }
    const box = h("div", null, FX.loading());
    main.appendChild(box);
    const qs = ids.map(encodeURIComponent).join(",");
    Promise.all([FX.get("/api/compare?ids=" + qs), ...ids.map((id) => Promise.all([
      FX.get("/api/runs/" + encodeURIComponent(id)), FX.get("/api/runs/" + encodeURIComponent(id) + "/trades")
    ]))]).then(([comparison, ...res]) => render(comparison, res.map(([d, t]) => ({ ...d, trades: t.trades }))))
      .catch((e) => { if (!destroyed) FX.clear(box).appendChild(FX.errorBox(e.message)); });

    function render(comparison, runs) {
      if (destroyed) return;
      FX.clear(box);
      if (runs.some((r) => r.holdout)) box.appendChild(h("div.warn", null, "對比中包含保留段回測。保留段只在最後驗收時使用一次，請不要據此調參。"));
      const status = comparison.status;
      const statusText = status === "aligned" ? "比較基礎一致" : status === "reference_only" ? "僅供參考" : "比較基礎不一致";
      box.appendChild(h("div", { class: status === "aligned" ? "badge" : "warn compare-caveat" }, statusText));
      if (comparison.depleted_runs?.length) {
        const numbers = runs.flatMap((run, i) => comparison.depleted_runs.includes(run.run_id) ? [i + 1] : []);
        box.appendChild(h("p.warn", null, "第 " + numbers.join("、") + " 組曾耗盡模擬餘額，這次比較不排名。"));
      }
      if (status !== "aligned") {
        const evidence = [...(comparison.mismatched_fields || []).map((x) => ({ ...x, _kind: "不同" })), ...(comparison.missing_fields || []).map((x) => ({ ...x, _kind: "缺失" }))];
        if (evidence.length) {
          const evidenceRows = evidence.map((item) => h("tr.differ", null, h("td", null, item._kind), h("td", null, item.label || item.field), runs.map((_, i) => {
              const missing = (item.missing_run_indices || []).includes(i);
              const v = item.values && item.values[i];
              let shown;
              if (missing || v === undefined) shown = "未記錄";
              else if (v === null && item.field === "segment") shown = "自訂區間";
              else if (v === null) shown = "不適用";
              else if (typeof v === "boolean" && item.field === "holdout") shown = v ? "是" : "否";
              else if (typeof v === "boolean" && item.field === "spread_floor_enabled") shown = v ? "啟用" : "停用";
              else shown = typeof v === "object" ? JSON.stringify(v) : String(v);
              return h("td", null, shown);
          })));
          const evidenceTable = h("table.grid", null,
            h("thead", null, h("tr", null, h("th", null, "類型"), h("th", null, "欄位"), runs.map((r, i) => h("th", null, `${i + 1}. ${r.strategy.title || r.params.strategy}`)))),
            h("tbody", null, evidenceRows));
          box.appendChild(h("section", null, h("h3", null, "比較差異與缺失欄位"), h("div.table-wrap", null, evidenceTable)));
        }
      }
      const flags = comparison.ui || {};
      const colHead = (r, i) => h("th", null, h("span.swatch", { style: { background: FX.PALETTE[i] } }), h("a", { href: "#/run/" + encodeURIComponent(r.run_id) }, `${i + 1}. ${r.strategy.title || r.params.strategy}`),
        h("div.muted.small", null, `${r.params.symbol} ${r.params.timeframe} · ${FX.rangeText(r.params.start, r.params.end)}`), FX.segBadge(r.segment, r.holdout));
      const val = (r, k) => (k === "cost_total" ? (r.summary.cost_usd || {}).total : r.summary[k]);
      const stats = h("table.grid.compare", null,
        h("thead", null, h("tr", null, h("th", null, "指標"), runs.map(colHead))),
        h("tbody", null, METRICS.map(([k, label, fmt, better]) => {
          const vals = runs.map((r) => val(r, k));
          const differ = new Set(vals.map((v) => (typeof v === "number" ? v.toPrecision(10) : String(v)))).size > 1;
          const nums = vals.filter((v) => typeof v === "number");
          const rank = flags.rank === true && better && nums.length > 1;
          const best = rank ? (better > 0 ? Math.max(...nums) : Math.min(...nums)) : null;
          const worst = rank ? (better > 0 ? Math.min(...nums) : Math.max(...nums)) : null;
          return h("tr", { class: differ ? "differ" : "" }, h("td", null, label), vals.map((v, i) => {
            let cls = "num";
            if (differ && best !== null && v === best) cls += " best";
            else if (differ && worst !== null && v === worst) cls += " worst";
            const delta = flags.deltas === true && i > 0 && typeof v === "number" && typeof vals[0] === "number" && differ ? v - vals[0] : null;
            return h("td", { class: cls }, fmt(v), delta !== null && delta !== 0 ? h("div.delta", null, "相對 1：" + (delta > 0 ? "+" : "") + fmt(delta).replace(/^\+/, "")) : null);
          }));
        })));
      box.append(h("h3", null, "統計"), h("p.muted", null, status === "aligned" ? "數值不同的行加底色；綠色為較好、紅色為較差（筆數不評好壞）。" : "數值不同的行加底色。"), h("div.table-wrap", null, stats));

      const prow = [];
      const allKeys = [...new Set(runs.flatMap((r) => Object.keys(r.strategy.params || {})))];
      const labels = Object.assign({}, ...runs.map((r) => r.strategy.param_labels || {}));
      prow.push(["策略", runs.map((r) => r.strategy.title || r.params.strategy)]);
      prow.push(["品種", runs.map((r) => r.params.symbol)], ["判定週期", runs.map((r) => r.params.timeframe)]);
      prow.push(["區間", runs.map((r) => FX.rangeText(r.params.start, r.params.end))]);
      for (const k of allKeys) prow.push([labels[k] || k, runs.map((r) => (r.strategy.params || {})[k])]);
      prow.push(["成本", runs.map((r) => FX.costText({ ...r.params, ...(r.comparison_basis || {}).fields }))], ["倉位", runs.map((r) => FX.sizingText(r.params))], ["初始資金", runs.map((r) => FX.num(r.params.initial_balance, 0))]);
      const onlyDiff = h("input", { type: "checkbox" });
      const ptable = h("table.grid.compare", null, h("thead", null, h("tr", null, h("th", null, "參數"), runs.map(colHead))),
        h("tbody", null, prow.map(([k, vs]) => {
          const differ = new Set(vs.map((v) => String(v))).size > 1;
          return h("tr", { class: differ ? "differ" : "same" }, h("td", null, k), vs.map((v) => h("td", null, v === undefined || v === null ? "—" : String(v))));
        })));
      onlyDiff.addEventListener("change", () => ptable.classList.toggle("only-diff", onlyDiff.checked));
      box.append(h("h3", null, "參數"), h("label.muted", null, onlyDiff, " 只看不同的參數"), h("div.table-wrap", null, ptable));

      let chartBox = null;
      const renderChart = () => {
        if (destroyed || chartBox) return null;
        chartBox = h("div.chart.eq");
        chartBox.dataset.ready = "true";
        const legend = h("div.legend-row", null, runs.map((r, i) => h("span", null, h("span.swatch", { style: { background: FX.PALETTE[i] } }), `${i + 1}. ${r.params.symbol} ${r.params.timeframe} ${FX.paramText(r.strategy.params, r.strategy.param_labels)}`)));
        box.append(legend, chartBox);
        const chart = LWC.createChart(chartBox, FX.wideChart(360));
        runs.forEach((r, i) => chart.addLineSeries({ color: FX.PALETTE[i], lineWidth: 2, priceLineVisible: false, title: String(i + 1) })
          .setData(FX.equityPoints(r.trades || [], r.summary.initial_balance || r.params.initial_balance)));
        chart.timeScale().fitContent(); const fitTimer = setTimeout(() => { if (!destroyed) chart.timeScale().fitContent(); }, 60);
        const onTz = () => chart.applyOptions({ localization: FX.chartLocalization(), timeScale: { tickMarkFormatter: FX.tickFormatter } });
        document.addEventListener("fx-tz", onTz);
        cleanups.push(() => { clearTimeout(fitTimer); document.removeEventListener("fx-tz", onTz); chart.remove(); });
      };
      box.appendChild(h("h3", null, "資金曲線"));
      if (flags.overlay_default === true) {
        renderChart();
      } else {
        const advice = status === "reference_only" ? "比較證據不足，資金曲線疊加可能造成誤讀。" : "比較口徑不同，資金曲線疊加可能造成誤讀。";
        box.append(h("div.warn", null, advice), h("button.btn", { type: "button", onclick: () => {
          if (!destroyed && !chartBox) {
            renderChart();
            box.appendChild(h("div.warn", null, advice));
          }
        } }, status === "reference_only" ? "仍要疊圖（證據不足，僅供參考）" : "仍要疊圖（口徑不同，僅供參考）"));
      }
    }
    return { destroy() { destroyed = true; for (const f of cleanups) { try { f(); } catch (e) { /* 忽略 */ } } } };
  };
})();
