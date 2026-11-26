/* 共用：取數、格式化、時區切換、路由、小部件。全部掛在 window.FX 上。 */
(function () {
  "use strict";
  const FX = (window.FX = window.FX || {});

  // ── 取數 ────────────────────────────────────────────
  FX.get = async function (path) {
    const r = await fetch(path, { headers: { Accept: "application/json" } });
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) {
      const error = new Error((body && body.error) || "讀取失敗（" + r.status + "）");
      error.status = r.status;
      throw error;
    }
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
  /** 清空後放入子節點；null / undefined / false 跳過（原生 append 會把 null 變成文字）。 */
  FX.fill = function (el, ...kids) {
    FX.clear(el);
    for (const k of kids.flat(Infinity)) if (k !== null && k !== undefined && k !== false) el.append(k);
    return el;
  };
  // ── 策略生成工具（策略生成頁與收件庫共用）──────────────
  FX.genTool = {
    PROVIDER: { claude: "Claude Code CLI", codex: "Codex CLI" },
    ROLES: ["sheet", "impl", "review"],
    ROLE_LABEL: { sheet: "寫規則單", impl: "寫實現", review: "抽查" },
    /** 角色 Agent 下拉的選項：空值＝沿用全域工具；不可用的 Agent 不列出（除非正是當前選的）。 */
    agentOptions(agents, chosen, emptyLabel) {
      const list = agents || {};
      const choices = [FX.h("option", { value: "" }, emptyLabel || "使用全域工具")];
      Object.entries(list).forEach(([id, a]) => {
        if (a.available !== false || id === chosen) {
          choices.push(FX.h("option", { value: id, disabled: a.available === false },
            `${a.name || id}（${a.provider || ""}${a.model ? " · " + a.model : ""}${a.available === false ? " · 不可用" : ""}）`));
        }
      });
      if (chosen && !list[chosen]) choices.push(FX.h("option", { value: chosen, disabled: true }, `${chosen}（不可用）`));
      return choices;
    },
    /** 當前生效工具的簡短文字：沒設角色 Agent 就只寫全域工具，否則逐角色列出。 */
    summary(st) {
      const G = FX.genTool;
      if (!st) return "";
      const base = G.PROVIDER[st.provider] || st.provider || "—";
      const roles = st.agent_roles || {}, agents = st.agents || {};
      if (!G.ROLES.some((r) => roles[r])) return `生成工具：${base}`;
      return "生成工具：" + G.ROLES.map((r) => {
        const id = roles[r];
        return `${G.ROLE_LABEL[r]} ${id ? ((agents[id] && agents[id].name) || id) : "沿用 " + base}`;
      }).join("／");
    },
  };

  /** 長錯誤（Python traceback 等）收成一行摘要＋「複製」，完整原文可展開；短文字原樣顯示。一律 textContent，不走 innerHTML。 */
  FX.errorText = function (text, cls) {
    const full = text === null || text === undefined ? "" : String(text);
    const trace = /Traceback \(most recent call last\)|File "[^"]*", line \d+/.test(full);
    if (!trace && full.length <= 160) return FX.h("span", { class: cls || null }, full);
    const lines = full.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
    let sum = lines.length ? lines[lines.length - 1] : full.trim();
    if (trace && lines.length <= 1) {
      let last = null;
      const re = /[A-Za-z_][\w.]*(?:Error|Exception)\w*:\s/g;
      for (let m; (m = re.exec(full));) last = m.index;
      if (last !== null) sum = full.slice(last).trim();
    }
    if (sum.length > 120) sum = sum.slice(0, 120) + "…";
    const copy = (t) => {
      if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(t);
      return new Promise((ok, no) => {
        const ta = FX.h("textarea", { readOnly: true, style: { position: "fixed", opacity: "0", top: "0", left: "0" } });
        ta.value = t; document.body.appendChild(ta); ta.select();
        let done = false;
        try { done = document.execCommand("copy"); } catch (e) { done = false; }
        ta.remove(); done ? ok() : no(new Error("copy failed"));
      });
    };
    const btn = FX.h("button.btn.ghost.err-copy", { type: "button", "aria-label": "複製完整錯誤訊息" }, "複製");
    let timer = null;
    btn.addEventListener("click", (ev) => {
      ev.preventDefault(); ev.stopPropagation();
      const flash = (label) => { btn.textContent = label; clearTimeout(timer); timer = setTimeout(() => { btn.textContent = "複製"; }, 1500); };
      let p;
      try { p = copy(full); } catch (e) { p = Promise.reject(e); }
      p.then(() => flash("已複製"), () => flash("複製失敗"));
    });
    return FX.h("span.err-text", { class: cls ? "err-text " + cls : "err-text" },
      FX.h("details", null, FX.h("summary", { title: "展開完整錯誤訊息" }, sum), FX.h("pre.err-full", null, full)), btn);
  };
  /** 出錯：說明發生了什麼；給了 retry 就附一個「重試」按鈕。 */
  FX.errorBox = function (msg, retry) {
    return FX.h("div.error", { role: "alert" }, FX.errorText(msg),
      retry ? FX.h("button.btn", { onclick: retry }, "重試") : null);
  };
  FX.loading = function (text) { return FX.h("div.loading", { role: "status" }, text || "讀取中…"); };
  /** 空狀態：一句標題、一句說明、可選一條終端機命令。 */
  FX.empty = function (title, text, cmd) {
    return FX.h("div.empty", null, FX.h("b", null, title), text ? FX.h("div", null, text) : null, cmd ? FX.h("code", null, cmd) : null);
  };
  /** 讀取接口並把結果交給 render；期間顯示讀取中，出錯顯示錯誤和重試。 */
  FX.load = function (box, path, render) {
    const go = () => {
      FX.clear(box).appendChild(FX.loading());
      return FX.get(path).then((d) => { FX.clear(box); render(d); })
        .catch((e) => FX.clear(box).appendChild(FX.errorBox(e.message, go)));
    };
    return go();
  };
  FX.cssVar = function (name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  };

  // ── 圖標（內聯 SVG，24 格，線條）──────────────────────
  const ICONS = {
    overview: "M3 13h8V3H3zM13 21h8V11h-8zM13 3v6h8V3zM3 21h8v-6H3z",
    data: "M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3zM4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6",
    library: "M4 4h5v16H4zM10 4h5v16h-5zM16.5 4.5l3.8 1-3.9 15-3.8-1",
    gen: "M12 3l1.8 4.7L18.5 9l-4.7 1.8L12 15.5l-1.8-4.7L5.5 9l4.7-1.3zM18 15l.9 2.1L21 18l-2.1.9L18 21l-.9-2.1L15 18l2.1-.9z",
    inbox: "M3 13l3-8h12l3 8v6H3zM3 13h5l1.5 3h5l1.5-3h5",
    screen: "M3 4h18l-7 8.5V19l-4 2v-8.5z",
    runs: "M3 3v18h18M7 15l4-5 3 3 5-7",
    system: "M12 9a3 3 0 100 6 3 3 0 000-6zM19.4 13a7.6 7.6 0 000-2l2-1.6-2-3.4-2.4 1a7.4 7.4 0 00-1.7-1L15 3.5h-4l-.4 2.5a7.4 7.4 0 00-1.7 1l-2.4-1-2 3.4L6.6 11a7.6 7.6 0 000 2l-2 1.6 2 3.4 2.4-1a7.4 7.4 0 001.7 1l.4 2.5h4l.4-2.5a7.4 7.4 0 001.7-1l2.4 1 2-3.4z",
    side: "M4 5h16M4 12h16M4 19h16",
    sun: "M12 4V2M12 22v-2M4 12H2M22 12h-2M5.6 5.6L4.2 4.2M19.8 19.8l-1.4-1.4M5.6 18.4l-1.4 1.4M19.8 4.2l-1.4 1.4M12 8a4 4 0 100 8 4 4 0 000-8z",
    moon: "M20 14.5A8 8 0 019.5 4 8 8 0 1020 14.5z",
    mark: "M3 17l5-6 4 3 6-8M15 6h3v3",
    core: "M12 2.5l8 9.5-8 9.5-8-9.5zM4 12h16M12 2.5v19",
    live: "M4.9 8.5a10 10 0 0114.2 0M7.8 11.4a6 6 0 018.4 0M10.6 14.3a2 2 0 012.8 0M12 18h.01",
  };
  FX.icon = function (name, size) {
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    const n = String(size || 18);
    for (const [k, v] of Object.entries({ width: n, height: n, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
      "stroke-width": "1.7", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" })) svg.setAttribute(k, v);
    const p = document.createElementNS(NS, "path");
    p.setAttribute("d", ICONS[name] || "");
    svg.appendChild(p);
    return svg;
  };
  FX.dot = function (level, title) { return FX.h("span.dot." + (level || "idle"), title ? { title } : null); };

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
  /** 距今多久（秒或時間字符串）。 */
  FX.ago = function (x) {
    const s = FX.toSec(x);
    if (s === null) return "—";
    const d = Math.max(0, Date.now() / 1000 - s);
    if (d < 60) return "剛剛";
    if (d < 3600) return Math.floor(d / 60) + " 分鐘前";
    if (d < 86400 * 2) return Math.floor(d / 3600) + " 小時前";
    return Math.floor(d / 86400) + " 天前";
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
    if (!seg || !seg.label) return FX.h("span.badge.idle", null, "—");
    return FX.h("span.badge.seg-" + String(seg.key || "out").replace(/\+/g, "-"), null, seg.label);
  };
  FX.freezeBadge = function (fz) {
    if (!fz) return FX.h("span.badge", { title: "這次回測早於凍結流程上線，沒有記錄策略的凍結狀態" }, "—");
    const tip = fz.sheet_sha256 ? `規則單指紋 ${fz.sheet_sha256.slice(0, 12)}…；strategy.py 指紋 ${(fz.code_sha256 || "").slice(0, 12)}…` : "";
    const cls = { frozen: "span.badge.frozen", mismatch: "span.badge.fault", unfrozen: "span.badge.idle", builtin: "span.badge.idle" }[fz.status] || "span.badge";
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
    p = p || {};
    const value = (key) => p[key] === null || p[key] === undefined ? "未記錄" : String(p[key]);
    const parts = [p.cost_model === "fixed" ? `統一點差 ${value("spread_pips")} 點` : "數據自帶點差"];
    if (p.slippage_pips !== null && p.slippage_pips !== undefined && +p.slippage_pips !== 0) parts.push(`滑點 ${value("slippage_pips")} 點`);
    parts.push(`佣金 ${value("commission_usd_per_lot")} 美元／手`);
    parts.push(`穿價 ${value("trade_through_pips")} 點`);
    if (p.spread_floor_enabled === true) {
      parts.push(`點差下限 ${value("spread_floor_pips")} 點`);
    } else if (p.spread_floor_enabled === false) {
      parts.push("點差下限停用");
    } else if (p.spread_floor_enabled === null && (p.spread_floor_pips === null || p.spread_floor_pips === undefined)) {
      parts.push("點差下限未記錄");
    } else if (p.spread_floor_pips !== undefined) {
      parts.push(p.spread_floor_pips === null ? "點差下限停用" : `點差下限 ${value("spread_floor_pips")} 點`);
    } else parts.push("點差下限未記錄");
    return parts.join("，");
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
          class: (c.num ? "num " : "") + (c.optional ? "hide-narrow " : "") + (c.sortable === false ? "" : "sortable") + (sortKey === c.key ? (asc ? " asc" : " desc") : ""),
          title: c.title || null,
          onclick: c.sortable === false ? null : () => {
            if (sortKey === c.key) asc = !asc; else { sortKey = c.key; asc = !c.num; }
            if (opts.onSort) opts.onSort({ sortKey, asc });
            render();
          },
        }, c.label))));
      const tbody = FX.h("tbody", null, data.map((r) => {
        const tr = FX.h("tr", { class: opts.rowClass ? opts.rowClass(r) : "" }, cols.map((c) => {
          const v = val(c, r);
          return FX.h("td", { class: (c.num ? "num " : "") + (c.optional ? "hide-narrow " : "") + (c.cls ? c.cls(v, r) : "") }, c.fmt ? c.fmt(v, r) : (v === null || v === undefined ? "—" : String(v)));
        }));
        if (opts.onRow) { tr.classList.add("clickable"); tr.addEventListener("click", () => opts.onRow(r)); }
        return tr;
      }));
      FX.clear(wrap).appendChild(FX.h("table.grid" + (opts.tableClass ? "." + opts.tableClass : ""), null, thead, tbody));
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

  /** 圖表配色取自 CSS 變量：跟主題走（切換主題時頁面會重畫）。 */
  FX.chartTheme = function () {
    const v = (n, f) => FX.cssVar(n, f);
    const grid = v("--chart-grid", "#1f2733"), border = v("--chart-border", "#2a3442");
    return {
      layout: { background: { type: "solid", color: v("--chart-bg", "#141a22") }, textColor: v("--chart-text", "#c7d0db"), fontFamily: v("--font-mono", "monospace") },
      grid: { vertLines: { color: grid }, horzLines: { color: grid } },
      rightPriceScale: { borderColor: border },
      timeScale: { borderColor: border, timeVisible: true, secondsVisible: false, tickMarkFormatter: FX.tickFormatter },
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

  // ── 外殼：側欄、頂欄、主題、狀態燈 ───────────────────
  const NAV = [
    { group: null, items: [{ key: "overview", href: "#/", label: "總覽", icon: "overview" }] },
    { group: "行情", items: [{ key: "data", href: "#/data", label: "歷史數據", icon: "data" },
      { key: "live", href: "#/live", label: "實時接收", icon: "live" }] },
    { group: "研究", items: [
      { key: "strategies", href: "#/strategies", label: "策略庫", icon: "library" },
      { key: "inbox", href: "#/inbox", label: "收件庫", icon: "inbox" },
      { key: "gen", href: "#/gen", label: "策略生成", icon: "gen" },
      { key: "screen", href: "#/screen", label: "策略篩選", icon: "screen" },
      { key: "regime", href: "#/regime", label: "市況標記", icon: "data" }] },
    { group: "執行", items: [{ key: "runs", href: "#/runs", label: "回測列表", icon: "runs" },
      { key: "shadow", href: "#/shadow", label: "影子運行", icon: "mark" }] },
    { group: "系統", items: [{ key: "core", href: "#/core", label: "系統核心", icon: "core" },
      { key: "system", href: "#/system", label: "系統", icon: "system" }] },
  ];
  const navEls = {};
  function buildSide() {
    const side = document.getElementById("side");
    if (!side) return;
    FX.clear(side);
    side.appendChild(FX.h("a.side-brand", { href: "#/", title: "後台控制台" },
      FX.h("span.brand-mark", null, FX.icon("mark", 16)),
      FX.h("span.brand-text", null, FX.h("b", null, "外匯交易系統"), FX.h("span", null, "後台控制台"))));
    const nav = FX.h("nav");
    for (const g of NAV) {
      if (g.group) nav.appendChild(FX.h("div.nav-group", null, g.group));
      for (const it of g.items) {
        const count = FX.h("span.nav-count", { hidden: true });
        const a = FX.h("a.nav-item", { href: it.href, title: it.label, "data-nav": it.key,
          onclick: () => document.documentElement.removeAttribute("data-side-open") },
        FX.icon(it.icon), FX.h("span.nav-label", null, it.label), count);
        navEls[it.key] = { a, count };
        nav.appendChild(a);
      }
    }
    side.append(nav, FX.h("div.side-foot", null, FX.h("span", null, "本機控制台 · 模擬研究")));
  }
  FX.navCount = function (key, n, level, tip) {
    const e = navEls[key];
    if (!e) return;
    e.count.hidden = !n;
    e.count.textContent = n ? String(n) : "";
    if (tip) e.count.title = tip; else e.count.removeAttribute("title");
    e.count.className = "nav-count" + (level === "fault" || level === "run" ? " " + level : "");
  };
  const THEME_KEY = "fx.theme", SIDE_KEY = "fx.side";
  FX.theme = function () { return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark"; };
  function themeIcon() {
    const b = document.getElementById("theme-toggle");
    if (b) { FX.clear(b).appendChild(FX.icon(FX.theme() === "light" ? "moon" : "sun")); b.title = FX.theme() === "light" ? "換成深色" : "換成淺色"; }
  }
  FX.setTheme = function (t) {
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem(THEME_KEY, t); } catch (e) { /* 無痕模式 */ }
    themeIcon();
    FX.route();                                 // 圖表的配色在創建時定，重畫當前頁
  };
  function toggleSide() {
    const d = document.documentElement;
    if (window.matchMedia("(max-width: 1000px)").matches) {
      if (d.hasAttribute("data-side-open")) d.removeAttribute("data-side-open"); else d.setAttribute("data-side-open", "");
      return;
    }
    const rail = d.getAttribute("data-side") !== "rail";
    if (rail) d.setAttribute("data-side", "rail"); else d.removeAttribute("data-side");
    try { localStorage.setItem(SIDE_KEY, rail ? "rail" : "full"); } catch (e) { /* 無痕模式 */ }
  }

  /** 頁面標題：頂欄與瀏覽器分頁一起改。crumb 是上一級（可空）。 */
  FX.setTitle = function (title, crumb) {
    const el = document.getElementById("top-title");
    if (el) FX.clear(el).append(...(crumb ? [FX.h("span.crumb", null, crumb)] : []), FX.h("b", { title }, title));
    document.title = title + (crumb ? " · " + crumb : "") + " · 後台控制台";
  };

  // 頂欄狀態燈：生成與篩選隊列、質量統計。輪詢 /api/status。
  let statusTimer = null;
  let statusRequest = null;
  FX.status = null;
  function lamp(level, label, n, href, title) {
    return FX.h("a.lamp-chip", { href, title, "aria-label": title || label },
      FX.dot(level), n !== null && n !== undefined ? FX.h("span.n", null, String(n)) : null, FX.h("span.lbl", null, label));
  }
  FX.refreshStatus = function () {
    if (statusRequest) return statusRequest;
    clearTimeout(statusTimer);
    statusRequest = FX.get("/api/status").then(async (s) => {
      // A page refreshed during an active batch can still be served by the previous backend.
      const bridge = s.bridge;
      if (bridge && bridge.running && bridge.sources?.some((source) => !source.session_status)) {
        try {
          const live = await FX.get("/api/live");
          if (live.sources.length && live.sources.every((source) =>
            source.symbols.length && source.symbols.every((symbol) => symbol.market_open === false))) {
            bridge.level = "closed";
          }
        } catch (_) { /* Keep the connection status if live details are unavailable. */ }
      }
      FX.status = s;
      const box = document.getElementById("lamps");
      const g = s.gen || {};
      const kids = [];
      if (g.enabled) {
        if (g.paused) kids.push(lamp("fault", "生成暫停", null, "#/gen", "生成隊列已暫停：" + (g.pause_reason || "額度用盡")));
        if (g.running) kids.push(lamp("run", "生成中", g.running, "#/gen", `${g.running} 條生成任務在運行` + (g.queued ? `，${g.queued} 條排隊` : "")));
        else if (g.queued) kids.push(lamp("idle", "生成排隊", g.queued, "#/gen", `${g.queued} 條生成任務排隊`));
        if (g.awaiting) kids.push(lamp("warn", "等裁定", g.awaiting, "#/gen", `${g.awaiting} 個策略等你裁定（${g.awaiting_questions} 題）`));
        if (!g.paused && !g.running && !g.queued && !g.awaiting) kids.push(lamp("ok", "生成空閒", null, "#/gen", "沒有生成任務在跑"));
        FX.navCount("gen", (g.awaiting || 0) + (g.needs_you || 0), g.paused ? "fault" : "warn",
          "需要你處理的策略數（等裁定、抽查不符、實現受阻、引擎做不到、可凍結）；失敗或中斷的不算在內");
      }
      const sc = s.screen;
      const screenActive = (sc?.running || 0) + (sc?.queued || 0);
      if (sc) {
        const chip = lamp(sc.running ? "run" : sc.queued ? "warn" : "idle",
          sc.running ? "篩選中" : sc.queued ? "篩選排隊" : "篩選任務",
          screenActive || null, "#/screen?view=tasks",
          `篩選任務：${sc.running || 0} 項執行中，${sc.queued || 0} 項排隊。點開查看最近任務。`);
        chip.classList.add("screen-status-chip");
        if (screenActive) chip.classList.add("active");
        chip.addEventListener("click", () => {
          if (location.hash !== "#/screen?view=tasks") return;
          document.getElementById("screen-tasks-title")?.focus({ preventScroll: true });
          document.getElementById("screen-tasks")?.scrollIntoView({ block: "start" });
        });
        kids.push(chip);
        FX.navCount("screen", screenActive, "run");
      }
      if (s.quality && s.quality.state === "running") kids.push(lamp("run", "統計中", null, "#/data", "正在重新計算數據質量統計"));
      const b = s.bridge;
      if (b) {
        const off = (b.sources || []).filter((x) => x.state !== "online").map((x) => `${x.server || x.id}：${x.state_label}`);
        const L = {
          off: ["idle", "接收端未啟動", "MT4 接收端沒在運行（python -m fx bridge 啟動）；沒有實時數據流時這是正常狀態"],
          wait: ["idle", "等 EA", "接收端運行中，還沒有 EA 連上"],
          closed: ["idle", "市場休市", off.join("\n") || "已登記品種均在休市時段"],
          ok: ["ok", "MT4 已連上", "實時數據正常：" + (b.sources || []).map((x) => x.server || x.id).join("、")],
          warn: ["warn", "MT4 行情異常", off.join("\n") || "交易時段未收到預期行情"],
        }[b.level] || ["idle", "接收端", ""];
        kids.unshift(lamp(L[0], L[1], null, "#/live", L[2]));
        FX.navCount("live", b.level === "warn" ? 1 : 0, "fault");
      }
      if (box) FX.clear(box).append(...kids);
      statusTimer = setTimeout(FX.refreshStatus, screenActive || g.running || g.queued || (s.quality && s.quality.state === "running") ? 5000 : 20000);
      document.dispatchEvent(new CustomEvent("fx-status", { detail: s }));
    }).catch(() => {
      const box = document.getElementById("lamps");
      if (box) FX.clear(box).appendChild(lamp("fault", "連不上平台", null, location.hash || "#/", "讀不到平台狀態：平台可能已停止"));
      statusTimer = setTimeout(FX.refreshStatus, 10000);
    }).finally(() => { statusRequest = null; });
    return statusRequest;
  };

  // ── 路由 ────────────────────────────────────────────
  // 網址：#/ 總覽；#/runs 回測列表；#/run/<編號>；#/compare/<編號,…>；#/strategies[/<代號>]；
  // #/screen[/<代號>]；#/gen[/<代號>]；#/data；#/system。舊的 #/list 重定向到 #/runs。
  FX.views = {};
  let current = null;
  const NAV_OF = { "": "overview", runs: "runs", run: "runs", compare: "runs", list: "runs", strategies: "strategies",
    screen: "screen", regime: "regime", gen: "gen", inbox: "inbox", shadow: "shadow", data: "data", live: "live", system: "system", core: "core" };
  FX.route = function () {
    const hash = location.hash.replace(/^#/, "") || "/";
    const [path, qs] = hash.split("?");
    const q = new URLSearchParams(qs || "");
    const seg = path.split("/").filter(Boolean).map((x) => { try { return decodeURIComponent(x); } catch (e) { return x; } });
    if (seg[0] === "list") { location.replace("#/runs"); return; }
    const main = document.getElementById("main");
    if (current && current.destroy) { try { current.destroy(); } catch (e) { /* 忽略 */ } }
    current = null;
    FX.clear(main);
    const key = NAV_OF[seg[0] || ""];
    for (const [k, e] of Object.entries(navEls)) e.a.classList.toggle("active", k === key);
    let v;
    try {
      if (!seg.length) v = FX.views.overview(main);
      else if (seg[0] === "runs") v = FX.views.list(main, q);
      else if (seg[0] === "run" && seg[1]) v = FX.views.run(main, seg[1], q);
      else if (seg[0] === "screen") v = seg[1] ? FX.views.screen(main, seg[1]) : FX.views.screenList(main, q);
      else if (seg[0] === "regime") v = FX.views.regime(main);
      else if (seg[0] === "gen") v = seg[1] ? FX.views.gen(main, seg[1]) : FX.views.genList(main);
      else if (seg[0] === "inbox") v = FX.views.inbox(main);
      else if (seg[0] === "shadow") v = FX.views.shadow(main, seg[1]);
      else if (seg[0] === "compare") v = FX.views.compare(main, (seg[1] || "").split(",").filter(Boolean));
      else if (seg[0] === "strategies") v = seg[1] ? FX.views.strategy(main, seg[1]) : FX.views.strategies(main, q);
      else if (seg[0] === "data") v = FX.views.data(main);
      else if (seg[0] === "live") v = FX.views.live(main);
      else if (seg[0] === "core") v = FX.views.core(main);
      else if (seg[0] === "system") v = FX.views.system(main);
      else { FX.setTitle("找不到頁面"); main.appendChild(FX.empty("找不到這個頁面", "網址可能打錯了，或者頁面已經改名。", null)); return; }
    } catch (e) {
      main.appendChild(FX.errorBox("頁面出錯：" + e.message, () => FX.route()));
    }
    current = v || null;
    window.scrollTo(0, 0);
  };
  /** 「測試連線」入口：跳到系統頁並自動跑一次連線測試。 */
  FX.connectivityLink = function (label) {
    return FX.h("a.btn", { href: "#/system", onclick: () => { try { sessionStorage.setItem("fx.system.connectivity", "run"); } catch (_) { /* 忽略 */ } } }, label || "測試連線");
  };
  FX.go = function (hash) { if (location.hash === hash) FX.route(); else location.hash = hash; };

  document.addEventListener("DOMContentLoaded", () => {
    buildSide();
    const st = document.getElementById("side-toggle");
    if (st) { st.appendChild(FX.icon("side")); st.addEventListener("click", toggleSide); }
    const tt = document.getElementById("theme-toggle");
    if (tt) tt.addEventListener("click", () => FX.setTheme(FX.theme() === "light" ? "dark" : "light"));
    themeIcon();
    const sel = document.getElementById("tz");
    sel.value = FX.tz;
    sel.addEventListener("change", () => FX.setTz(sel.value));
    document.getElementById("main").addEventListener("click", () => document.documentElement.removeAttribute("data-side-open"));
    window.addEventListener("hashchange", FX.route);
    FX.route();
    FX.refreshStatus();
  });
})();
