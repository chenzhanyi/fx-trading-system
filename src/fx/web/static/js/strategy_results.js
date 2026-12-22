/* 策略詳情的本版回測與參數高原。每張圖使用一個已核對的批次、週期及固定參數組合。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const signedMetrics = new Set(["net_pnl_usd", "expectancy_pips", "expectancy_usd", "total_pips"]);

  function reading(value, metric) {
    const digits = metric.unit === "筆" ? 0 : metric.unit === "%" ? 1 : 2;
    const abs = Math.abs(value);
    // 小而非零的樣本仍要看得出正負。
    const text = abs && abs < 10 ** -digits ? Number(value.toPrecision(2)).toString() : FX.num(value, digits);
    return value > 0 && signedMetrics.has(metric.key) ? "+" + text : text;
  }
  const paramValue = (v) => typeof v === "boolean" ? (v ? "開" : "關") : String(v);
  const axisName = (axis) => axis.label || axis.key;
  const fixedText = (chart) => Object.entries(chart.fixed || {}).map(([k, v]) => k + " = " + paramValue(v)).join("、");
  const action = (href, label) => h("a.result-link", { href }, label, h("span", { "aria-hidden": "true" }, " →"));
  const runLink = (id, label) => id ? action("#/run/" + encodeURIComponent(id), label) : null;
  const status = (tone, label) => h("span.result-status", null, FX.dot(tone), label);

  function utcStamp(value) {
    const second = FX.toSec(value);
    if (!Number.isFinite(second)) return "";
    const date = new Date(second * 1000);
    if (!Number.isFinite(date.getTime())) return "";
    const iso = date.toISOString();
    return iso.slice(11, 19) === "00:00:00" ? iso.slice(0, 10) : iso.slice(0, 19).replace("T", " ");
  }
  function scope(row) {
    const start = utcStamp(row.start), end = utcStamp(row.end);
    return h("div.result-scope", null,
      row.symbol || row.timeframe ? h("span.result-market", null, [row.symbol, row.timeframe].filter(Boolean).join(" · ")) : null,
      h("span", null, start && end ? [`${start} 至 ${end}`, h("span.result-period-note", null, "（UTC，終點不含）")] : "回測區間待確認"));
  }
  function detailLink(d, summary) {
    if (summary?.run_id) return runLink(summary.run_id, "查看回測明細");
    if (summary?.source?.startsWith("正式首輪回測") && d.screen?.state === "current") {
      return action("#/screen/" + encodeURIComponent(d.code), "查看篩選明細");
    }
    return d.n_runs > 0 ? action("#/runs?strategy=" + encodeURIComponent(d.code), "查看歷次回測") : null;
  }
  function summaryPane(d, result, metrics) {
    const source = result.summary, link = detailLink(d, source);
    const lead = metrics.find((m) => m.key === "net_pnl_usd") || metrics.find((m) => m.key === "expectancy_pips") || metrics[0];
    const ordered = lead ? [lead, ...metrics.filter((m) => m !== lead)] : [];
    return h("div.result-summary", null,
      h("div.result-title", null, h("h3", null, "本版回測"), result.version != null ? h("span.result-version", null, "v" + result.version) : null),
      source?.depleted ? h("p.warn", null, "這組回測曾耗盡模擬餘額，成績僅供查閱。") : ordered.length ? [
        h("p.result-source", null, source.source), scope(source),
        h("dl.result-metrics", null, ordered.map((m) => h("div.result-metric" + (m === lead ? ".result-lead" : ""), null,
          h("dt", null, m.label), h("dd", null, h("b", { class: signedMetrics.has(m.key) ? FX.signClass(m.value) : "" }, reading(m.value, m)),
            m.unit ? h("span.result-unit", null, m.unit) : null)))),
        metrics.some((m) => m.key === "n_trades" && m.value === 0) ? h("p.result-note", null, "這次回測沒有成交。") : null,
      ] : h("p.result-note", null, result.summary_note || "尚無可核對的本版回測摘要。"),
      link);
  }

  // 布林、數值與文字取值維持原型別。不同軸或不同切片的同名座標各自獨立。
  function prepareChart(chart) {
    if (!chart?.metric || !Array.isArray(chart.axes) || ![1, 2].includes(chart.axes.length) || !Array.isArray(chart.points)) return null;
    if (chart.axes.some((a) => !a?.key || !Array.isArray(a.values) || !a.values.length || new Set(a.values).size !== a.values.length)) return null;
    const indices = chart.axes.map((a) => new Map(a.values.map((v, i) => [v, i])));
    const samples = new Map();
    for (const p of chart.points) {
      if (!p || !Number.isFinite(p.value) || p.coords?.length !== indices.length) continue;
      const x = indices[0].get(p.coords[0]), y = indices.length === 2 ? indices[1].get(p.coords[1]) : 0;
      if (x === undefined || y === undefined) continue;
      const key = x + "," + y;
      if (samples.has(key)) return null;
      samples.set(key, { point: p, x, y });
    }
    return samples.size ? { chart, samples } : null;
  }

  function samplePlot({ chart, samples }) {
    const [xAxis, yAxis] = chart.axes, metric = chart.metric;
    const nx = xAxis.values.length, ny = yAxis ? yAxis.values.length : 1;
    const ordered = Array.from(samples.values()).sort((a, b) => b.y - a.y || a.x - b.x);
    const values = ordered.filter((s) => !s.point.depleted).map((s) => s.point.value);
    const lo = values.length ? Math.min(...values) : 0, hi = values.length ? Math.max(...values) : 0, extent = Math.max(-lo, hi);
    // 同號時依本張圖的實測範圍調節深淺；跨零時正負共用以零為中心的尺度。
    const near = lo > 0 ? lo : hi < 0 ? -hi : 0;
    function shade(v) {
      const relative = extent === near ? 0.5 : (Math.abs(v) - near) / (extent - near);
      const tint = v === 0 ? 0 : near ? 12 + 38 * relative : 50 * relative;
      return `color-mix(in srgb, var(${v < 0 ? "--neg" : "--pos"}) ${tint}%, var(--panel-2))`;
    }
    const review = chart.formal === true && chart.status === "review_required";
    const centre = (p) => review ? p.historical_selected === true
      : chart.formal === true && chart.status === "selected" && p.selected === true;
    const centreLabel = review ? "原選中心" : "高原中心";
    const coordText = (p) => chart.axes.map((a, i) => axisName(a) + " = " + paramValue(p.coords[i])).join("、");
    const valueText = (p) => p.depleted ? "餘額耗盡，僅供查閱" : reading(p.value, metric) + (metric.unit ? " " + metric.unit : "");
    const tradeText = (p) => Number.isFinite(p.n_trades) ? "成交 " + FX.num(p.n_trades, 0) + " 筆" : "";
    const markText = (p) => [centre(p) ? centreLabel : "", p.baseline ? "預設基準" : ""].filter(Boolean).join("、");
    const missing = samples.size < nx * ny;
    const grid = h("div.result-sample-grid", { role: "group", "aria-label": chart.label + "，用方向鍵檢視相鄰樣本",
      style: {
        gridTemplateColumns: (yAxis ? "max-content " : "") + `repeat(${nx}, minmax(58px, 1fr))`,
        gridTemplateRows: `auto repeat(${ny}, 42px)`,
      } });
    const xColumn = yAxis ? 2 : 1;
    // 用單層斜紋保留空缺，即使兩軸很長也只為實際樣本建立格子。
    if (missing) grid.appendChild(h("span.result-unsampled", { "aria-hidden": "true", style: {
      gridColumn: xColumn + " / -1", gridRow: "2 / -1",
    } }));
    xAxis.values.forEach((v, i) => grid.appendChild(h("span.result-xtick", {
      style: { gridColumn: String(xColumn + i), gridRow: "1" }, title: axisName(xAxis) + " = " + paramValue(v),
    }, paramValue(v))));
    if (yAxis) yAxis.values.forEach((v, i) => grid.appendChild(h("span.result-ytick", {
      style: { gridColumn: "1", gridRow: String(ny - i + 1) }, title: axisName(yAxis) + " = " + paramValue(v),
    }, paramValue(v))));

    const readout = h("div.result-sample-readout");
    const description = h("div", { role: "status", "aria-live": "polite", "aria-atomic": "true" });
    const linkBox = h("div.result-sample-link");
    readout.append(description, linkBox);
    let active;
    function select(sample) {
      if (active === sample) return;
      if (active) {
        active.button.setAttribute("tabindex", "-1");
        active.button.setAttribute("aria-pressed", "false");
      }
      active = sample;
      sample.button.setAttribute("tabindex", "0");
      sample.button.setAttribute("aria-pressed", "true");
      const p = sample.point;
      FX.fill(description, h("div.result-coordinates", null, h("span", null, "選取參數"), h("b", null, coordText(p))),
        h("div.result-point-value", null, [metric.label + " " + valueText(p), tradeText(p), markText(p)].filter(Boolean).join(" · ")));
      FX.fill(linkBox, runLink(p.run_id, "這一組的回測"));
    }
    function navigate(e, sample) {
      let next;
      if (e.key === "Home") next = ordered[0];
      else if (e.key === "End") next = ordered.at(-1);
      else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        // 走完一列就進入相鄰列，斜對角的稀疏樣本也能全部用鍵盤檢視。
        next = ordered[ordered.indexOf(sample) + (e.key === "ArrowLeft" ? -1 : 1)];
      } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
        const step = e.key === "ArrowUp" ? 1 : -1;
        const ahead = ordered.filter((s) => (s.y - sample.y) * step > 0);
        ahead.sort((a, b) => (a.y - b.y) * step || Math.abs(a.x - sample.x) - Math.abs(b.x - sample.x));
        next = ahead[0];
      } else return;
      e.preventDefault();
      if (next) { select(next); next.button.focus(); }
    }
    let initial = null;
    for (const sample of ordered) {
      const { point: p, x, y } = sample;
      const primary = centre(p), marker = markText(p);
      const label = [coordText(p), metric.label + " " + valueText(p), tradeText(p), marker].filter(Boolean).join("，");
      sample.button = h("button.result-sample", {
        type: "button", tabindex: "-1", "aria-label": label, title: label, "aria-pressed": "false",
        style: { gridColumn: String(x + xColumn), gridRow: String(ny - y + 1), backgroundColor: p.depleted ? "var(--panel-2)" : shade(p.value) },
        onclick: () => select(sample), onfocus: () => select(sample), onkeydown: (e) => navigate(e, sample),
      }, (primary || p.baseline) ? h("span.result-marker", { "aria-hidden": "true" }, primary ? "◆" : "○") : null,
      p.depleted ? h("span.neg", null, "耗盡") : reading(p.value, metric));
      grid.appendChild(sample.button);
      if (!initial || primary || (p.baseline && !centre(initial.point))) initial = sample;
    }
    select(initial);
    const scroll = h("div.result-plot-scroll", null, grid);
    requestAnimationFrame(() => {
      if (!scroll.isConnected || !scroll.getBoundingClientRect) return;
      const box = scroll.getBoundingClientRect(), cell = active.button.getBoundingClientRect();
      if (cell.left < box.left || cell.right > box.right) scroll.scrollLeft += (cell.left + cell.right - box.left - box.right) / 2;
      if (cell.top < box.top || cell.bottom > box.bottom) scroll.scrollTop += (cell.top + cell.bottom - box.top - box.bottom) / 2;
    });
    const scale = h("span.result-scale", { "aria-label": `本圖最小值 ${reading(lo, metric)}，最大值 ${reading(hi, metric)}` },
      reading(lo, metric), hi !== lo ? [h("i", { style: {
        background: `linear-gradient(to right, ${shade(lo)}, ${lo < 0 && hi > 0 ? `var(--panel-2) ${-lo / (hi - lo) * 100}%, ` : ""}${shade(hi)})`,
      } }), reading(hi, metric)] : null);
    const options = ordered.map((s) => s.point);
    return h("figure.result-plot", null,
      h("figcaption.result-axes", null, chart.axes.map((a, i) => h("span", null, i ? "縱軸 " : "橫軸 ", h("b", { title: a.meaning || a.key }, axisName(a))))),
      scroll,
      h("div.result-legend", null, h("b", null, metric.label + (metric.unit ? "（" + metric.unit + "）" : "")), values.length ? scale : null,
        options.some((p) => p.depleted) ? h("span.result-key", null, "耗盡組不計入色階") : null,
        missing ? h("span.result-key", null, h("i.result-unsampled", { "aria-hidden": "true" }), "無數值") : null,
        options.some(centre) ? h("span.result-key", null, "◆ " + centreLabel) : null,
        options.some((p) => p.baseline && !centre(p)) ? h("span.result-key", null, "○ 預設基準") : null),
      readout);
  }

  function chartPane(charts, params = []) {
    const verdict = h("span"), source = h("div");
    const contents = h("div.result-chart-content");
    const meanings = new Map(params.map((p) => [p.name, p.meaning]));
    const batches = [...new Set(charts.map(({ chart }) => chart.label).filter((s) => / · [0-9a-f]{12}/.test(s)))];
    const caption = (chart) => {
      const index = batches.indexOf(chart.label);
      if (index < 0) return chart.label;
      const name = chart.label.split(" · ")[0];
      return batches.length > 1 ? name + "（第 " + (index + 1) + " 組）" : name;
    };
    const key = (c) => JSON.stringify([c.label, c.symbol, c.timeframe, c.start, c.end, c.metric.key, c.axes.map((a) => a.key)]);
    const first = charts[0].chart;
    const oneGrid = charts.every(({ chart }) => key(chart) === key(first)) && charts.some(({ chart }) => fixedText(chart));
    const fixedKeys = Object.keys(first.fixed || {});
    const single = oneGrid && fixedKeys.length === 1 && charts.every(({ chart }) =>
      Object.keys(chart.fixed || {}).length === 1 && Object.hasOwn(chart.fixed, fixedKeys[0]));
    const menuLabel = single ? "固定 " + fixedKeys[0] : oneGrid ? "固定參數" : "比較條件";
    const menu = charts.length > 1 ? h("label.result-chart-menu", null, h("span", { title: single ? meanings.get(fixedKeys[0]) : null }, menuLabel),
      h("select", { onchange: (e) => draw(charts[Number(e.target.value)]) }, charts.map(({ chart }, i) => {
        const fixed = fixedText(chart);
        const label = single ? paramValue(chart.fixed[fixedKeys[0]]) : oneGrid ? fixed :
          [Object.keys(chart.fixed || {}).length <= 2 && fixed ? "固定 " + fixed : "", chart.axes.map(axisName).join(" × "),
            caption(chart), chart.symbol, chart.timeframe].filter(Boolean).join(" · ");
        return h("option", { value: String(i) }, label);
      }))) : null;
    function draw(prepared) {
      const { chart } = prepared, fixed = fixedText(chart);
      const selected = chart.formal && chart.status === "selected", failed = chart.formal && chart.status === "first_batch_fail";
      const review = chart.formal && chart.status === "review_required";
      FX.fill(verdict, review ? status("warn", "有組合耗盡餘額，原選中心待核實")
        : selected ? status("ok", "本批已選定高原中心") : failed ? status("warn", "本批未找到合格高原") : status("idle", "正式高原待確認"));
      FX.fill(source, h("p.result-source", { title: chart.label }, caption(chart)), scope(chart));
      const count = Object.keys(chart.fixed || {}).length;
      let conditions = null;
      if (fixed && !(oneGrid && menu)) {
        conditions = count > 2 ? h("details.result-fixed", null, h("summary", null, "查看 ", count, " 項固定參數"), h("b", null, fixed)) :
          h("p.result-fixed", null, h("span", null, "固定參數"), " ", h("b", null, fixed));
      }
      const axes = chart.axes.map((a) => ({ ...a, meaning: meanings.get(a.key) }));
      FX.fill(contents, conditions, samplePlot({ ...prepared, chart: { ...chart, axes } }));
    }
    draw(charts[0]);
    return h("div.result-chart", null, h("div.result-title", null, h("h3", null, "參數高原圖"), verdict), source, menu, contents);
  }

  FX.previousSelection = function (d) {
    const past = d.results?.previous_selection;
    const current = d.freeze?.version;
    if (d.unstable || d.freeze?.status !== "frozen" || !Number.isInteger(past?.version) || past.version < 1 ||
        d.results.version !== current || d.version !== current || past.version >= current || !Array.isArray(past.charts)) return null;
    const charts = past.charts.filter((c) => c?.formal === true && ["selected", "review_required"].includes(c.status)).map(prepareChart).filter(Boolean);
    if (!charts.length) return null;
    const section = h("details.panel.catalog-fold", null, h("summary", null, "查看選參來源版 v" + past.version + " 的高原圖"));
    section.addEventListener("toggle", () => {
      if (!section.open || section.childElementCount > 1) return;
      section.append(h("p.muted", null, "這張圖只顯示 v" + past.version + " 的選參結果。v" + current + " 的成績另行核對。"),
        h("div.strategy-results", null, chartPane(charts)));
    });
    return section;
  };

  FX.strategyResults = function (d) {
    let result = d.results || {};
    const current = d.version ?? d.freeze?.version;
    if (d.unstable || (current != null && (result.summary || result.charts?.length) && String(current) !== String(result.version))) {
      result = { summary_note: "回測記錄與目前版本仍待核對。" };
    }
    const metrics = Array.isArray(result.summary?.metrics) ? result.summary.metrics.filter((m) => m?.label && Number.isFinite(m.value)) : [];
    const charts = Array.isArray(result.charts) ? result.charts.map(prepareChart).filter(Boolean) : [];
    if (!metrics.length && !charts.length) {
      let link = detailLink(d), next = "";
      if (d.unstable) next = "請稍後重新整理。";
      else if (d.gen && (!d.has_code || d.load_error)) link = action("#/gen/" + encodeURIComponent(d.code), "查看生成流程");
      else if (d.has_code && !d.load_error && (d.freeze?.status === "frozen" || d.builtin)) next = "可從「跑一次回測」查看單次結果。";
      else if (!link && d.has_sheet) next = d.has_code ? "請先完成本版的校驗與凍結。" : "請先完成策略實現與凍結。";
      return h("section.panel.strategy-results.result-empty", { "aria-label": "本版回測與參數高原圖" },
        h("div.result-title", null, h("h3", null, "本版回測與參數高原圖"), status("idle", "待確認")),
        h("p.result-note", null, result.summary_note || result.chart_note || "尚無可核對本版的回測與參數樣本。", next ? " " + next : "", link ? [" ", link] : null));
    }
    return h("section.panel.strategy-results", { "aria-label": "本版回測與參數高原圖" },
      h("div.result-layout" + (charts.length ? ".result-with-chart" : ""), null, summaryPane(d, result, metrics),
        charts.length ? chartPane(charts, d.params) : h("p.result-chart-note", null, h("b", null, "參數高原圖"), " ",
          result.chart_note || "尚無可核對本版的參數樣本。")));
  };
})();
