(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const mounted = new WeakMap();

  function utcTime(value) {
    return h("time", { datetime: value }, value.replace("T", " ").replace(/(?:\+00:00|Z)$/, ""));
  }

  function results(report) {
    const headers = ["管道／品種", "完整平倉筆數", "勝率", "每筆期望（點）", "每筆期望（美元）",
      "最大已實現回撤（美元）", "總成本（美元）"];
    const rows = report.rows.map((row) => {
      const m = row.metrics;
      return h("tr", null, h("th", { scope: "row" }, row.id, h("div.small.muted", null, row.symbol || "")),
        h("td", null, m?.n_trades ?? "—"), h("td", null, FX.pct(m?.win_rate)),
        h("td", null, FX.num(m?.expectancy_pips)), h("td", null, FX.num(m?.expectancy_usd)),
        h("td", null, FX.num(m?.max_drawdown_usd)), h("td", null, FX.num(m?.cost_usd)));
    });
    return h("div", null,
      report.start ? h("p", null, "共同時段（UTC）　", utcTime(report.start), " 至 ", utcTime(report.end)) : null,
      report.comparable ? null : h("div.warn", null, h("strong", null, "不足以比較"),
        h("ul", null, report.reasons.map((msg) => h("li", null, msg)))),
      report.start ? h("div.table-wrap", null, h("table.grid", null,
        h("thead", null, h("tr", null, headers.map((label) => h("th", { scope: "col" }, label)))),
        h("tbody", null, rows))) : null);
  }

  window.loadShadowOverlap = function () {
    const host = document.getElementById("shadow-overlap");
    if (!host) return;
    if (mounted.has(host)) return mounted.get(host)();
    let available = null, sequence = 0;
    const selected = new Set();
    const choices = h("div.toolbar", { role: "group", "aria-label": "選擇比較的影子管道",
      style: { maxHeight: "12rem", overflowY: "auto", overflowWrap: "anywhere", marginBlock: "10px" } });
    const output = h("div", { "aria-live": "polite" });
    const all = h("button.btn", { type: "button", disabled: true, onclick: () => {
      for (const input of choices.querySelectorAll("input")) {
        input.checked = true;
        selected.add(input.value);
      }
      refresh();
    } }, "全選");
    const reload = h("button.btn", { type: "button", onclick: refresh }, "重新整理");

    function showOptions(ids) {
      if (available && ids.length === available.length && ids.every((id, i) => id === available[i])) return;
      available = ids;
      for (const id of selected) if (!ids.includes(id)) selected.delete(id);
      all.disabled = !ids.length;
      FX.fill(choices, ...ids.map((id) => h("label", null,
        h("input", { type: "checkbox", value: id, checked: selected.has(id), onchange: (event) => {
          if (event.target.checked) selected.add(id);
          else selected.delete(id);
          refresh();
        } }), " ", id)));
    }

    async function refresh() {
      const request = ++sequence;
      const ids = [...selected];
      const path = "/api/diag/shadow-overlap" + (ids.length ? "?pipelines=" + encodeURIComponent(ids.join(",")) : "");
      FX.fill(output, FX.loading("讀取共同時段…"));
      try {
        const report = await FX.get(path, { token: true });
        if (sequence !== request || !host.isConnected) return;
        showOptions(report.available);
        if (report.available.length < 2) {
          FX.fill(output, h("p.small.muted", null, "不足以比較。目前至少需要兩條影子管道。"));
        } else if (ids.length < 2) {
          FX.fill(output, h("p.small.muted", null, "請勾選至少兩條影子管道。"));
        } else {
          FX.fill(output, results(report));
        }
      } catch (err) {
        if (sequence === request && host.isConnected) FX.fill(output, FX.errorBox(err.message, refresh));
      }
    }
    host.classList.add("panel");
    FX.fill(host, h("h3", { style: { marginTop: 0 } }, "共同時段比較"),
      h("p.small.muted", null, "只計入在共同時段內開倉並平倉的交易。比較需滿 14 天，每條管道至少有 1 筆完整平倉。"),
      choices, h("div.toolbar", null, all, reload), output);
    mounted.set(host, refresh);
    return refresh();
  };
})();
