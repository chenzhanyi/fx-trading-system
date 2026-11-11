/* 策略篩選：列表與單個策略的五道門明細。只讀命令行篩選寫下的記錄，不在這裡觸發篩選。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const GATES = [
    { id: "1", name: "交易筆數", tip: "調參段全段的成交筆數要夠多，太少的成績說明不了問題" },
    { id: "2", name: "扣成本後賺錢", tip: "同一次回測，扣掉點差後平均每筆是正的" },
    { id: "3", name: "成本加重", tip: "把滑點、點差加大後重跑，每一檔平均每筆仍是正的" },
    { id: "4", name: "參數微調", tip: "可調的參數各往上、往下挪一步，大多數仍賺錢，且沒有一挪就大虧" },
    { id: "5", name: "驗證段", tip: "前四道都過才看驗證段——一段沒用來調參、也不許反覆看的數據" },
  ];
  const ST = { pass: ["通過", "ok"], fail: ["不通過", "neg"], unchecked: ["未查", "muted"], not_run: ["未跑", "muted"] };
  const stText = (s) => (ST[s] || [s])[0];
  const stCell = (s) => h("span." + ((ST[s] || [])[1] || "muted"), null, stText(s));
  const pips = (x) => (x === null || x === undefined ? "—" : FX.pips(x, true) + " 點");

  function freezeBadge(fz) {
    const cls = fz.status === "frozen" ? "span.badge.frozen" : fz.status === "mismatch" ? "span.badge.fault" : "span.badge.idle";
    return h(cls, null, fz.label);
  }
  function corrText(r) {
    if (!r.passed) return "—";
    return r.correlation ? r.correlation.label : "還沒比較";
  }
  function stale(r) {
    return r.record_state === "stale" ? h("div.small.neg", null, `記錄是 v${r.record_version} 的，與現在的策略不符，需重新篩選`) : null;
  }

  FX.views.screenList = function (main) {
    FX.setTitle("策略篩選");
    const box = h("div", null, FX.loading());
    main.append(h("div.page-head", null, h("h2", null, "策略篩選"),
      h("div.sub.muted", null, "已凍結的策略依次過五道門，前一道不過就停下；五道都過的，再在同一品種裡去掉收益走勢高度相關的。篩選在命令行運行，這裡只看結果。")), box);
    const load = () => FX.get("/api/screen").then((d) => {
      FX.clear(box);
      if (!d.strategies.length) { box.appendChild(FX.empty("還沒有策略", "策略凍結之後才能篩選；篩選在終端機運行。", "python -m fx screen --all")); return; }
      const cols = [
        { key: "code", label: "代號" },
        { key: "name", label: "名稱", fmt: (v) => v || "—", cls: () => "clip", optional: true },
        { key: "symbol", label: "品種", fmt: (v) => v || "—" },
        { key: "timeframe", label: "週期", fmt: (v) => v || "—", optional: true },
        { key: "freeze", label: "凍結", get: (r) => r.freeze.status, fmt: (_, r) => freezeBadge(r.freeze) },
        ...GATES.map((g, i) => ({ key: "g" + g.id, label: `門${g.id}`, title: `門 ${g.id}：${g.name}——${g.tip}`, get: (r) => r.gates[i],
          cls: () => "nowrap", fmt: (v, r) => h("span", { title: g.tip }, stCell(v)) })),
        { key: "corr", label: "相關性", get: corrText, fmt: (v) => v },
        { key: "screened_at", label: "最後篩選", get: (r) => FX.toSec(r.screened_at), fmt: (v, r) => h("span", null, v ? FX.fmtTime(v) : "未篩選", stale(r)) },
      ];
      box.appendChild(FX.sortableTable(cols, d.strategies, { sortKey: "code", onRow: (r) => FX.go("#/screen/" + encodeURIComponent(r.code)) }));
      box.appendChild(h("p.small.muted", null, "「未查」：前面有一道門沒過，這一道沒有再看。「未跑」：這個策略還沒有篩選過。"
        + (d.summary_time ? `相關性比較於 ${FX.fmtTime(d.summary_time)}。` : "還沒有做過全部策略一起的相關性比較。")));
      box.appendChild(h("p.small.muted", null, "五道門：" + GATES.map((g) => `門 ${g.id} ${g.name}`).join("、") + "。"));
    }).catch((e) => FX.clear(box).appendChild(FX.errorBox(e.message, () => { FX.clear(box).appendChild(FX.loading()); load(); })));
    load();
  };

  function metricLine(m) {
    if (!m) return "—";
    return `${FX.num(m.n_trades, 0)} 筆，平均每筆 ${pips(m.expectancy_pips)}` +
      (m.win_rate === null || m.win_rate === undefined ? "" : `，勝率 ${FX.pct(m.win_rate)}`);
  }

  function gateBlock(g, rec) {
    const meta = GATES.find((x) => x.id === String(g.id));
    const head = h("h3", null, `門 ${g.id}　${meta.name}　`, stCell(g.status));
    const body = [h("p.small.muted", null, meta.tip)];
    if (g.status === "unchecked") {
      body.push(h("p.muted", null, g.id === 5 ? "前面有門沒過，沒有動用驗證段。" : "前面有門沒過，這一道沒有查。"));
      return h("div.group", null, head, body);
    }
    if (g.id === 1) {
      body.push(h("p", null, `調參段成交 ${FX.num(g.n_trades, 0)} 筆；門檻：至少 ${g.threshold} 筆。`));
      if (g.metrics && g.metrics.n_trades) body.push(h("p.small.muted", null, "同一次回測：" + metricLine(g.metrics)));
    } else if (g.id === 2) {
      const m = g.metrics || {};
      body.push(h("p", null, `平均每筆 ${pips(g.expectancy_pips)}（扣點差後）；門檻：大於 0。`));
      body.push(h("p.small.muted", null, `不按倉位比例折算的平均每筆 ${pips(m.expectancy_pips_unweighted)}；勝率 ${FX.pct(m.win_rate)}；合計 ${pips(m.total_pips)}`
        + (m.n_scaled ? `；其中 ${m.n_scaled} 筆是縮小倉位開的` : "") + (m.n_partial ? `；${m.n_partial} 筆分批平倉（按整筆算）` : "")));
    } else if (g.id === 3) {
      body.push(h("p", null, "每一檔平均每筆都要大於 0。"));
      body.push(FX.sortableTable([
        { key: "name", label: "成本檔" },
        { key: "desc", label: "設定", get: (r) => r.mode === "fixed" ? `統一點差 ${r.spread_pips} 點` + (r.slippage_pips ? `，滑點 ${r.slippage_pips} 點` : "")
          : `數據自帶點差，每次市價成交再差 ${r.slippage_pips} 點` },
        { key: "n", label: "筆數", num: true, get: (r) => r.metrics.n_trades, fmt: (v) => FX.num(v, 0) },
        { key: "e", label: "平均每筆（點）", num: true, get: (r) => r.metrics.expectancy_pips, fmt: (v) => FX.pips(v, true), cls: FX.signClass },
        { key: "passed", label: "結果", fmt: (v) => stCell(v ? "pass" : "fail") },
      ], g.tiers || []));
    } else if (g.id === 4) {
      if (g.note) body.push(h("p", null, g.note));
      else body.push(h("p", null, `${g.n_positive} / ${g.n_neighbors} 個挪動後仍賺錢（${FX.pct(g.ratio, 0)}），門檻：至少 ${FX.pct(g.threshold_ratio, 0)}；` +
        `任何一個都不能低於 ${pips(g.floor_pips)}（即不能一挪就虧掉基準那麼多），低於的有 ${g.n_below_floor} 個。`));
      if ((g.neighbors || []).length) body.push(FX.sortableTable([
        { key: "param", label: "參數" },
        { key: "default", label: "原值", num: true },
        { key: "value", label: "挪到", num: true, fmt: (v, r) => String(v) + (r.clamped ? "（到邊界）" : "") },
        { key: "n", label: "筆數", num: true, get: (r) => r.metrics.n_trades, fmt: (v) => FX.num(v, 0) },
        { key: "e", label: "平均每筆（點）", num: true, get: (r) => r.metrics.expectancy_pips, fmt: (v) => FX.pips(v, true), cls: FX.signClass },
        { key: "below_floor", label: "", fmt: (v) => v ? h("span.neg", null, "虧損超過下限") : "" },
      ], g.neighbors));
      if ((g.skipped || []).length) body.push(h("p.small.muted", null, "沒有跑的挪動：" +
        g.skipped.map((x) => `${x.param} 往${x.side}（${x.why}）`).join("；")));
    } else if (g.id === 5) {
      const rng = g.range ? FX.rangeText(g.range[0], g.range[1]) : "";
      body.push(h("p", null, `驗證段 ${rng}：成交 ${FX.num(g.n_trades, 0)} 筆（門檻：至少 ${g.threshold_trades} 筆，按年數從調參段的門檻折算），平均每筆 ${pips(g.expectancy_pips)}（門檻：大於 0）。`));
      body.push(h("p.small.muted", null, `動用於 ${FX.fmtTime(g.ran_at)}` + (g.reused ? "（重複篩選時沿用這次的結果，沒有再看驗證段）" : "") +
        (g.prior_uses ? `；這個版本之前已動用過 ${g.prior_uses} 次` : "") + "。驗證段每多看一次，它的參考價值就少一分。"));
    }
    return h("div.group", null, head, body);
  }

  FX.views.screen = function (main, code) {
    FX.setTitle(code, "策略篩選");
    const box = h("div", null, FX.loading());
    main.append(h("div.page-head", null, h("h2", null, "策略篩選：" + code), h("div.toolbar", null, h("a.btn", { href: "#/strategies/" + encodeURIComponent(code) }, "在策略庫打開"), h("a.btn", { href: "#/screen" }, "返回列表"))), box);
    FX.get("/api/screen/" + encodeURIComponent(code)).then((d) => {
      FX.clear(box);
      box.appendChild(h("dl.kv", null,
        h("dt", null, "名稱"), h("dd", null, d.name || "—"),
        h("dt", null, "品種／週期"), h("dd", null, `${d.symbol || "—"} ${d.timeframe || ""}`),
        h("dt", null, "凍結"), h("dd", null, freezeBadge(d.freeze))));
      const rec = d.record;
      if (!rec) { box.appendChild(h("p.muted", null, "這個策略還沒有篩選過。篩選只能在命令行運行。")); return; }
      if (d.record_state === "stale") box.appendChild(h("div.warn", null, `下面是 v${rec.version} 的篩選結果，策略已經改過，需要重新篩選。`));
      const verdict = rec.passed ? "五道門全部通過" : `停在門 ${rec.stopped_at}「${GATES[rec.stopped_at - 1].name}」`;
      box.appendChild(h("div.cards", null,
        h("div.card", null, h("div.card-label", null, "結論"), h("div.card-value", { class: rec.passed ? "pos" : "neg" }, verdict)),
        h("div.card", null, h("div.card-label", null, "相關性"), h("div.card-value", null, !rec.passed ? "沒有參加（五道門沒有全過）" : d.correlation ? d.correlation.label : "還沒和其他策略比較")),
        h("div.card", null, h("div.card-label", null, "篩選於"), h("div.card-value", null, FX.fmtTime(rec.screened_at))),
        h("div.card", null, h("div.card-label", null, "耗時"), h("div.card-value", { title: "這個策略自己的回測計算時間；括號裡是同批一起篩選從開始到結束的時間" },
          (rec.gates["1"] && rec.gates["1"].cached && !rec.run_seconds ? "取自之前算好的結果"
            : FX.num(rec.run_seconds, 0) + " 秒（整批 " + FX.num(rec.elapsed_seconds, 0) + " 秒）")))));
      const cfg = rec.config || {};
      box.appendChild(h("p.small.muted", null, `口徑：固定 ${cfg.lots} 手，成績以點計；策略自己縮小倉位的筆按比例少算點數，分批平倉的筆按整筆算。` +
        (rec.ranges && rec.ranges.tune ? `調參段 ${FX.rangeText(rec.ranges.tune[0], rec.ranges.tune[1])}。` : "")));
      for (const id of ["1", "2", "3", "4", "5"]) box.appendChild(gateBlock(rec.gates[id], rec));
    }).catch((e) => FX.clear(box).appendChild(FX.errorBox(e.message)));
  };
})();
