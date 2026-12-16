/* Solely reads the recorded tuning series or the selected local shadow journals. */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const TRIAL = "/api/diag/selector-rotation";
  const num = (v, d = 2) => v == null ? "—" : FX.num(v, d);
  const utc = v => v.replace("T", " ").replace(/(?:\+00:00|Z)$/, "");
  const note = text => h("p.small.muted", null, text);
  const option = (value, label, selected) => h("option", { value, selected }, label);
  function grid(labels, rows) {
    return h("div.table-wrap", null, h("table.grid", null,
      h("thead", null, h("tr", null, labels.map(t => h("th", { scope: "col" }, t)))),
      h("tbody", null, rows.map(row => h("tr", null,
        row.map((v, i) => i ? h("td", null, v) : h("th", { scope: "row" }, v)))))));
  }

  function walkForward(wf) {
    if (!wf?.ok) return h("div.warn", null, wf?.reason || "資料不足，無法逐年比較。");
    const methods = [["top_k", "逐年重選"], ["fixed", "固定首年前 k"],
      ["equal_all", "全體等權"], ["random_k", "隨機中位數"]];
    const rows = wf.years.map(y => [y, ...methods.map(([key]) => {
      const cell = wf.methods[key][y];
      return num(key === "random_k" ? cell.median_return : cell.mean_return, 3);
    })]);
    const picks = wf.years.map(y => [y, wf.methods.top_k[y].codes.join("、"),
      FX.pct(wf.methods.top_k[y].positive_month_share), FX.pct(wf.methods.fixed[y].positive_month_share),
      FX.pct(wf.methods.equal_all[y].positive_month_share), FX.pct(wf.methods.random_k[y].positive_month_share)]);
    return h("div", null, h("p", null, wf.verdict),
      grid(["年份", ...methods.map(m => m[1])], rows),
      note("各欄為風險標準化的月均損益。隨機欄取各年 " + wf.random_draws + " 組抽樣的中位數。"),
      h("details", null, h("summary", null, "查看入選名單及正報酬月占比"),
        h("p", null, "固定組　", wf.fixed_codes.join("、")),
        grid(["年份", "逐年名單", "逐年重選", "固定組", "全體等權", "隨機平均"], picks)));
  }

  function stability(host, state) {
    let request = 0;
    async function refresh() {
      const id = ++request;
      const q = new URLSearchParams({ all: state.all, k: state.k });
      if (state.symbol) q.set("symbol", state.symbol);
      FX.fill(host, FX.loading("讀取排序結果…"));
      try {
        const r = await FX.get("/api/selector/stability?" + q);
        if (id !== request || !host.isConnected) return;
        function choose(label, key, options) {
          return h("label", null, label + " ", h("select", { "aria-label": label,
            onchange: e => { state[key] = e.target.value; refresh(); } },
          options.map(([value, text]) => option(value, text, value === state[key]))));
        }
        const controls = h("div.toolbar", null,
          choose("品種", "symbol", [["", "全部品種（研究比較）"],
            ...(r.symbols || []).map(s => [s, s + " · " + r.symbol_counts[s]])]),
          choose("候選範圍", "all", [["0", "只看首輪通過"], ["1", "含未通過（研究用）"]]),
          choose("挑選個數", "k", [1, 2, 3, 4, 5].map(i => [String(i), "前 " + i + " 名"])),
          h("button.btn.ghost", { type: "button", onclick: refresh }, "重新整理"));
        const rows = r.ranking.map(v => [v.rank ?? "—",
          h("a.mono", { href: "#/strategies/" + encodeURIComponent(v.code) }, v.code,
            v.version == null ? "" : " · v" + v.version), v.symbol,
          num(v.score, 3), num(v.adjusted_score, 3), num(v.max_corr_with_picked),
          v.metrics.active_months, FX.pct(v.metrics.positive_month_share),
          FX.pct(v.metrics.positive_year_share), v.reason]);
        FX.fill(host, h("section.panel", null, controls,
          r.warnings.map(text => note(text)),
          r.skipped.length ? h("details", null, h("summary", null, "略過 " + r.skipped.length + " 份記錄"),
            h("ul", null, r.skipped.map(v => h("li", null, v.code + "　" + v.reason)))) : null),
        r.candidates ? h("section.panel", null, h("h3", null, "逐年檢驗"),
          note("各年只用年初之前的月資料重選，再檢查當年表現。"), walkForward(r.walk_forward)) : null,
        h("section.panel", null, h("h3", null, "穩定度排名 · " + r.candidates + " 個候選"),
          rows.length ? grid(["名次", "策略與記錄版本", "品種", "穩定度", "調整後", "最大相關",
            "有效月數", "盈利月占比", "盈利年占比", "說明"], rows)
            : FX.empty("沒有候選策略", state.all === "0" ? "目前沒有通過第一輪的策略，可切換到研究用檢視方法"
              : "此範圍沒有可用的調參序列。")));
      } catch (err) {
        if (id === request && host.isConnected) FX.fill(host, FX.errorBox(err.message, refresh),
          h("button.btn", { type: "button", onclick: () => {
            Object.assign(state, { symbol: "", all: "0", k: "3" }); refresh();
          } }, "清除篩選"));
      }
    }
    return refresh();
  }

  function results(r) {
    const m = r.methods;
    const rows = r.pipelines.map(p => [p.id, p.version ?? "—", p.closed ?? "—", p.missing ?? "—"]);
    return h("section.panel", null, h("h3", null, r.symbol + " · 影子帳本試算"),
      note("共同時段（UTC）　" + utc(r.start) + " 至 " + utc(r.end)),
      r.outstanding ? h("div.warn", null, "截止時仍有未結束的部位或指令，未計浮動損益。") : null,
      r.ok ? h("div", null, grid(["方法", "累計淨點數", "對照方式"], [
        ["輪換", num(m.rotation), "切換 " + r.switches + " 次"],
        ["固定", num(m.fixed), r.fixed], ["等權", num(m.equal_all), "每條管道等額分配"],
        ["隨機中位數", num(m.random_median), r.random_draws + " 次模擬，5% 至 95% 分位為 "
          + num(m.random_p05) + " 至 " + num(m.random_p95) + " 點"]]),
        note("首次選取後，全組共 " + r.evaluated_exits + " 筆完整平倉。")) :
        h("div.warn", null, r.reason),
      grid(["管道", "版本", "完整平倉", "尚缺筆數"], rows),
      r.decisions.length ? h("details", null, h("summary", null, "檢視 " + r.decisions.length + " 次選取依據"),
        note("另有 " + r.blocked_events + " 個結算時點因仍有持倉或指令而略過。"),
        grid(["決定時間（UTC）", "選取管道", "原因", "各管道每筆平均淨點數"],
          r.decisions.map(d => [utc(d.at), d.selected, d.reason,
            Object.entries(d.scores).map(([id, v]) => h("div", null, id + "　" + num(v)))]))) : null);
  }

  async function rotation(host) {
    FX.fill(host, FX.loading("讀取本機影子清單…"));
    try {
      const data = await FX.get(TRIAL, { token: true });
      if (!host.isConnected) return;
      const output = h("div", { "aria-live": "polite" });
      let request = 0;
      const valid = data.available.filter(v => v.symbol);
      const group = h("select", { name: "symbol", "aria-label": "試算品種", onchange: showChoices },
        [...new Set(valid.map(v => v.symbol))].sort().map(s => option(s, s, false)));
      const choices = h("div.selector-choices", { role: "group", "aria-label": "影子管道" });
      const run = h("button.btn.primary", { type: "submit", disabled: true }, "執行唯讀試算");
      const selected = () => Array.from(choices.querySelectorAll("input:checked"), f => f.value);
      function changed() {
        ++request;
        run.disabled = selected().length < 2;
        FX.clear(output);
      }
      function showChoices() {
        const list = valid.filter(v => v.symbol === group.value);
        FX.fill(choices, list.length < 2 ? note("這個品種目前少於兩條可讀管道。") : null,
          list.map(v => h("label", null, h("input", { type: "checkbox", value: v.id }), " ", v.id,
            v.version == null ? "" : " · v" + v.version)));
        changed();
      }
      function field(name, label, min, step = 1) {
        return h("label", null, label, h("input", { name, type: "number", min, step, required: true }));
      }
      async function submit(event) {
        event.preventDefault();
        if (selected().length < 2) return;
        const id = ++request;
        const q = new URLSearchParams(new FormData(form));
        q.delete("symbol");
        q.set("pipelines", selected().join(","));
        run.disabled = true;
        FX.fill(output, FX.loading("核對共同時段及切換條件…"));
        try {
          const report = await FX.get(TRIAL + "?" + q, { token: true });
          if (id === request && host.isConnected) FX.fill(output, results(report));
        } catch (err) {
          if (id === request && host.isConnected) FX.fill(output, FX.errorBox(err.message));
        } finally {
          if (id === request) run.disabled = false;
        }
      }
      const form = h("form.panel", { onsubmit: submit, oninput: changed },
        h("h3", null, "同品種影子輪換"), note(data.warning),
        h("div.toolbar", null, h("label", null, "試算品種 ", group),
          h("span.small.muted", null, "勾選至少兩條管道")),
        choices, data.available.filter(v => v.error).map(v => h("div.warn", null, v.id + "　" + v.error)),
        h("div.selector-fields", null, field("window", "最近平倉窗口（筆）", 1),
          field("min_trades", "每條最少平倉（筆）", 1), field("hold_days", "最短持有（天）", 0),
          field("buffer_pips", "切換差距（點）", 0, "any")),
        note("最少筆數須涵蓋整個窗口。全組都空倉且沒有待處理指令時，才按最近每筆平均淨點數比較。領先幅度須大於指定差距。"),
        h("div.toolbar", null, run, h("span.small.muted", null, "僅用於本次試算，不保存參數。")));
      FX.fill(host, form, output);
      showChoices();
    } catch (err) {
      if (host.isConnected) FX.fill(host, FX.errorBox(err.message, () => rotation(host)));
    }
  }

  FX.views.selector = function (main) {
    FX.setTitle("策略排序");
    const state = { symbol: "", all: "0", k: "3" };
    const body = h("div.selector-body");
    const modes = [stability, rotation];
    function open(mode) {
      buttons.forEach((b, i) => b.setAttribute("aria-pressed", String(mode === i)));
      const host = h("div");
      FX.fill(body, host);
      modes[mode](host, state);
    }
    const buttons = ["調參段排名", "影子輪換試算"].map((title, i) =>
      h("button.btn", { type: "button", onclick: () => open(i) }, title));
    FX.fill(main, h("section.panel", null, h("div.panel-head", null, h("h2", null, "策略排序"),
      h("div.toolbar.selector-modes", { role: "group", "aria-label": "研究項目" }, buttons))), body);
    open(0);
  };
})();
