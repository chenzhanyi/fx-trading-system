/* 單次回測頁：複盤（K 線 + 成交表 + 明細）、統計、改參數重跑。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const LWC = window.LightweightCharts;
  const ROW = 28;                 // 成交表行高（像素），虛擬滾動用
  const CHUNK = 1500;             // 拖動續載每次大約多少根
  const TF_SEC = { M1: 60, M5: 300, M15: 900, H1: 3600, H4: 14400, D1: 86400 };
  const PRICE = { bid: "買價", ask: "賣價", mid: "中間價" };
  const C = { long: "#4ea1ff", short: "#f5a524", win: "#22c55e", loss: "#ef4444", stop: "#ef4444", target: "#22c55e", path: "#e5e7eb", order: "#c084fc" };

  function rerunConditionValue(v, row, original) {
    if (v === null || v === undefined || v === "") {
      if (original && row.known === false) return "未知／未記錄";
      if (row.field === "spread_pips" || row.field === "spread_floor_pips") return "不適用（成本政策未使用此欄）";
      return "未知／未記錄";
    }
    if (typeof v === "boolean") return v ? "開" : "關";
    if (typeof v === "object") return JSON.stringify(v);
    return String(v);
  }
  FX.rerunAuditView = function (audit) {
    const rows = Array.isArray(audit.rows) ? audit.rows : [];
    return h("details.panel.rerun-audit", null,
      h("summary", null, "採用條件 · " + rows.length + " 項"),
      audit.base_run ? h("a.small", { href: "#/run/" + encodeURIComponent(audit.base_run) }, "查看來源回測") : null,
      audit.source ? h("p.small.muted", null, "來源：既有回測記錄") : null,
      rows.length ? h("div.rerun-diff-list", null, rows.map((r) => {
        const status = r.status || "unknown", changed = status === "changed" || status === "different";
        return h("div.rerun-diff-row" + (changed ? ".changed" : status === "unknown" ? ".unknown" : ""), null,
          h("b", null, r.label || r.field || "條件"), h("span.badge." + (changed ? "warn" : status === "same" ? "ok" : "idle"), null, changed ? "有差異" : status === "same" ? "相同" : "未知"),
          h("span", null, "原回測：" + rerunConditionValue(r.original, r, true)), h("span", null, "新要求：" + rerunConditionValue(r.proposed ?? r.new, r, false)),
          r.policy ? h("span.rerun-policy", null, r.policy) : null);
      })) : h("p.muted", null, "此工作沒有可讀取的條件列。"));
  };

  // Shared, testable preview gate used by the rerun form. Submission callback is
  // unreachable until every changed/unknown condition has been acknowledged.
  FX.renderRerunPreview = function (msg, result, request, onConfirm) {
    const rows = Array.isArray(result.rows) ? result.rows : [];
    const changed = !rows.length || rows.some((r) => ["different", "changed", "unknown"].includes(r.status || r.state) || r.known === false);
    const list = h("div.rerun-diff-list", null, rows.map((r) => {
      const state = r.status || r.state || "unknown", different = state === "different" || state === "changed";
      return h("div.rerun-diff-row" + (different ? ".changed" : state === "unknown" ? ".unknown" : ""), null,
        h("b", null, r.label || r.title || r.field || "條件"),
        h("span.badge." + (different ? "warn" : state === "same" ? "ok" : "idle"), null, different ? "有差異" : state === "same" ? "相同" : "未知"),
        h("span", null, "原回測：" + rerunConditionValue(r.original, r, true)), h("span", null, "新要求：" + rerunConditionValue(r.proposed ?? r.new, r, false)),
        r.policy ? h("span.rerun-policy", null, r.policy) : null);
    }));
    const confirm = h("label.confirm-differences", null, h("input", { type: "checkbox", disabled: !changed }),
      changed ? "我已逐項檢視並確認以上差異（含未知欄位），允許提交。" : "條件相同，可直接提交。");
    const submit = h("button.btn.primary", { type: "button", disabled: changed }, "確認並提交重跑");
    FX.clear(msg).append(h("section.panel.rerun-preview", null, h("h3", null, "原回測與新要求"),
      result.source ? h("p.small.muted", null, "原始條件來源：既有回測記錄") : null,
      rows.length ? list : h("p.muted", null, "預覽未提供條件列；請勿略過差異確認。"), confirm, submit));
    const checkbox = confirm.querySelector("input");
    if (changed) checkbox.addEventListener("change", (event) => { submit.disabled = !event.target.checked; });
    submit.addEventListener("click", () => {
      if (changed && !checkbox.checked) return;
      submit.disabled = true;
      onConfirm({ ...request, preview_fingerprint: result.fingerprint });
    });
    return { invalidate() { submit.disabled = true; FX.clear(msg); }, changed };
  };

  function upperBound(arr, x) { let lo = 0, hi = arr.length; while (lo < hi) { const m = (lo + hi) >> 1; if (arr[m] <= x) lo = m + 1; else hi = m; } return lo; }

  function sma(v, n) {
    const out = new Array(v.length).fill(null); let s = 0;
    for (let i = 0; i < v.length; i++) { s += v[i]; if (i >= n) s -= v[i - n]; if (i >= n - 1) out[i] = s / n; }
    return out;
  }
  function ema(v, n) {
    const out = new Array(v.length).fill(null); const k = 2 / (n + 1); let e = null, s = 0;
    for (let i = 0; i < v.length; i++) {
      if (i < n) { s += v[i]; if (i === n - 1) { e = s / n; out[i] = e; } continue; }
      e = v[i] * k + e * (1 - k); out[i] = e;
    }
    return out;
  }

  FX.views.run = function (main, runId, q) {
    FX.setTitle(runId, "回測");
    C.path = FX.cssVar("--chart-path", C.path);
    C.long = FX.cssVar("--long", C.long);
    C.short = FX.cssVar("--short", C.short);
    const st = {
      detail: null, trades: [], rejects: [], orders: [], selOrder: null, meta: null, digits: 5, tf: null, price: "bid",
      sel: null, view: [], byId: new Map(), tab: "review",
    };
    const cleanups = [];
    let destroyed = false;
    const head = h("div.page-head", null, FX.loading());
    main.appendChild(head);
    const body = h("div");
    main.appendChild(body);

    const runPath = "/api/runs/" + encodeURIComponent(runId);
    FX.get(runPath)
      .then(async (d) => {
        if (destroyed) return null;
        const [trades, rejects, meta, orders] = await Promise.all([FX.get(runPath + "/trades"),
          FX.get(runPath + "/rejects"), FX.meta(),
          FX.get(runPath + "/orders").catch(() => ({ orders: [] }))]);
        if (destroyed) return null;
        return [d, trades, rejects, meta, orders];
      })
      .then((result) => {
        if (destroyed || !result) return;
        const [d, t, r, meta, o] = result;
        st.detail = d; st.trades = t.trades; st.rejects = r.rejects; st.meta = meta; st.orders = o.orders || [];
        const spec = meta.symbols?.[d.params.symbol];
        st.digits = spec?.digits ?? 5;
        st.pipSize = spec?.pip_size || 0.0001;
        st.tf = meta.timeframes.includes(d.params.timeframe) ? d.params.timeframe : "M15";
        // 網址裡記著的週期與價格側（切換主題會重畫整頁，靠它保留選擇）
        if (meta.timeframes.includes(q.get("tf"))) st.tf = q.get("tf");
        if (PRICE[q.get("px")]) st.price = q.get("px");
        st.defaultTf = d.params.timeframe;
        for (const tr of st.trades) {
          tr._e = FX.toSec(tr.entry_time); tr._x = FX.toSec(tr.exit_time); st.byId.set(tr.trade_id, tr);
          const np = (tr.partial_exits || []).length;
          tr._rs = FX.reasonText(tr.exit_reason) + (np ? `（另分批 ${np} 次）` : "");
          tr._how = tr.entry_order ? (FX.ORDER_KIND[tr.entry_order.kind] || "掛單") : "市價";
        }
        build();
      })
      .catch((e) => { if (destroyed) return; FX.clear(head).appendChild(h("h2", null, "回測")); body.appendChild(FX.errorBox(e.message)); });

    // ── 頁面骨架 ──────────────────────────────────────
    let review = null, statsBuilt = false, rerunBuilt = false, shadowBuilt = false;
    const panes = {};
    function build() {
      const d = st.detail, p = d.params;
      const differentStrategy = p.strategy_key && p.strategy_key !== d.strategy.key;
      const title = differentStrategy ? p.strategy_key : (d.strategy.title || p.strategy);
      FX.clear(head).append(
        h("div", null,
          h("h2", null, `${title} · ${p.symbol} · ${p.timeframe}`),
          p.strategy_key ? h("div.small.mono", null, differentStrategy ? p.strategy_key
            : h("a", { href: "#/strategies/" + encodeURIComponent(p.strategy_key) }, p.strategy_key),
            " ", FX.freezeBadge(p.strategy_freeze)) : null,
          h("div.sub", null, FX.rangeText(p.start, p.end), " ", FX.segBadge(d.segment, d.holdout), " ",
            h("span.muted", null, differentStrategy ? FX.paramText(p.strategy_params) : FX.paramText(d.strategy.params, d.strategy.param_labels)))),
        h("div.toolbar", null, h("a.btn", { href: "#/runs" }, "返回列表")));
      FX.setTitle(`${title} · ${p.symbol} ${p.timeframe}`, "回測");
      if (d.summary?.balance_depletion) body.appendChild(h("div.warn", { role: "status" },
        "模擬餘額已耗盡，已停止交易並保留實際虧損。這組結果不可送審。"));
      if (d.legacy_balance_depletion) body.appendChild(h("div.warn", { role: "status" },
        "這筆舊回測曾耗盡模擬餘額，成績僅供查閱。請重新回測後再評估。"));
      if (p.warmup_warning) body.appendChild(h("details.warn", null,
        h("summary", null, "起跑前歷史不足，部分指標會延後就緒。"), h("p.small", null, p.warmup_warning)));
      if (d.holdout) body.appendChild(h("div.warn", null, "這是一次保留段回測。保留段只在最後驗收時使用一次；開發和調參期間請不要根據它的結果做任何調整。"));
      const tabs = h("div.tabs");
      for (const [k, label] of [["review", "K 線複盤"], ["stats", "統計"], ["rerun", "改參數重跑"], ["shadow", "影子運行"]]) {
        tabs.appendChild(h("button.tab", { "data-tab": k, onclick: () => showTab(k) }, label));
        panes[k] = h("div.pane", { "data-pane": k });
      }
      const audit = d.params.rerun_audit;
      body.append(tabs, ...Object.values(panes));
      if (audit) body.insertBefore(FX.rerunAuditView(audit), panes.review);
      review = buildReview(panes.review);
      showTab(q.get("tab") || "review");
      const want = +q.get("trade");
      const first = st.byId.get(want) || st.view[0];
      if (first) select(first, true);
      else review.showEmpty();
    }

    function showTab(k) {
      if (!panes[k]) k = "review";
      st.tab = k;
      document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === k));
      for (const [n, el] of Object.entries(panes)) el.style.display = n === k ? "" : "none";
      if (k === "stats" && !statsBuilt) { statsBuilt = true; buildStats(panes.stats); }
      if (k === "rerun" && !rerunBuilt) { rerunBuilt = true; buildRerun(panes.rerun); }
      if (k === "shadow" && !shadowBuilt) { shadowBuilt = true; buildShadow(panes.shadow); }
      updateHash();
    }

    async function buildShadow(pane) {
      FX.fill(pane, FX.loading("正在核對凍結版本和回測條件…"));
      try {
        const choice = await FX.get(runPath + "/shadow", { token: true });
        if (destroyed) return;
        const panel = h("section.panel", null, h("div.plate", null, "手動加入影子運行"));
        FX.fill(pane, panel);
        if (choice.existing_pipeline) {
          panel.appendChild(h("a.btn.primary", { href: "#/shadow/" + encodeURIComponent(choice.existing_pipeline) },
            "查看已建立的影子管道"));
          return;
        }
        if (choice.screen_note) panel.appendChild(h("p.small.muted", null, choice.screen_note));
        if (!choice.eligible) {
          panel.append(h("p", null, choice.reason), choice.differences?.length
            ? h("ul.small", null, choice.differences.map((line) => h("li", null, line))) : "",
          choice.strategy ? h("a.btn", {
            href: "#/strategies/" + encodeURIComponent(choice.strategy) }, "查看策略詳情") : "");
          return;
        }
        const p = st.detail.params;
        panel.appendChild(h("p.small.muted", null, `已核對回測條件 · ${FX.sizingText(p)} · 初始 ${FX.usd(p.initial_balance)} 美元`));
        FX.shadowForm(panel, { code: choice.strategy, freeze: { version: choice.version }, symbol: choice.symbol,
          timeframe: choice.timeframe }, { ...choice, id: runId });
      } catch (err) {
        if (!destroyed) FX.fill(pane, FX.errorBox(err.message), h("button.btn", { type: "button", onclick: () => buildShadow(pane) }, "重新核對"));
      }
    }

    function select(tr, scrollTable) {
      st.sel = tr; st.selOrder = null;
      review.focusTrade(tr);
      review.renderPanel(tr);
      review.table.markSelected(tr, scrollTable);
      updateHash();
    }
    function updateHash() {
      const qs = new URLSearchParams();
      if (st.sel) qs.set("trade", st.sel.trade_id);
      if (st.tab !== "review") qs.set("tab", st.tab);
      if (st.tf && st.tf !== st.defaultTf) qs.set("tf", st.tf);
      if (st.price && st.price !== "bid") qs.set("px", st.price);
      const hash = "#/run/" + encodeURIComponent(runId) + (qs.toString() ? "?" + qs.toString() : "");
      try { history.replaceState(null, "", hash); } catch (e) { /* 忽略 */ }
    }
    function step(delta) {
      if (!st.view.length) return;
      let i = st.sel ? st.view.indexOf(st.sel) : -1;
      if (i < 0) {                         // 當前這筆被篩掉了：按入場時間找最近的
        const t = st.sel ? st.sel._e : -Infinity;
        i = st.view.findIndex((x) => x._e >= t) - (delta > 0 ? 1 : 0);
        if (i < -1) i = st.view.length - 1;
      }
      const j = Math.min(st.view.length - 1, Math.max(0, i + delta));
      select(st.view[j], true);
    }

    // ── 複盤 ──────────────────────────────────────────
    function buildReview(pane) {
      const d = st.detail;
      const tfSel = h("select", { title: "K 線週期" }, st.meta.timeframes.map((t) => h("option", { value: t, selected: t === st.tf }, t)));
      const pxSel = h("select", { title: "K 線用哪一側報價" }, Object.entries(PRICE).map(([k, v]) => h("option", { value: k, selected: k === st.price }, v)));
      const counter = h("span.counter", null, "");
      const prevBtn = h("button.btn", { onclick: () => step(-1), title: "鍵盤左鍵" }, "← 上一筆");
      const nextBtn = h("button.btn", { onclick: () => step(1), title: "鍵盤右鍵" }, "下一筆 →");
      const maxWinBtn = h("button.btn", { type: "button", disabled: true,
        title: "按目前篩選內單筆淨損益 USD 選最大盈利；同值選篩選清單中首筆",
        onclick: () => { const tr = extremeTrade("win"); if (tr) select(tr, true); } }, "最大盈利");
      const maxLossBtn = h("button.btn", { type: "button", disabled: true,
        title: "按目前篩選內單筆淨損益 USD 選最大虧損；同值選篩選清單中首筆",
        onclick: () => { const tr = extremeTrade("loss"); if (tr) select(tr, true); } }, "最大虧損");
      const extremeNote = h("span.small.muted", { title: "只比較目前篩選內每筆交易的淨損益 USD" }, "單筆淨損益 USD · 目前篩選");
      const indKind = h("select", null, h("option", { value: "sma" }, "SMA"), h("option", { value: "ema" }, "EMA"));
      const indPeriod = h("input.short", { type: "number", min: 1, max: 1000, value: 20, title: "週期" });
      const indList = h("span.chips");
      const status = h("span.muted.chart-status", null, "");
      const toolbar = h("div.chart-toolbar", null,
        h("label", null, "週期 ", tfSel), h("label", null, "價格 ", pxSel),
        h("span.sep"), h("label", null, "疊加 ", indKind, indPeriod), h("button.btn", { onclick: () => addInd(indKind.value, +indPeriod.value, "display") }, "加上"), indList,
        h("span.grow"), status, prevBtn, counter, nextBtn, extremeNote, maxWinBtn, maxLossBtn);
      const chartBox = h("div.chart");
      const legend = h("div.legend");
      const panel = h("div.trade-panel");
      pane.append(toolbar, h("div.review", null, h("div.chart-wrap", null, chartBox, legend), panel));
      const tableBox = h("div");
      pane.appendChild(tableBox);
      const rejBox = h("div.rejects");
      pane.appendChild(rejBox);

      const { chart, candles } = FX.candleChart(chartBox, {
        height: 520,
        priceFormat: { type: "price", precision: st.digits, minMove: Math.pow(10, -st.digits) },
      });
      const lineOpt = (color, style, steps) => ({ color, lineWidth: 2, lineStyle: style, lineType: steps ? 1 : 0, priceLineVisible: false,
        lastValueVisible: false, crosshairMarkerVisible: false, priceFormat: { type: "price", precision: st.digits, minMove: Math.pow(10, -st.digits) } });
      const stopS = chart.addLineSeries({ ...lineOpt(C.stop, 2, true), title: "止損" });
      const tgtS = chart.addLineSeries({ ...lineOpt(C.target, 2, true), title: "止盈" });
      const pathS = chart.addLineSeries({ ...lineOpt(C.path, 1, false), lineWidth: 1, pointMarkersVisible: true });
      const orderS = chart.addLineSeries({ ...lineOpt(C.order, 1, true), title: "掛單價" });

      // K 線數據：列式數組，按 open_time 升序
      let B = null, loadedFrom = 0, loadedTo = 0, dataStart = null, limitEnd = Infinity, busy = false, exL = false, exR = false, gen = 0;
      // 導航令牌：每次跳轉（選成交、點掛單、點被拒指令、切週期）開始時加一，並作廢在途的取數（gen 加一）。
      // 跳轉在 await 之後先核對令牌，被後來的跳轉取代就什麼都不做——否則舊跳轉會拿自己的時刻
      // 去新窗口的數據裡找下標（找不到 → 0），把視野拉到別處，再觸發一串續載。
      let nav = 0;
      function beginNav() { nav++; gen++; busy = false; return nav; }
      const tfSec = () => TF_SEC[st.tf];
      function empty() { return { t: [], ct: [], bo: [], bh: [], bl: [], bc: [], ao: [], ah: [], al: [], ac: [] }; }
      async function fetchBars(from, to, keep, limit) {
        const qs = new URLSearchParams({ symbol: d.params.symbol, tf: st.tf, from: Math.floor(from), to: Math.ceil(to), keep, limit, run: runId });
        const r = await FX.get("/api/bars?" + qs.toString());
        dataStart = r.data_start; limitEnd = r.limit_end;
        return r;
      }
      function priceOf(i, f) {
        if (st.price === "bid") return B["b" + f][i];
        if (st.price === "ask") return B["a" + f][i];
        return (B["b" + f][i] + B["a" + f][i]) / 2;
      }
      function closes(src) {
        const n = B.t.length, out = new Array(n);
        for (let i = 0; i < n; i++) out[i] = src === "mid" ? (B.bc[i] + B.ac[i]) / 2 : priceOf(i, "c");
        return out;
      }
      function pushData() {
        const n = B.t.length, data = new Array(n);
        for (let i = 0; i < n; i++) data[i] = { time: B.t[i], open: priceOf(i, "o"), high: priceOf(i, "h"), low: priceOf(i, "l"), close: priceOf(i, "c") };
        candles.setData(data);
        drawInds(); drawSelected(); scheduleMarkers();
        status.textContent = n ? "" : "這段時間沒有行情";
      }
      async function resetWindow(from, to) {
        const my = ++gen;
        busy = true; status.textContent = "讀取行情…";
        try {
          const r = await fetchBars(Math.max(from, 0), to, "start", 20000);
          if (my !== gen) return false;
          B = { t: r.t, ct: r.ct, bo: r.bo, bh: r.bh, bl: r.bl, bc: r.bc, ao: r.ao, ah: r.ah, al: r.al, ac: r.ac };
          loadedFrom = from; loadedTo = r.truncated && r.n ? r.t[r.n - 1] + 1 : Math.min(to, limitEnd);
          exL = dataStart === null || from <= dataStart; exR = loadedTo >= limitEnd;
          pushData();
          if (r.clipped && !r.n) status.textContent = "保留段的行情不在平台上顯示";
          return true;
        } catch (e) { if (my === gen) { status.textContent = e.message; B = B || empty(); } return false; }
        finally { if (my === gen) busy = false; }
      }
      async function loadOlder() {
        if (busy || exL || !B || !B.t.length) return;
        busy = true; const my = gen; status.textContent = "續載更早的行情…";
        try {
          let from = loadedFrom - CHUNK * tfSec() * 1.6;
          if (dataStart !== null && from <= dataStart) { from = dataStart; exL = true; }
          const r = await fetchBars(from, loadedFrom, "end", CHUNK * 2);
          if (my !== gen) return;
          const first = B.t[0], k = upperBound(r.t, first - 1);    // 只取早於現有首根的
          const add = k;
          if (add) {
            for (const key of Object.keys(B)) B[key] = r[key].slice(0, k).concat(B[key]);
          }
          loadedFrom = r.truncated && r.n ? r.t[0] : from;
          const lr = chart.timeScale().getVisibleLogicalRange();
          pushData();
          if (lr && add) chart.timeScale().setVisibleLogicalRange({ from: lr.from + add, to: lr.to + add });
          status.textContent = "";
        } catch (e) { status.textContent = e.message; exL = true; }
        finally { if (my === gen) busy = false; }
        if (!exL) maybeLoad();
      }
      async function loadNewer() {
        if (busy || exR || !B || !B.t.length) return;
        busy = true; const my = gen; status.textContent = "續載更晚的行情…";
        try {
          let to = loadedTo + CHUNK * tfSec() * 1.6;
          if (to >= limitEnd) { to = limitEnd; exR = true; }
          if (to <= loadedTo) { exR = true; return; }
          const r = await fetchBars(loadedTo, to, "start", CHUNK * 2);
          if (my !== gen) return;
          const last = B.t[B.t.length - 1], k = upperBound(r.t, last);
          if (k < r.t.length) for (const key of Object.keys(B)) B[key] = B[key].concat(r[key].slice(k));
          loadedTo = r.truncated && r.n ? r.t[r.n - 1] + 1 : to;
          const lr = chart.timeScale().getVisibleLogicalRange();
          pushData();
          if (lr) chart.timeScale().setVisibleLogicalRange(lr);
          status.textContent = "";
        } catch (e) { status.textContent = e.message; exR = true; }
        finally { if (my === gen) busy = false; }
        if (!exR) maybeLoad();
      }
      function maybeLoad() {
        const lr = chart.timeScale().getVisibleLogicalRange();
        if (!lr || !B) return;
        if (lr.from < 60) loadOlder();
        else if (lr.to > B.t.length - 60) loadNewer();
      }
      chart.timeScale().subscribeVisibleLogicalRangeChange(() => { maybeLoad(); scheduleMarkers(); });
      FX.debug = { chart, bars: () => ({ n: B ? B.t.length : 0, first: B && B.t[0], last: B && B.t[B.t.length - 1], loadedFrom, loadedTo, exL, exR, dataStart, limitEnd, busy, gen }) };

      function snapIdx(s) {
        if (!B || !B.t.length || s === null) return -1;
        if (s < B.t[0] || s > B.ct[B.ct.length - 1]) return -1;
        return Math.max(0, upperBound(B.t, s) - 1);
      }

      // 疊加指標
      const inds = [];
      let colorI = 0;
      function addInd(kind, period, price, label) {
        if (!(period >= 1 && period <= 1000)) return;
        period = Math.round(period);
        if (inds.some((x) => x.kind === kind && x.period === period && x.price === price)) return;
        const color = FX.PALETTE[colorI++ % FX.PALETTE.length];
        const s = chart.addLineSeries({ color, lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
          priceFormat: { type: "price", precision: st.digits, minMove: Math.pow(10, -st.digits) } });
        const ind = { kind, period, price, color, series: s, label: label || `${kind.toUpperCase()}${period}${price === "mid" ? "（中間價）" : ""}` };
        inds.push(ind); drawInd(ind); renderChips();
      }
      function drawInd(ind) {
        if (!B) return;
        const v = (ind.kind === "ema" ? ema : sma)(closes(ind.price), ind.period);
        const data = [];
        for (let i = 0; i < v.length; i++) if (v[i] !== null) data.push({ time: B.t[i], value: v[i] });
        ind.series.setData(data);
      }
      function drawInds() { for (const ind of inds) drawInd(ind); }
      function renderChips() {
        FX.clear(indList);
        for (const ind of inds) indList.appendChild(h("span.chip", { style: { borderColor: ind.color, color: ind.color } }, ind.label,
          h("button.x", { title: "移除", onclick: () => { chart.removeSeries(ind.series); inds.splice(inds.indexOf(ind), 1); renderChips(); } }, "×")));
      }
      for (const o of d.strategy.overlays || []) {
        if ((o.kind === "sma" || o.kind === "ema") && o.period) addInd(o.kind, +o.period, o.price === "mid" ? "mid" : "display", o.label);
      }

      // 交易標記：只算視野內（含少量邊距）的交易
      let mkTimer = null;
      function scheduleMarkers() { clearTimeout(mkTimer); mkTimer = setTimeout(drawMarkers, 120); }
      function drawMarkers() {
        if (!B || !B.t.length) { candles.setMarkers([]); return; }
        const vr = chart.timeScale().getVisibleLogicalRange();
        const span = vr ? vr.to - vr.from : 200;
        const i0 = Math.max(0, Math.floor((vr ? vr.from : 0) - span * 0.5)), i1 = Math.min(B.t.length - 1, Math.ceil((vr ? vr.to : B.t.length) + span * 0.5));
        const t0 = B.t[i0], t1 = B.ct[i1];
        const ms = [];
        let others = 0;
        for (const tr of st.trades) {
          if (tr._x < t0 || tr._e > t1) continue;
          const isSel = tr === st.sel;
          if (!isSel && ++others > 400) continue;
          const long = tr.direction === "long", win = tr.pnl_usd > 0;
          const ie = snapIdx(tr._e), ix = snapIdx(tr._x);
          if (ie >= 0) ms.push({ time: B.t[ie], position: long ? "belowBar" : "aboveBar", shape: long ? "arrowUp" : "arrowDown",
            color: long ? C.long : C.short, size: isSel ? 2 : 1, text: isSel ? `#${tr.trade_id} ${long ? "多" : "空"}` : "", id: "e" + tr.trade_id });
          if (ix >= 0) ms.push({ time: B.t[ix], position: long ? "aboveBar" : "belowBar", shape: "circle",
            color: win ? C.win : C.loss, size: isSel ? 2 : 1, text: isSel ? `出 ${FX.pips(tr.pnl_pips, true)} 點` : "", id: "x" + tr.trade_id });
          (tr.partial_exits || []).forEach((x, k) => {          // 分批平倉：方塊標記
            const ip = snapIdx(FX.toSec(x.time));
            if (ip >= 0) ms.push({ time: B.t[ip], position: long ? "aboveBar" : "belowBar", shape: "square",
              color: x.pnl_usd > 0 ? C.win : C.loss, size: isSel ? 1.5 : 0.8, text: isSel ? `分批 ${FX.num(x.lots, 2)} 手` : "", id: `p${tr.trade_id}-${k}` });
          });
        }
        const so = st.selOrder;
        if (so && !so.trade_id) {
          const io = snapIdx(FX.toSec(so.placed_time)), iz = snapIdx(FX.toSec(so.end_time));
          if (io >= 0) ms.push({ time: B.t[io], position: "inBar", shape: "circle", color: C.order, size: 1, text: `掛單 #${so.order_id}`, id: "o" + so.order_id });
          if (iz >= 0 && iz !== io) ms.push({ time: B.t[iz], position: "inBar", shape: "circle", color: C.order, size: 1, text: FX.ORDER_STATUS[so.status] || so.status, id: "oz" + so.order_id });
        }
        ms.sort((a, b) => a.time - b.time);
        candles.setMarkers(ms);
      }

      // 選中交易：止損止盈階梯線（只在持倉期間）、入場到出場連線
      function levelAt(tr, field, tEnd) {
        let v = tr["initial_" + field];
        for (const m of tr.modifications || []) if (m.field === field && FX.toSec(m.time) < tEnd) v = m.new;
        return v;
      }
      // 掛單價位線：從掛單生效到結束（成交、撤銷、過期…）
      function orderLine(o, tEnd) {
        if (!o || !B || !B.t.length) return [];
        const s0 = FX.toSec(o.placed_time), s1 = tEnd;
        let i0 = snapIdx(s0), i1 = snapIdx(s1);
        const lastI = B.t.length - 1;
        if (i0 < 0 && s0 < B.t[0] && s1 >= B.t[0]) i0 = 0;
        if (i1 < 0 && s1 > B.ct[lastI] && s0 <= B.ct[lastI]) i1 = lastI;
        if (i0 < 0 || i1 < 0) return [];
        const out = [];
        for (let i = i0; i <= i1; i++) out.push({ time: B.t[i], value: o.price });
        return out;
      }
      function drawSelected() {
        const tr = st.sel;
        if (!tr && st.selOrder) { stopS.setData([]); tgtS.setData([]); pathS.setData([]); orderS.setData(orderLine(st.selOrder, FX.toSec(st.selOrder.end_time))); return; }
        orderS.setData(tr && tr.entry_order ? orderLine(tr.entry_order, tr._e) : []);
        if (!tr || !B || !B.t.length) { stopS.setData([]); tgtS.setData([]); pathS.setData([]); return; }
        let ie = snapIdx(tr._e), ix = snapIdx(tr._x);
        const lastI = B.t.length - 1;
        if (ie < 0 && tr._e < B.t[0] && tr._x >= B.t[0]) ie = 0;
        if (ix < 0 && tr._x > B.ct[lastI] && tr._e <= B.ct[lastI]) ix = lastI;
        if (ie < 0 || ix < 0) { stopS.setData([]); tgtS.setData([]); pathS.setData([]); return; }
        const sd = [], td = [];
        for (let i = ie; i <= ix; i++) {
          const tEnd = B.ct[i];
          sd.push({ time: B.t[i], value: levelAt(tr, "stop", tEnd) });
          const tv = levelAt(tr, "target", tEnd);
          if (tv !== null && tv !== undefined) td.push({ time: B.t[i], value: tv });
        }
        stopS.setData(sd); tgtS.setData(td);
        const pd = [{ time: B.t[ie], value: tr.entry_price }];
        for (const x of tr.partial_exits || []) {               // 連線經過每次部分平倉
          const ip = snapIdx(FX.toSec(x.time));
          if (ip > ie && ip < ix && B.t[ip] > pd[pd.length - 1].time) pd.push({ time: B.t[ip], value: x.price });
        }
        if (ix > ie && B.t[ix] > pd[pd.length - 1].time) pd.push({ time: B.t[ix], value: tr.exit_price });
        pathS.applyOptions({ color: tr.pnl_usd > 0 ? C.win : C.loss });
        pathS.setData(pd);
      }

      function focusRange(first, last, padding) {
        // 進出場都要在畫面內。空間不足時先減少交易前後的留白。
        const spare = FX.candleCapacity(chart) - (last - first + 1);
        const margin = Math.min(padding, Math.max(4, Math.floor(spare / 2)));
        chart.timeScale().setVisibleLogicalRange({ from: first - margin, to: last + margin });
      }
      async function focusTrade(tr) {
        const vi = st.view.indexOf(tr);
        counter.textContent = (vi < 0 ? "—" : vi + 1) + " / " + st.view.length + (vi < 0 ? "（這筆被篩選隱藏）" : "");
        const s = tfSec();
        const my = beginNav();
        const have = B && B.t.length && tr._e >= B.t[0] && tr._x <= B.ct[B.ct.length - 1];
        if (!have) {
          const pad = 200 * s * 1.6;
          const ok = await resetWindow(tr._e - pad, Math.max(tr._x + pad, tr._e + pad));
          if (!ok || my !== nav || st.sel !== tr) return;
        } else { drawSelected(); scheduleMarkers(); }
        const ie = Math.max(0, snapIdx(tr._e)), ix = Math.max(ie, snapIdx(tr._x) < 0 ? B.t.length - 1 : snapIdx(tr._x));
        focusRange(ie, ix, Math.max(40, (ix - ie) * 0.6));
        scheduleMarkers();
      }
      async function changeTf() {
        st.tf = tfSel.value;
        updateHash();
        exL = exR = false;
        if (st.sel) { B = null; await focusTrade(st.sel); return; }
        const vr = chart.timeScale().getVisibleRange();
        beginNav();
        if (vr) await resetWindow(vr.from - CHUNK * tfSec(), vr.to + CHUNK * tfSec());
      }
      tfSel.addEventListener("change", changeTf);
      pxSel.addEventListener("change", () => {
        st.price = pxSel.value;
        updateHash();
        if (!B) return;
        const lr = chart.timeScale().getVisibleLogicalRange();
        pushData();
        if (lr) chart.timeScale().setVisibleLogicalRange(lr);
      });

      // 十字線圖例
      chart.subscribeCrosshairMove((p) => {
        if (!p || p.time === undefined || !B) { legend.textContent = ""; return; }
        const i = upperBound(B.t, p.time) - 1;
        if (i < 0 || B.t[i] !== p.time) { legend.textContent = ""; return; }
        const f = (x) => FX.price(x, st.digits);
        FX.clear(legend).append(
          h("span", null, `${FX.fmtTime(p.time)}（${FX.tzLabel()}）`), h("span", null, `${PRICE[st.price]} 開 ${f(priceOf(i, "o"))} 高 ${f(priceOf(i, "h"))} 低 ${f(priceOf(i, "l"))} 收 ${f(priceOf(i, "c"))}`),
          h("span.muted", null, `點差 ${FX.num((B.ac[i] - B.bc[i]) / st.pipSize, 1)} 點`));
      });

      // 明細面板
      function renderPanel(tr) {
        const f = (x) => FX.price(x, st.digits);
        const fx = (x) => (x === null || x === undefined ? "—" : String(+(+x).toFixed(8)));
        const il = st.detail.strategy.indicator_labels || {};
        const eo = tr.entry_order, parts = tr.partial_exits || [];
        const expiry = (o) => [o.expire_at ? "到 " + FX.fmtTime(o.expire_at) : null, o.expire_bars ? `${o.expire_bars} 次判定` : null].filter(Boolean).join("、") || "不限";
        const rows = [
          ["編號", "#" + tr.trade_id], ["方向", FX.dirText(tr.direction)],
          ...(eo ? [["入場方式", `${FX.ORDER_KIND[eo.kind] || eo.kind} @ ${fx(eo.price)}`],
            ["掛單生效", `${FX.fmtTime(eo.placed_time)}（有效期 ${expiry(eo)}）`],
            ["觸發", eo.filled_at_open ? "那根 M1 開盤已越過／優於掛單價" : "那根 M1 中途觸及掛單價"]] : []),
          ["信號時間", FX.fmtTime(tr.signal_time)], ["入場時間", FX.fmtTime(tr.entry_time)], ["入場成交價", f(tr.entry_price)],
          [parts.length ? "開倉手數" : "手數", FX.num(tr.lots, 2)],
          ...(parts.length ? [["最後平倉手數", FX.num(tr.exit_lots, 2)], ["平均出場價（按手數）", f(tr.avg_exit_price)]] : []),
          ...(tr.exit_fraction ? [["分批要求", `平倉比例 ${tr.exit_fraction}：剩下的不足最小手，整筆全平`]] : []), ["倉位比例", tr.size_factor === undefined || tr.size_factor === null ? "—" : FX.num(tr.size_factor, 2)], ["初始止損", f(tr.initial_stop)], ["初始止盈", tr.initial_target === null ? "無" : f(tr.initial_target)],
          ["出場時止損", f(tr.stop)], ["出場時止盈", tr.target === null ? "無" : f(tr.target)],
          ["平倉信號時間", tr.exit_signal_time ? FX.fmtTime(tr.exit_signal_time) : "—"],
          ["出場時間", FX.fmtTime(tr.exit_time)], [parts.length ? "最後出場成交價" : "出場成交價", f(tr.exit_price)],
          ["出場原因", FX.reasonText(tr.exit_reason) + (tr.exit_note ? `（${tr.exit_note}）` : "")],
          ["持倉時長", FX.durationText(tr._x - tr._e)],
          [parts.length ? "盈虧（點，按開倉手數加權）" : "盈虧（點）", h("span", { class: FX.signClass(tr.pnl_pips) }, FX.pips(tr.pnl_pips, true))],
          ["盈虧（美元）", h("span", { class: FX.signClass(tr.pnl_usd) }, FX.usd(tr.pnl_usd, true))],
          ["最大浮盈（點）", FX.pips(tr.mfe_pips)], ["最大浮虧（點）", FX.pips(tr.mae_pips)],
          ["入場點差成本（點）", FX.pips(tr.entry_spread_pips)], ["出場點差成本（點）", FX.pips(tr.exit_spread_pips)],
          ["滑點（點）", FX.pips(tr.slippage_pips)], ["總成本", `${FX.pips(tr.cost_pips)} 點 / ${FX.usd(tr.cost_usd)} 美元`],
          ["平倉後餘額", FX.usd(tr.balance_after)],
        ];
        const mods = tr.modifications || [];
        FX.clear(panel).append(
          h("h3", null, `第 ${tr.trade_id} 筆 · `, h("span", { class: tr.direction === "long" ? "long" : "short" }, FX.dirText(tr.direction)),
            " · ", h("span", { class: FX.signClass(tr.pnl_usd) }, tr.pnl_usd > 0 ? "盈利" : "虧損")),
          h("dl.kv", null, rows.map(([k, v]) => [h("dt", null, k), h("dd", null, v)])),
          h("h4", null, "入場時的指標"),
          Object.keys(tr.indicators || {}).length ? h("dl.kv", null, Object.entries(tr.indicators).map(([k, v]) => [h("dt", null, il[k] || k),
            h("dd", null, typeof v === "number" ? (Math.abs(v) < 1e4 ? v.toFixed(Math.max(st.digits, 2)) : FX.num(v, 2)) : String(v))])) : h("p.muted", null, "無"),
          ...(Object.keys(tr.exit_indicators || {}).length ? [h("h4", null, "平倉信號時的指標"),
            h("dl.kv", null, Object.entries(tr.exit_indicators).map(([k, v]) => [h("dt", null, il[k] || k),
              h("dd", null, typeof v === "number" ? (Math.abs(v) < 1e4 ? v.toFixed(Math.max(st.digits, 2)) : FX.num(v, 2)) : String(v))]))] : []),
          ...(parts.length ? [h("h4", null, `分批平倉（${parts.length} 次；盈虧已含在上面的合計裡）`),
            h("table.grid.small", null, h("thead", null, h("tr", null, h("th", null, "成交時間"), h("th.num", null, "價格"), h("th.num", null, "手數"),
              h("th.num", null, "剩餘"), h("th.num", null, "點"), h("th.num", null, "美元"), h("th.num", null, "餘額"))),
              h("tbody", null, parts.map((x) => h("tr", null, h("td", null, FX.fmtTime(x.time)), h("td.num", null, f(x.price)), h("td.num", null, FX.num(x.lots, 2)),
                h("td.num", null, FX.num(x.lots_after, 2)), h("td.num", { class: FX.signClass(x.pnl_pips) }, FX.pips(x.pnl_pips, true)),
                h("td.num", { class: FX.signClass(x.pnl_usd) }, FX.usd(x.pnl_usd, true)), h("td.num", null, FX.usd(x.balance_after))))))] : []),
          h("h4", null, "中途改單"),
          mods.length ? h("table.grid.small", null, h("thead", null, h("tr", null, h("th", null, "生效時間"), h("th", null, "項目"), h("th.num", null, "原值"), h("th.num", null, "新值"))),
            h("tbody", null, mods.map((m) => h("tr", null, h("td", null, FX.fmtTime(m.time)), h("td", null, FX.FIELD[m.field] || m.field),
              h("td.num", null, m.old === null ? "無" : f(m.old)), h("td.num", null, m.new === null ? "取消" : f(m.new)))))) : h("p.muted", null, "無"),
          h("p.muted.note", null, `時間按${FX.tzLabel()}顯示。點差成本是相對中間價的部分，即半個點差。觸及止損止盈的出場時間是觸及那一分鐘的開始。`));
      }
      function showEmpty() { FX.clear(panel).appendChild(h("p.muted", null, "這次回測沒有成交。")); }

      // 成交表
      const table = buildTradeTable(tableBox, updateExtremeButtons);
      updateExtremeButtons();
      // 被拒指令
      if (st.rejects.length) {
        rejBox.append(h("h3", null, `被拒的指令（${st.rejects.length}）`), FX.sortableTable([
          { key: "signal_time", label: "信號時間", get: (r) => FX.toSec(r.signal_time), fmt: (v) => FX.fmtTime(v) },
          { key: "bar_time", label: "本應成交時間", get: (r) => FX.toSec(r.bar_time), fmt: (v) => FX.fmtTime(v) },
          { key: "kind", label: "指令", fmt: (v) => FX.KIND[v] || v },
          { key: "direction", label: "方向", fmt: (v) => v ? FX.dirText(v) : "—" },
          { key: "reason", label: "原因" },
        ], st.rejects, { onRow: (r) => { const s = FX.toSec(r.bar_time || r.signal_time); jumpTo(s); } }));
      } else rejBox.append(h("p.muted", null, "沒有被拒的指令。"));
      // 掛單記錄
      if (st.orders.length) {
        const ordBox = h("div.rejects");
        pane.appendChild(ordBox);
        ordBox.append(h("h3", null, `掛單記錄（${st.orders.length}）`), FX.sortableTable([
          { key: "order_id", label: "#", fmt: (v) => v },
          { key: "direction", label: "方向", fmt: (v) => FX.dirText(v) },
          { key: "kind", label: "類型", fmt: (v) => FX.ORDER_KIND[v] || v },
          { key: "price", label: "掛單價", fmt: (v) => FX.price(v, st.digits) },
          { key: "placed_time", label: "生效時間", get: (o) => FX.toSec(o.placed_time), fmt: (v) => FX.fmtTime(v) },
          { key: "status", label: "結果", fmt: (v) => FX.ORDER_STATUS[v] || v },
          { key: "end_time", label: "結束時間", get: (o) => FX.toSec(o.end_time), fmt: (v) => FX.fmtTime(v) },
          { key: "trade_id", label: "成交編號", fmt: (v) => (v ? "#" + v : "—") },
        ], st.orders, { onRow: (o) => { const tr = o.trade_id && st.byId.get(o.trade_id); if (tr) select(tr, true); else showOrder(o); } }));
      }
      async function showOrder(o) {
        st.sel = null; st.selOrder = o; updateHash();
        const s0 = FX.toSec(o.placed_time), s1 = FX.toSec(o.end_time);
        const my = beginNav();
        const ok = await resetWindow(s0 - 150 * tfSec(), s1 + 150 * tfSec());
        if (!ok || my !== nav) return;
        drawSelected(); scheduleMarkers();
        const i0 = Math.max(0, snapIdx(s0)), i1 = Math.max(i0, snapIdx(s1));
        focusRange(i0, i1, 50);
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
      async function jumpTo(s) {
        st.sel = null; st.selOrder = null; drawSelected(); updateHash();
        const my = beginNav();
        const ok = await resetWindow(s - 200 * tfSec(), s + 200 * tfSec());
        if (!ok || my !== nav) return;
        const i = Math.max(0, snapIdx(s));
        focusRange(i, i, 60);
        window.scrollTo({ top: 0, behavior: "smooth" });
      }

      const onKey = (e) => {
        if (st.tab !== "review") return;
        const tag = (e.target && e.target.tagName) || "";
        if (/^(INPUT|SELECT|TEXTAREA)$/.test(tag)) return;
        if (e.key === "ArrowLeft") { e.preventDefault(); step(-1); }
        else if (e.key === "ArrowRight") { e.preventDefault(); step(1); }
      };
      document.addEventListener("keydown", onKey);
      const onTz = () => {
        chart.applyOptions({ localization: FX.chartLocalization(), timeScale: { tickMarkFormatter: FX.tickFormatter } });
        table.rerender(); if (st.sel) renderPanel(st.sel);
      };
      document.addEventListener("fx-tz", onTz);
      cleanups.push(() => {
        beginNav();
        document.removeEventListener("keydown", onKey);
        document.removeEventListener("fx-tz", onTz);
        clearTimeout(mkTimer);
        chart.remove();
      });

      function extremeTrade(kind) {
        let best = null;
        for (const tr of st.view) {
          const value = tr.pnl_usd;
          if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) continue;
          const pnl = Number(value);
          if (kind === "win" ? pnl <= 0 : pnl >= 0) continue;
          if (!best || (kind === "win" ? pnl > Number(best.pnl_usd) : pnl < Number(best.pnl_usd))) best = tr;
        }
        return best;
      }
      function updateExtremeButtons() {
        maxWinBtn.disabled = !extremeTrade("win");
        maxLossBtn.disabled = !extremeTrade("loss");
      }
      return { focusTrade, renderPanel, table, showEmpty, refreshMarkers: scheduleMarkers };
    }

    // 成交表：篩選、排序、虛擬滾動
    function buildTradeTable(box, onViewChange) {
      const reasons = [...new Set(st.trades.map((t) => t.exit_reason))];
      const fDir = h("select", null, h("option", { value: "" }, "全部方向"), h("option", { value: "long" }, "做多"), h("option", { value: "short" }, "做空"));
      const fReason = h("select", null, h("option", { value: "" }, "全部出場原因"), reasons.map((r) => h("option", { value: r }, FX.reasonText(r))));
      const fPnl = h("select", null, h("option", { value: "" }, "盈虧不限"), h("option", { value: "win" }, "只看盈利"), h("option", { value: "loss" }, "只看虧損"));
      const count = h("span.muted");
      const anyOrder = st.trades.some((t) => t.entry_order);
      const cols = [
        { key: "trade_id", label: "#", w: "56px", num: true, fmt: (v) => v },
        { key: "direction", label: "方向", w: "56px", fmt: (v) => h("span", { class: v === "long" ? "long" : "short" }, FX.dirText(v)) },
        ...(anyOrder ? [{ key: "_how", label: "入場方式", w: "70px", fmt: (v) => v }] : []),
        { key: "_e", label: "入場時間", w: "150px", fmt: (v) => FX.fmtTime(v) },
        { key: "entry_price", label: "入場價", w: "90px", num: true, fmt: (v) => FX.price(v, st.digits) },
        { key: "_x", label: "出場時間", w: "150px", fmt: (v) => FX.fmtTime(v) },
        { key: "exit_price", label: "出場價", w: "90px", num: true, fmt: (v) => FX.price(v, st.digits) },
        { key: "_rs", label: "出場原因", w: "minmax(90px,1fr)", fmt: (v) => v },
        { key: "lots", label: "手數", w: "60px", num: true, fmt: (v) => FX.num(v, 2) },
        { key: "pnl_pips", label: "點數", w: "76px", num: true, fmt: (v) => FX.pips(v, true), cls: FX.signClass },
        { key: "pnl_usd", label: "美元", w: "90px", num: true, fmt: (v) => FX.usd(v, true), cls: FX.signClass },
        { key: "balance_after", label: "餘額", w: "96px", num: true, fmt: (v) => FX.usd(v) },
      ];
      const tmpl = cols.map((c) => c.w).join(" ");
      let sortKey = "trade_id", asc = true;
      const headRow = h("div.vt-row.vt-head", { style: { gridTemplateColumns: tmpl } });
      const scroller = h("div.vt-body");
      const spacer = h("div.vt-spacer");
      const rowsBox = h("div.vt-rows");
      spacer.appendChild(rowsBox); scroller.appendChild(spacer);
      box.append(h("div.table-tools", null, h("h3", null, "成交明細"), fDir, fReason, fPnl, count, h("span.muted", null, "點擊一行在圖上查看")),
        h("div.vt", null, h("div.vt-inner", null, headRow, scroller)));

      function renderHead(focusKey) {
        FX.clear(headRow);
        for (const c of cols) {
          const active = sortKey === c.key;
          const button = h("button", {
            class: "grid-sort" + (c.num ? " num" : "") + (active ? (asc ? " asc" : " desc") : ""), type: "button",
            "aria-label": active ? c.label + (asc ? "（升序）" : "（降序）") : c.label,
            onclick: () => { if (active) asc = !asc; else { sortKey = c.key; asc = true; } apply(c.key); },
          }, c.label);
          headRow.appendChild(button);
          if (c.key === focusKey) button.focus({ preventScroll: true });
        }
      }
      function apply(focusKey) {
        const dir = fDir.value, rs = fReason.value, pnl = fPnl.value;
        st.view = st.trades.filter((t) => (!dir || t.direction === dir) && (!rs || t.exit_reason === rs) &&
          (!pnl || (pnl === "win" ? t.pnl_usd > 0 : t.pnl_usd <= 0)));
        const k = sortKey;
        st.view.sort((a, b) => { const x = a[k], y = b[k]; return (x < y ? -1 : x > y ? 1 : a.trade_id - b.trade_id) * (asc ? 1 : -1); });
        if (onViewChange) onViewChange();
        count.textContent = `共 ${st.view.length} 筆` + (st.view.length !== st.trades.length ? `（全部 ${st.trades.length}）` : "");
        spacer.style.height = st.view.length * ROW + "px";
        renderHead(focusKey); draw();
        if (st.sel) counterOnly();
      }
      function counterOnly() { /* 計數在 focusTrade 裡更新；篩選後只刷新文字 */
        const el = document.querySelector(".counter");
        if (el && st.sel) { const i = st.view.indexOf(st.sel); el.textContent = (i < 0 ? "—" : i + 1) + " / " + st.view.length + (i < 0 ? "（這筆被篩選隱藏）" : ""); }
      }
      function draw() {
        const top = scroller.scrollTop, hgt = scroller.clientHeight || 400;
        const i0 = Math.max(0, Math.floor(top / ROW) - 8), i1 = Math.min(st.view.length, Math.ceil((top + hgt) / ROW) + 8);
        FX.clear(rowsBox);
        rowsBox.style.transform = `translateY(${i0 * ROW}px)`;
        for (let i = i0; i < i1; i++) {
          const t = st.view[i];
          const r = h("div.vt-row", { class: "vt-row" + (t === st.sel ? " selected" : ""), style: { gridTemplateColumns: tmpl } },
            cols.map((c) => h("div", { class: (c.num ? "num " : "") + (c.cls ? c.cls(t[c.key]) : "") }, c.fmt(t[c.key]))));
          r.addEventListener("click", () => select(t, false));
          rowsBox.appendChild(r);
        }
      }
      let raf = 0;
      scroller.addEventListener("scroll", () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(draw); });
      for (const s of [fDir, fReason, fPnl]) s.addEventListener("change", () => { scroller.scrollTop = 0; apply(); });
      apply();
      return {
        rerender: draw,
        markSelected(tr, scroll) {
          if (scroll) {
            const i = st.view.indexOf(tr);
            if (i >= 0) {
              const top = i * ROW, vis = scroller.clientHeight || 400;
              if (top < scroller.scrollTop || top > scroller.scrollTop + vis - ROW) scroller.scrollTop = Math.max(0, top - vis / 2);
            }
          }
          draw();
        },
      };
    }

    // ── 統計 ──────────────────────────────────────────
    function buildStats(pane) {
      const d = st.detail, s = d.summary || {}, p = d.params;
      const card = (label, value, cls) => h("div.card", null, h("div.card-label", null, label), h("div", { class: "card-value " + (cls || "") }, value));
      const cost = s.cost_usd || {};
      pane.append(
        h("div.cards", null,
          card("成交筆數", FX.num(s.n_trades, 0)), card("勝率", FX.pct(s.win_rate)), card("盈虧比", s.payoff_ratio === null || s.payoff_ratio === undefined ? "—" : FX.num(s.payoff_ratio, 2)),
          card("淨盈虧（美元）", FX.usd(s.net_pnl_usd, true), FX.signClass(s.net_pnl_usd)),
          card("初始 → 最終資金", `${FX.num(s.initial_balance, 0)} → ${FX.num(s.final_balance, 0)}`),
          card("最大回撤", `${FX.usd(s.max_drawdown_usd)}（${FX.pctRaw(s.max_drawdown_pct)}）`, "neg"),
          card("每筆期望", `${FX.usd(s.expectancy_usd, true)} 美元 / ${(s.expectancy_pips > 0 ? "+" : "") + FX.num(s.expectancy_pips, 2)} 點`, FX.signClass(s.expectancy_usd)),
          card("平均盈利 / 平均虧損", `${FX.usd(s.avg_win_usd)} / ${FX.usd(s.avg_loss_usd)}`),
          card("成本合計（美元）", `${FX.usd(cost.total)}（點差 ${FX.usd(cost.spread)}，滑點 ${FX.usd(cost.slippage)}）`),
          card("首筆入場 / 末筆出場", `${FX.fmtTime(s.first_entry)} / ${FX.fmtTime(s.last_exit)}`),
          card("判定次數", FX.num(s.n_decisions, 0)), card("被拒指令", FX.num(s.n_rejects, 0))),
        h("h3", null, "資金曲線"), h("p.muted", null, "橫軸為每筆的出場時間（分批平倉的每次落袋各一個點）；下方為距前高的回撤（美元）。"));
      const eqBox = h("div.chart.eq"), ddBox = h("div.chart.dd");
      pane.append(eqBox, ddBox);
      const order = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
      pane.append(h("div.groups", null,
        FX.groupTable("按出場原因", d.groups.by_exit_reason, FX.reasonText),
        FX.groupTable("按方向", d.groups.by_direction, FX.dirText),
        FX.groupTable("按年（出場時間，UTC）", d.groups.by_year, null, order)));
      const sp = d.strategy.params || {}, pl = d.strategy.param_labels || {};
      const prow = [["策略", d.strategy.title || p.strategy], ["品種", p.cross_symbol === true ? `${p.symbol}（研究用試跑；策略本身是 ${p.declared_symbol || "另一個品種"}，不算篩選）` : p.symbol], ["判定週期", p.timeframe], ["區間（UTC，不含終點）", FX.rangeText(p.start, p.end)],
        ...Object.entries(sp).map(([k, v]) => [pl[k] || k, v]), ["成本", FX.costText({ ...p, ...(d.comparison_basis || {}).fields })], ["倉位", FX.sizingText(p)], ["初始資金", FX.num(p.initial_balance, 0)],
        ["運行耗時", (p.run_seconds ? FX.num((p.load_seconds || 0) + p.run_seconds, 1) + " 秒" : "—")]];
      pane.append(h("h3", null, "運行參數"), h("dl.kv.wide", null, prow.map(([k, v]) => [h("dt", null, k), h("dd", null, String(v))])));

      const eq = FX.equityPoints(st.trades, s.initial_balance || p.initial_balance);
      const c1 = LWC.createChart(eqBox, FX.wideChart(300));
      const c2 = LWC.createChart(ddBox, FX.wideChart(140));
      c1.addLineSeries({ color: "#4ea1ff", lineWidth: 2, priceLineVisible: false }).setData(eq);
      c2.addAreaSeries({ lineColor: "#ef4444", topColor: "rgba(239,68,68,0.05)", bottomColor: "rgba(239,68,68,0.4)", lineWidth: 1, priceLineVisible: false, invertFilledArea: true }).setData(FX.drawdownPoints(eq));
      const fit = () => { c1.timeScale().fitContent(); c2.timeScale().fitContent(); };
      fit();
      const fitTimer = setTimeout(fit, 60);     // 等容器量好尺寸再鋪滿一次
      let syncing = false;
      const sync = (a, b) => a.timeScale().subscribeVisibleLogicalRangeChange((r) => { if (syncing || !r) return; syncing = true; b.timeScale().setVisibleLogicalRange(r); syncing = false; });
      sync(c1, c2); sync(c2, c1);
      const onTz = () => { for (const c of [c1, c2]) c.applyOptions({ localization: FX.chartLocalization(), timeScale: { tickMarkFormatter: FX.tickFormatter } }); };
      document.addEventListener("fx-tz", onTz);
      cleanups.push(() => { clearTimeout(fitTimer); document.removeEventListener("fx-tz", onTz); c1.remove(); c2.remove(); });
    }

    // ── 改參數重跑 ────────────────────────────────────
    function buildRerun(pane) {
      const d = st.detail, p = d.params, meta = st.meta;
      const cutDate = meta.holdout_start.slice(0, 10);
      const lastStart = new Date(Date.parse(cutDate + "T00:00:00Z") - 86400000).toISOString().slice(0, 10);
      if (!d.rerun_allowed) { pane.appendChild(FX.errorBox("找不到這次回測所用的策略，無法重跑。")); return; }
      const dateOf = (x) => (x ? String(x).slice(0, 10) : "");
      const inp = (attrs) => h("input", { type: "number", step: "any", ...attrs });
      const currentStrategy = (meta.strategies || []).find((s) => s.key === d.strategy.key) || {};
      const historicalParams = d.strategy.params || {}, sp = currentStrategy.params || historicalParams;
      const pl = currentStrategy.param_labels || d.strategy.param_labels || {};
      const pInputs = {};
      const pFields = Object.entries(sp).map(([k, v]) => {
        const historical = historicalParams[k];
        const initial = historical !== undefined && typeof historical === typeof v ? historical : v;
        pInputs[k] = typeof v === "boolean"
          ? h("select", null, [true, false].map((choice) => h("option", { value: String(choice), selected: choice === initial }, String(choice))))
          : inp({ value: initial });
        return h("label.field", null, h("span", null, pl[k] || k), pInputs[k]);
      });
      const cost = h("select", null, Object.entries(FX.COST).map(([k, v]) => h("option", { value: k, selected: p.cost_model === k }, v)));
      const spread = inp({ value: p.spread_pips === null || p.spread_pips === undefined ? "" : p.spread_pips, min: 0 });
      const slip = inp({ value: p.slippage_pips || 0, min: 0 });
      const sizing = h("select", null, Object.entries(FX.SIZING).map(([k, v]) => h("option", { value: k, selected: p.sizing === k }, v)));
      const risk = inp({ value: p.risk_pct === null || p.risk_pct === undefined ? 1 : p.risk_pct, min: 0 });
      const lots = inp({ value: p.lots === null || p.lots === undefined ? 0.1 : p.lots, min: 0 });
      const balance = inp({ value: p.initial_balance, min: 0 });
      let endDef = dateOf(p.end); if (endDef > cutDate) endDef = cutDate;
      let startDef = dateOf(p.start); if (startDef > lastStart) startDef = lastStart;
      const start = h("input", { type: "date", value: startDef, max: lastStart, min: "2000-01-01" });
      const end = h("input", { type: "date", value: endDef, max: cutDate, min: "2000-01-02" });
      const tf = FX.rerunTimeframe(d, meta, p.timeframe);
      const spreadField = h("label.field", null, h("span", null, "點差（點）"), spread);
      const riskField = h("label.field", null, h("span", null, "每筆風險（% 權益）"), risk);
      const lotsField = h("label.field", null, h("span", null, "固定手數"), lots);
      const msg = h("div");
      const runBtn = h("button.btn.primary", { type: "submit" }, "檢視重跑差異");
      let preview = null, formRevision = 0;
      async function submitReviewed(reviewedBody) {
        try {
          const created = await FX.post("/api/jobs", reviewedBody);
          const id = created.id || created.job_id;
          FX.clear(msg).append(h("p.ok", null,
            created.deduplicated ? "這項要求已存在，已開啟既有任務。" : "已提交重跑。",
            " ", id ? h("a", { href: "#/runs?job=" + encodeURIComponent(id) }, "查看任務狀態") : null,
            created.run_id ? h("span", null, " ", h("a", { href: "#/run/" + encodeURIComponent(created.run_id) }, "查看已記錄的回測條件與結果")) : null));
          jobs.refresh();
          if (created.deduplicated && id) FX.go("#/runs?job=" + encodeURIComponent(id));
        } catch (err) { FX.clear(msg).appendChild(FX.errorBox(err.message)); }
      }
      const toggle = () => { spreadField.style.display = cost.value === "fixed" ? "" : "none"; riskField.style.display = sizing.value === "risk" ? "" : "none"; lotsField.style.display = sizing.value === "fixed" ? "" : "none"; };
      cost.addEventListener("change", toggle); sizing.addEventListener("change", toggle);
      const form = h("form.rerun", { onsubmit: async (e) => {
        e.preventDefault();
        FX.clear(msg);
        if (end.value > cutDate || start.value >= cutDate) { msg.appendChild(FX.errorBox(`平台不跑保留段：結束日期最晚 ${cutDate}（不含當天）。`)); return; }
        const params = {};
        for (const [k, el] of Object.entries(pInputs)) params[k] = typeof sp[k] === "boolean" ? el.value === "true" : el.value;
        const body = { base_run: runId, strategy: d.strategy.key, symbol: p.symbol, tf: tf.value, start: start.value, end: end.value,
          cost: cost.value, spread: cost.value === "fixed" ? spread.valueAsNumber : null, slippage: slip.valueAsNumber || 0, sizing: sizing.value,
          commission_usd_per_lot: p.commission_usd_per_lot ?? 0, trade_through_pips: p.trade_through_pips ?? 0,
          risk: sizing.value === "risk" ? risk.value : null, lots: sizing.value === "fixed" ? lots.value : null, balance: balance.value, params };
        runBtn.disabled = true;
        preview?.invalidate(); preview = null;
        const revision = formRevision;
        try {
          const result = await FX.post("/api/jobs/preview", body);
          if (revision !== formRevision) return;
          preview = FX.renderRerunPreview(msg, result, body, submitReviewed);
        }
        catch (err) { msg.appendChild(FX.errorBox(err.message)); }
        finally { runBtn.disabled = false; }
      } },
        h("fieldset", null, h("legend", null, "策略參數"), pFields),
        h("fieldset", null, h("legend", null, "成本"), h("label.field", null, h("span", null, "成本模式"), cost), spreadField, h("label.field", null, h("span", null, "滑點（點）"), slip)),
        h("fieldset", null, h("legend", null, "倉位與資金"), h("label.field", null, h("span", null, "倉位方式"), sizing), riskField, lotsField, h("label.field", null, h("span", null, "初始資金（美元）"), balance)),
        h("fieldset", null, h("legend", null, "區間與週期"), h("label.field", null, h("span", null, "品種"), h("input", { value: p.symbol, disabled: true })),
          h("label.field", null, h("span", null, "起始日期（UTC，含）"), start), h("label.field", null, h("span", null, "結束日期（UTC，不含）"), end),
          h("label.field", null, h("span", null, "判定週期"), tf),
          h("p.muted", null, `平台只跑調參段與驗證段：結束日期最晚 ${cutDate}。保留段只能在命令行顯式運行。`)),
        h("div.form-actions", null, runBtn, msg));
      const invalidatePreview = (event) => {
        if (event.target.closest?.(".confirm-differences")) return;
        formRevision++;
        if (!preview) return;
        preview.invalidate(); preview = null;
        runBtn.textContent = "檢視重跑差異";
      };
      form.addEventListener("input", invalidatePreview);
      form.addEventListener("change", invalidatePreview);
      toggle();
      if (d.holdout) {
        pane.appendChild(h("div.warn", null, "這是一次保留段回測，平台不提供保留段重跑。下面的表單已把日期收回到保留段之前，可以用同樣的參數在調參段或驗證段上跑。"));
      }
      const jobs = FX.jobsPanel((j) => j.base_run === runId, { emptyText: "這次回測還沒有重跑任務。" });
      cleanups.push(() => jobs.destroy());
      pane.append(form, jobs);
    }

    return { destroy() { destroyed = true; for (const f of cleanups) { try { f(); } catch (e) { /* 忽略 */ } } } };
  };
})();
