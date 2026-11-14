/* 對比頁：2–4 次回測並排統計、參數差異、資金曲線疊圖。 */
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
    const cleanups = [];
    FX.setTitle("回測對比", "回測");
    main.appendChild(h("div.page-head", null, h("h2", null, "回測對比"), h("div.toolbar", null, h("a.btn", { href: "#/runs" }, "返回列表"))));
    if (ids.length < 2 || ids.length > 4) { main.appendChild(FX.errorBox("請在列表裡勾選 2 至 4 次回測再對比。")); return null; }
    const box = h("div", null, FX.loading());
    main.appendChild(box);
    Promise.all(ids.map((id) => Promise.all([FX.get("/api/runs/" + encodeURIComponent(id)), FX.get("/api/runs/" + encodeURIComponent(id) + "/trades")])))
      .then((res) => render(res.map(([d, t]) => ({ ...d, trades: t.trades }))))
      .catch((e) => FX.clear(box).appendChild(FX.errorBox(e.message)));

    function render(runs) {
      FX.clear(box);
      if (runs.some((r) => r.holdout)) box.appendChild(h("div.warn", null, "對比中包含保留段回測。保留段只在最後驗收時使用一次，請不要據此調參。"));
      const basis = (p) => ({ symbol: p.symbol, timeframe: p.timeframe, start: p.start, end: p.end,
        cost: FX.costText(p), sizing: FX.sizingText(p), initial_balance: p.initial_balance });
      const firstBasis = JSON.stringify(basis(runs[0].params));
      const incomparable = runs.some((r) => JSON.stringify(basis(r.params)) !== firstBasis);
      if (incomparable) box.appendChild(h("div.warn.compare-caveat", null,
        "這些回測的品種／週期、區間、成本、倉位或初始資金有差異，統計值和資金曲線不能直接排名。表格保留數值供檢視，但不標示較好或較差。"));
      const colHead = (r, i) => h("th", null, h("span.swatch", { style: { background: FX.PALETTE[i] } }), h("a", { href: "#/run/" + encodeURIComponent(r.run_id) }, `${i + 1}. ${r.strategy.title || r.params.strategy}`),
        h("div.muted.small", null, `${r.params.symbol} ${r.params.timeframe} · ${FX.rangeText(r.params.start, r.params.end)}`), FX.segBadge(r.segment, r.holdout));

      // 統計
      const val = (r, k) => (k === "cost_total" ? (r.summary.cost_usd || {}).total : r.summary[k]);
      const stats = h("table.grid.compare", null,
        h("thead", null, h("tr", null, h("th", null, "指標"), runs.map(colHead))),
        h("tbody", null, METRICS.map(([k, label, fmt, better]) => {
          const vals = runs.map((r) => val(r, k));
          const nums = vals.filter((v) => typeof v === "number");
          const differ = new Set(vals.map((v) => (typeof v === "number" ? v.toPrecision(10) : String(v)))).size > 1;
          const best = !incomparable && better && nums.length > 1 ? (better > 0 ? Math.max(...nums) : Math.min(...nums)) : null;
          const worst = !incomparable && better && nums.length > 1 ? (better > 0 ? Math.min(...nums) : Math.max(...nums)) : null;
          return h("tr", { class: differ ? "differ" : "" }, h("td", null, label), vals.map((v, i) => {
            let cls = "num";
            if (differ && best !== null && v === best) cls += " best";
            else if (differ && worst !== null && v === worst) cls += " worst";
            const base = vals[0];
            const delta = i > 0 && typeof v === "number" && typeof base === "number" && differ ? v - base : null;
            return h("td", { class: cls }, fmt(v), delta !== null && delta !== 0 ? h("div.delta", null, "相對 1：" + (delta > 0 ? "+" : "") + fmt(delta).replace(/^\+/, "")) : null);
          }));
        })));
      box.append(h("h3", null, "統計"), h("p.muted", null, incomparable ? "數值不同的行加底色；比較基礎不一致時不標示優劣。" : "數值不同的行加底色；綠色為較好、紅色為較差（筆數不評好壞）。"), h("div.table-wrap", null, stats));

      // 參數差異
      const prow = [];
      const allKeys = [...new Set(runs.flatMap((r) => Object.keys(r.strategy.params || {})))];
      const labels = Object.assign({}, ...runs.map((r) => r.strategy.param_labels || {}));
      prow.push(["策略", runs.map((r) => r.strategy.title || r.params.strategy)]);
      prow.push(["品種", runs.map((r) => r.params.symbol)], ["判定週期", runs.map((r) => r.params.timeframe)]);
      prow.push(["區間", runs.map((r) => FX.rangeText(r.params.start, r.params.end))]);
      for (const k of allKeys) prow.push([labels[k] || k, runs.map((r) => (r.strategy.params || {})[k])]);
      prow.push(["成本", runs.map((r) => FX.costText(r.params))], ["倉位", runs.map((r) => FX.sizingText(r.params))], ["初始資金", runs.map((r) => FX.num(r.params.initial_balance, 0))]);
      const onlyDiff = h("input", { type: "checkbox" });
      const ptable = h("table.grid.compare", null, h("thead", null, h("tr", null, h("th", null, "參數"), runs.map(colHead))),
        h("tbody", null, prow.map(([k, vs]) => {
          const differ = new Set(vs.map((v) => String(v))).size > 1;
          return h("tr", { class: differ ? "differ" : "same" }, h("td", null, k), vs.map((v) => h("td", null, v === undefined || v === null ? "—" : String(v))));
        })));
      onlyDiff.addEventListener("change", () => ptable.classList.toggle("only-diff", onlyDiff.checked));
      box.append(h("h3", null, "參數"), h("label.muted", null, onlyDiff, " 只看不同的參數"), h("div.table-wrap", null, ptable));

      // 資金曲線疊圖
      const legend = h("div.legend-row", null, runs.map((r, i) => h("span", null, h("span.swatch", { style: { background: FX.PALETTE[i] } }), `${i + 1}. ${r.params.symbol} ${r.params.timeframe} ${FX.paramText(r.strategy.params, r.strategy.param_labels)}`)));
      const cbox = h("div.chart.eq");
      box.append(h("h3", null, "資金曲線"), legend, cbox);
      const chart = LWC.createChart(cbox, FX.wideChart(360));
      runs.forEach((r, i) => {
        chart.addLineSeries({ color: FX.PALETTE[i], lineWidth: 2, priceLineVisible: false, title: String(i + 1) })
          .setData(FX.equityPoints(r.trades.map((t) => t), r.summary.initial_balance || r.params.initial_balance));
      });
      chart.timeScale().fitContent(); setTimeout(() => chart.timeScale().fitContent(), 60);
      const onTz = () => chart.applyOptions({ localization: FX.chartLocalization(), timeScale: { tickMarkFormatter: FX.tickFormatter } });
      document.addEventListener("fx-tz", onTz);
      cleanups.push(() => { document.removeEventListener("fx-tz", onTz); chart.remove(); });
    }
    return { destroy() { for (const f of cleanups) { try { f(); } catch (e) { /* 忽略 */ } } } };
  };
})();
