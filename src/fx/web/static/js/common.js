/* 共用：取數、格式化、時區切換、路由、小部件。全部掛在 window.FX 上。 */
(function () {
  "use strict";
  const FX = (window.FX = window.FX || {});

  // ── 取數 ────────────────────────────────────────────
  FX.get = async function (path) {
    const r = await fetch(path, { headers: { Accept: "application/json" } });
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) throw new Error((body && body.error) || "讀取失敗（" + r.status + "）");
    return body;
  };
  FX.token = function () {
    const m = document.querySelector('meta[name="fx-token"]');
    return m ? m.getAttribute("content") || "" : "";
  };
  FX.post = async function (path, obj) {
    const r = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json", "X-FX-Token": FX.token() },
      body: JSON.stringify(obj),
    });
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) throw new Error((body && body.error) || "提交失敗（" + r.status + "）");
    return body;
  };
  let metaPromise = null;
  FX.meta = function () {
    if (!metaPromise) metaPromise = FX.get("/api/meta").catch((e) => { metaPromise = null; throw e; });
    return metaPromise;
  };

  // ── DOM ─────────────────────────────────────────────
  /** h("div.cls#id", {attrs / on*: fn}, 子節點…)；字符串一律當文本，不當 HTML。 */
  FX.h = function (tag, attrs, ...kids) {
    const m = tag.match(/^([a-z0-9]+)((?:[.#][\w-]+)*)$/i);
    const el = document.createElement(m ? m[1] : tag);
    if (m && m[2]) for (const part of m[2].match(/[.#][\w-]+/g)) {
      if (part[0] === ".") el.classList.add(part.slice(1)); else el.id = part.slice(1);
    }
    if (attrs) for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
      else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
      else if (k === "class") el.className = v;
      else if (k in el && typeof v !== "string") el[k] = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  };
  FX.clear = function (el) { while (el.firstChild) el.removeChild(el.firstChild); return el; };
  FX.errorBox = function (msg) { return FX.h("div.error", null, msg); };

  // ── 時區 ────────────────────────────────────────────
  const TZ_KEY = "fx.tz";
  FX.tz = (function () { try { return localStorage.getItem(TZ_KEY) || "local"; } catch (e) { return "local"; } })();
  FX.setTz = function (tz) {
    FX.tz = tz;
    try { localStorage.setItem(TZ_KEY, tz); } catch (e) { /* 無痕模式 */ }
    document.dispatchEvent(new CustomEvent("fx-tz"));
  };
  const pad = (n) => String(n).padStart(2, "0");
  function parts(sec) {
    const d = new Date(sec * 1000);
    if (FX.tz === "utc") return [d.getUTCFullYear(), d.getUTCMonth() + 1, d.getUTCDate(), d.getUTCHours(), d.getUTCMinutes(), d.getUTCSeconds()];
    return [d.getFullYear(), d.getMonth() + 1, d.getDate(), d.getHours(), d.getMinutes(), d.getSeconds()];
  }
  FX.toSec = function (x) {
    if (x === null || x === undefined || x === "") return null;
    if (typeof x === "number") return x;
    const ms = Date.parse(x);
    return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
  };
  /** mode: "min"（默認）| "sec" | "date" */
  FX.fmtTime = function (x, mode) {
    const s = FX.toSec(x);
    if (s === null) return "—";
    const [y, mo, d, h, mi, se] = parts(s);
    if (mode === "date") return `${y}-${pad(mo)}-${pad(d)}`;
    return `${y}-${pad(mo)}-${pad(d)} ${pad(h)}:${pad(mi)}` + (mode === "sec" ? ":" + pad(se) : "");
  };
  FX.tzLabel = function () { return FX.tz === "utc" ? "UTC" : "本地時間"; };
  /** 給圖表用的時間標籤：數據一律是 UTC 秒，只換顯示。 */
  FX.chartLocalization = function () {
    return { locale: "zh-TW", timeFormatter: (t) => FX.fmtTime(t) };
  };
  FX.tickFormatter = function (t, type) {
    const [y, mo, d, h, mi] = parts(t);
    if (type === 0) return String(y);
    if (type === 1) return `${y}-${pad(mo)}`;
    if (type === 2) return `${pad(mo)}-${pad(d)}`;
    return `${pad(h)}:${pad(mi)}`;
  };
  FX.durationText = function (sec) {
    if (sec === null || !Number.isFinite(sec)) return "—";
    const m = Math.round(sec / 60);
    if (m < 60) return m + " 分鐘";
    const h = Math.floor(m / 60), r = m % 60;
    if (h < 48) return h + " 小時" + (r ? " " + r + " 分" : "");
    return (h / 24).toFixed(1) + " 天";
  };

  // ── 數字 ────────────────────────────────────────────
  const nf = (d) => new Intl.NumberFormat("zh-TW", { minimumFractionDigits: d, maximumFractionDigits: d });
  const NF = {};
  FX.num = function (x, d = 2) {
    if (x === null || x === undefined || !Number.isFinite(+x)) return "—";
    return (NF[d] = NF[d] || nf(d)).format(+x);
  };
  FX.usd = function (x, signed) {
    if (x === null || x === undefined || !Number.isFinite(+x)) return "—";
    return (signed && x > 0 ? "+" : "") + FX.num(x, 2);
  };
  FX.pct = function (x, d = 1) { return x === null || x === undefined ? "—" : FX.num(x * 100, d) + "%"; };
  FX.pctRaw = function (x, d = 1) { return x === null || x === undefined ? "—" : FX.num(x, d) + "%"; };
  FX.pips = function (x, signed) {
    if (x === null || x === undefined || !Number.isFinite(+x)) return "—";
    return (signed && x > 0 ? "+" : "") + FX.num(x, 1);
  };
  FX.price = function (x, digits) {
    if (x === null || x === undefined || !Number.isFinite(+x)) return "—";
    return (+x).toFixed(digits === undefined ? 5 : digits);
  };
  FX.signClass = function (x) { return x > 0 ? "pos" : x < 0 ? "neg" : ""; };

  // ── 文案 ────────────────────────────────────────────
  FX.REASON = {
    stop: "止損", target: "止盈", both_stop: "同根觸及止損止盈（按止損）",
    signal_close: "信號平倉", end_of_data: "區間結束強平",
  };
  FX.reasonText = (r) => FX.REASON[r] || r || "—";
  FX.DIR = { long: "做多", short: "做空" };
  FX.dirText = (d) => FX.DIR[d] || d || "—";
  FX.KIND = { open: "開倉", modify: "改單", close: "平倉", order: "掛單", cancel: "撤單" };
  FX.ORDER_KIND = { stop: "突破單", limit: "回撤單" };
  FX.ORDER_STATUS = { filled: "成交", cancelled: "策略撤單", replaced: "被新指令替換", expired: "過期", rejected: "觸發但被拒", end_of_data: "區間結束仍掛著" };
  FX.COST = { data: "用數據自帶點差", fixed: "統一指定點差" };
  FX.SIZING = { risk: "按風險比例", fixed: "固定手數" };
  FX.FIELD = { stop: "止損", target: "止盈" };

  FX.segBadge = function (seg, holdout) {
    if (holdout) return FX.h("span.badge.holdout", { title: "保留段只能在命令行顯式運行；開發和調參期間不應看它的結果" }, "保留段");
    if (!seg || !seg.label) return FX.h("span.badge", null, "—");
    return FX.h("span.badge.seg-" + String(seg.key || "out").replace(/\+/g, "-"), null, seg.label);
  };
  FX.freezeBadge = function (fz) {
    if (!fz) return FX.h("span.badge", { title: "這次回測早於凍結流程上線，沒有記錄策略的凍結狀態" }, "—");
    const tip = fz.sheet_sha256 ? `規則單指紋 ${fz.sheet_sha256.slice(0, 12)}…；strategy.py 指紋 ${(fz.code_sha256 || "").slice(0, 12)}…` : "";
    const cls = { frozen: "span.badge.frozen", mismatch: "span.badge.unfrozen-warn", unfrozen: "span.badge", builtin: "span.badge" }[fz.status] || "span.badge";
    return FX.h(cls, { title: tip }, fz.label || fz.status);
  };
  FX.paramText = function (params, labels) {
    return Object.entries(params || {}).map(([k, v]) => `${(labels && labels[k]) || k} ${v}`).join("，");
  };
  FX.sizingText = function (p) {
    if (p.sizing === "fixed") return "固定 " + p.lots + " 手";
    if (p.sizing === "risk") return "每筆風險 " + p.risk_pct + "%";
    return "—";
  };
  FX.costText = function (p) {
    const s = p.cost_model === "fixed" ? `統一點差 ${p.spread_pips} 點` : "數據自帶點差";
    return s + (p.slippage_pips ? `，滑點 ${p.slippage_pips} 點` : "");
  };
  FX.rangeText = function (a, b) {
    const ds = (x) => { const s = FX.toSec(x); if (s === null) return "—"; const d = new Date(s * 1000); return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`; };
    return `${ds(a)} 至 ${ds(b)}`;
  };

  // ── 排序表格（小表，直接渲染）────────────────────────
  /** cols: [{key, label, get?(row), fmt?(v,row)→Node|string, cls?(v,row), num?:bool}] */
  FX.sortableTable = function (cols, rows, opts) {
    opts = opts || {};
    let sortKey = opts.sortKey || null, asc = opts.asc !== undefined ? opts.asc : true;
    const wrap = FX.h("div.table-wrap");
    function val(c, r) { return c.get ? c.get(r) : r[c.key]; }
    function render() {
      const data = rows.slice();
      if (sortKey) {
        const c = cols.find((x) => x.key === sortKey);
        data.sort((a, b) => {
          const x = val(c, a), y = val(c, b);
          if (x === y) return 0;
          if (x === null || x === undefined) return 1;
          if (y === null || y === undefined) return -1;
          return (x < y ? -1 : 1) * (asc ? 1 : -1);
        });
      }
      const thead = FX.h("thead", null, FX.h("tr", null, cols.map((c) =>
        FX.h("th", {
          class: (c.num ? "num " : "") + (c.sortable === false ? "" : "sortable") + (sortKey === c.key ? (asc ? " asc" : " desc") : ""),
          onclick: c.sortable === false ? null : () => { if (sortKey === c.key) asc = !asc; else { sortKey = c.key; asc = !c.num; } render(); },
        }, c.label))));
      const tbody = FX.h("tbody", null, data.map((r) => {
        const tr = FX.h("tr", { class: opts.rowClass ? opts.rowClass(r) : "" }, cols.map((c) => {
          const v = val(c, r);
          return FX.h("td", { class: (c.num ? "num " : "") + (c.cls ? c.cls(v, r) : "") }, c.fmt ? c.fmt(v, r) : (v === null || v === undefined ? "—" : String(v)));
        }));
        if (opts.onRow) { tr.classList.add("clickable"); tr.addEventListener("click", () => opts.onRow(r)); }
        return tr;
      }));
      FX.clear(wrap).appendChild(FX.h("table.grid", null, thead, tbody));
    }
    render();
    wrap.rerender = render;
    return wrap;
  };

  /** 匯總表：分組名 → {n, wins, win_rate, pnl_usd, pnl_pips, avg_pnl_usd, cost_usd} */
  FX.groupTable = function (title, groups, nameFn, order) {
    const rows = Object.entries(groups || {}).map(([k, g]) => ({ k, name: nameFn ? nameFn(k) : k, ...g }));
    if (order) rows.sort((a, b) => order(a.k, b.k));
    return FX.h("div.group", null, FX.h("h4", null, title), FX.sortableTable([
      { key: "name", label: "分組", get: (r) => r.name },
      { key: "n", label: "筆數", num: true },
      { key: "win_rate", label: "勝率", num: true, fmt: (v) => FX.pct(v) },
      { key: "pnl_usd", label: "盈虧（美元）", num: true, fmt: (v) => FX.usd(v, true), cls: FX.signClass },
      { key: "pnl_pips", label: "盈虧（點）", num: true, fmt: (v) => FX.pips(v, true), cls: FX.signClass },
      { key: "avg_pnl_usd", label: "平均每筆（美元）", num: true, fmt: (v) => FX.usd(v, true), cls: FX.signClass },
      { key: "cost_usd", label: "成本（美元）", num: true, fmt: (v) => FX.usd(v) },
    ], rows));
  };

  /** 資金曲線點：起點（首筆入場、初始資金）+ 每筆出場後餘額；同一秒只留最後一個。 */
  FX.equityPoints = function (trades, initial) {
    const pts = [];
    if (!trades.length) return pts;
    const sorted = trades.slice().sort((a, b) => FX.toSec(a.exit_time) - FX.toSec(b.exit_time) || a.trade_id - b.trade_id);
    const t0 = FX.toSec(sorted[0].entry_time);
    pts.push({ time: t0, value: initial });
    const add = (s, v) => {
      if (pts.length && pts[pts.length - 1].time >= s) { pts[pts.length - 1].value = v; return; }
      pts.push({ time: s, value: v });
    };
    for (const t of sorted) {
      for (const x of t.partial_exits || []) add(FX.toSec(x.time), x.balance_after);   // 分批平倉：每次落袋一個點
      add(FX.toSec(t.exit_time), t.balance_after);
    }
    return pts;
  };
  FX.drawdownPoints = function (eq) {
    let peak = -Infinity;
    return eq.map((p) => { peak = Math.max(peak, p.value); return { time: p.time, value: p.value - peak }; });
  };

  FX.chartTheme = function () {
    return {
      layout: { background: { type: "solid", color: "#141a22" }, textColor: "#c7d0db", fontFamily: "inherit" },
      grid: { vertLines: { color: "#1f2733" }, horzLines: { color: "#1f2733" } },
      rightPriceScale: { borderColor: "#2a3442" },
      timeScale: { borderColor: "#2a3442", timeVisible: true, secondsVisible: false, tickMarkFormatter: FX.tickFormatter },
      crosshair: { mode: 0 },
      localization: FX.chartLocalization(),
      autoSize: true,
    };
  };
  /** 資金曲線類：點多，允許壓得很密，才能整段鋪滿。 */
  FX.wideChart = function (height) {
    const o = FX.chartTheme();
    o.height = height;
    o.timeScale = { ...o.timeScale, minBarSpacing: 0.001, timeVisible: false };
    return o;
  };
  FX.PALETTE = ["#4ea1ff", "#f5a524", "#c084fc", "#2dd4bf", "#f472b6", "#a3e635", "#fb7185", "#94a3b8"];

  // ── 路由 ────────────────────────────────────────────
  FX.views = {};
  let current = null;
  FX.route = function () {
    const hash = location.hash.replace(/^#/, "") || "/";
    const [path, qs] = hash.split("?");
    const q = new URLSearchParams(qs || "");
    const seg = path.split("/").filter(Boolean).map(decodeURIComponent);
    const main = document.getElementById("main");
    if (current && current.destroy) { try { current.destroy(); } catch (e) { /* 忽略 */ } }
    current = null;
    FX.clear(main);
    document.querySelectorAll("nav a[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === (seg[0] || "list")));
    let v;
    if (!seg.length) v = FX.views.list(main);
    else if (seg[0] === "run" && seg[1]) v = FX.views.run(main, seg[1], q);
    else if (seg[0] === "screen") v = seg[1] ? FX.views.screen(main, seg[1]) : FX.views.screenList(main);
    else if (seg[0] === "gen") v = seg[1] ? FX.views.gen(main, seg[1]) : FX.views.genList(main);
    else if (seg[0] === "compare") v = FX.views.compare(main, (seg[1] || "").split(",").filter(Boolean));
    else { main.appendChild(FX.errorBox("找不到這個頁面")); return; }
    current = v || null;
  };
  FX.go = function (hash) { if (location.hash === hash) FX.route(); else location.hash = hash; };

  document.addEventListener("DOMContentLoaded", () => {
    const sel = document.getElementById("tz");
    sel.value = FX.tz;
    sel.addEventListener("change", () => FX.setTz(sel.value));
    window.addEventListener("hashchange", FX.route);
    FX.route();
  });
})();
