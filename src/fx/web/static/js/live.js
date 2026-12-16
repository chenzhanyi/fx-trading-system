/* 實時數據：MT4 只讀 EA 推送的實時 M1 與點差（接收端 python -m fx bridge 寫的狀態文件 + data/live/）。
   這頁只讀。實時數據與回測用的歷史數據分開存放，小圖走 /api/live/bars，不經回測的 K 線接口。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const STATE_DOT = { online: "ok", broker_down: "warn", offline: "fault", stopped: "idle" };
  const LINK_LABEL = { online: "EA 在線", broker_down: "EA 在線 · 券商未連上",
    offline: "EA 心跳逾時", stopped: "接收端已停止" };
  const GAP_STATUS = { open: "待 EA 補發", source_empty: "MT4 本身沒有（無報價）", given_up: "多次索要未補上" };
  const heartbeatTitle = (stamp) => `最後一次心跳 ${FX.fmtTime(stamp, "sec")}`;
  const gapTitle = (gaps) => gaps.map((g) => `${FX.fmtTime(g.start)}–${FX.fmtTime(g.end)} ${g.minutes} 分鐘：${GAP_STATUS[g.status] || g.status}`).join("\n");

  const secText = (s) => (s === null || s === undefined || !Number.isFinite(+s) ? "—" : Math.abs(s) < 90 ? FX.num(s, 0) + " 秒" : FX.durationText(Math.abs(s)) + (s < 0 ? "（負）" : ""));
  /** 券商 point → 系統的「點」（config/symbols.yaml 的 pip_size）。 */
  function pips(pts, x, pip) {
    if (pts === null || pts === undefined || !x.point || !pip) return null;
    return pts * x.point / pip;
  }
  const pipText = (v) => (v === null || v === undefined ? "—" : FX.num(v, v < 10 ? 1 : 0) + " 點");

  function notRunning(v) {
    const last = v.exists ? (v.stopped_at || v.updated_at) : null;
    return h("section.panel", { style: { marginBottom: "16px" } },
      h("div.plate", null, "接收端"),
      h("div.ann", { style: { marginBottom: "12px" } }, FX.dot("idle"),
        h("div", null, h("b", null, "接收端未啟動"),
          h("span", null, last ? ["上次運行到 ", FX.timeNode(last, "sec"), `（${FX.ago(last)}）。`] : "還沒有運行過。",
            "接收端沒在跑時 EA 發來的數據會留在 MT4 那邊，啟動後按缺口補回來；這不算異常。"))),
      h("div.cmds", null, v.commands.map((c) => h("div", null, h("code", null, ".venv/bin/" + c.cmd), h("span", null, c.what)))),
      h("p.small.muted", { style: { marginBottom: 0 } }, `${v.settings.bind_active ? "目前監聽" : "下次啟動配置"}：綁定 ${v.settings.bind}:${v.settings.port}`,
        v.settings.bind_active && v.settings.bind_configured !== v.settings.bind ? `（配置值 ${v.settings.bind_configured}）` : "",
        "；品種映射 ",
        Object.entries(v.settings.symbol_map || {}).map(([a, b]) => `${a} → ${b}`).join("，") || "（空）", "。"));
  }

  function sourcePanel(s, v, tablePref) {
    const pipOf = (sym) => (v.pip || {})[sym];
    const symbols = s.symbols.map((symbol) => ({
      ...symbol, session_status: symbol.session_status || (symbol.market_open ? "open" : "closed"),
    }));
    const closed = s.session_status === "closed" || (!s.session_status && symbols.length > 0 &&
      symbols.every((symbol) => symbol.session_status === "closed"));
    const covered = s.state !== "online" && FX.feedTakenOver?.(v.market_feed, s.id, s.symbols);
    const linkLevel = closed && s.state !== "online" ? "idle" : covered ? "warn" : STATE_DOT[s.state];
    const linkLabel = covered ? "主來源停供，備援已接手" : LINK_LABEL[s.state] || s.state_label;
    const skewWarn = s.clock_skew_s !== null && Math.abs(s.clock_skew_s) > (v.config.clock_skew_warn_s || 120);
    const rd = (val, label, title, cls, attrs = {}) => h("div.readout" + (cls || ""), { ...attrs, title }, h("div.v.live-v", null, val), h("div.l", null, label));
    const rows = symbols.map((x) => ({ ...x, _pip: pipOf(x.symbol) }));
    const table = FX.sortableTable([
      { key: "symbol", label: "品種", fmt: (v2, r) => h("span.nowrap", { title: r.note || "" }, FX.dot(r.level), " ", h("b.mono", null, v2),
        r.broker_symbol && r.broker_symbol !== v2 ? h("span.muted.small", null, " " + r.broker_symbol) : null) },
      { key: "session_status", label: "交易時段", fmt: (state) =>
        h("span.badge." + (state === "open" ? "ok" : "idle"), null,
          { open: "交易時段", closed: "休市", unknown: "時段未知" }[state] || "—") },
      { key: "last_bar", label: "最後一根", get: (r) => FX.toSec(r.last_bar), fmt: (t, r) => h("span.mono.nowrap", { title: r.last_bar_backfill ? "最後一根是補發根" : "" }, FX.timeNode(t, "min")) },
      { key: "delay_now_s", label: "距今", num: true, fmt: (d, r) => h("span", { class: "nowrap" + (r.level === "warn" ? " neg" : "") }, secText(d)),
        title: "最後一根收盤到現在的秒數（接收端時鐘）" },
      { key: "today_bars", label: "今日根數", num: true, get: (r) => (r.today || {}).bars, fmt: (n, r) => h("span.nowrap", { title: `實時 ${(r.today || {}).live || 0}，補發 ${(r.today || {}).backfill || 0}` },
        FX.num(n || 0, 0), h("span.muted.small", null, ` 實時 ${FX.num((r.today || {}).live || 0, 0)}`)) , title: "今日 = 紐約 17:00 起的交易日" },
      { key: "gaps", label: "今日缺口", get: (r) => (r.today || {}).gap_open, fmt: (n, r) => {
        const t = r.today || {};
        if (!t.gaps || !t.gaps.length) return h("span.muted", null, "無");
        const exhausted = t.gaps.filter((gap) => gap.status === "given_up").length;
        return h("span.nowrap", { title: gapTitle(t.gaps),
          "data-live-gap-times": JSON.stringify(t.gaps.map((g) => ({ start: FX.toSec(g.start), end: FX.toSec(g.end), minutes: g.minutes, status: g.status }))) },
          t.gap_open ? h("span.badge.warn", null, `待補 ${t.gap_open} 處 ${t.gap_open_minutes} 分`) : null,
          t.gap_source_empty_minutes ? h("span.muted.small", null, ` 無報價 ${t.gap_source_empty_minutes} 分`) : null,
          exhausted ? h("span.badge.warn", null, `補發未完成 ${exhausted} 處`) : null);
      } },
      { key: "spread_now", label: "當前點差", num: true, get: (r) => pips(r.spread_now, r, r._pip), fmt: (p, r) => h("span", { title: r.spread_now !== undefined ? `${r.spread_now} point` : "" }, pipText(p)) },
      { key: "med", label: "今日收盤點差 中位 / 最大", num: true, get: (r) => pips((r.today || {}).spread_close_median, r, r._pip),
        fmt: (p, r) => h("span.nowrap", { title: `${(r.today || {}).spread_n || 0} 根實時根；P95 ${pipText(pips((r.today || {}).spread_close_p95, r, r._pip))}` },
          pipText(p), h("span.muted", null, " / "), pipText(pips((r.today || {}).spread_close_max, r, r._pip))) },
      { key: "digits_ea", label: "報價小數位", num: true, fmt: (d, r) => h("span.digits-cell", null,
        h("span.mono", { "aria-label": `${d ?? "未知"} 位小數` }, d ?? "—"),
        r.digits_mismatch ? h("span.digits-note", { title: `此即時來源為 ${d ?? "未知"} 位小數；與歷史回測規格分開保存。` }, `歷史 ${r.digits_cfg ?? "未知"} 位`) : null) },
      { key: "uncertain", label: "時間不確定", num: true, optional: true, get: (r) => (r.counts || {}).uncertain,
        fmt: (n, r) => n ? h("span.badge.warn", { title: (r.uncertain_last || {}).reason || "" }, FX.num(n, 0) + " 根") : h("span.muted", null, "0"),
        title: "補發根跨越了券商時差變化，換算不了 UTC：留檔在 m1_uncertain/，沒寫進正式數據" },
    ], rows, { tableClass: "small", focusScope: "live:" + s.id, sortKey: tablePref.sortKey, asc: tablePref.asc,
      onSort: ({ sortKey, asc }) => { tablePref.sortKey = sortKey; tablePref.asc = asc; } });

    const off = s.offset || {};
    const segs = (off.segments || []).slice(-6).reverse();
    const rj = s.rejects || { count: 0, recent: [] };
    return h("section.panel.live-source-panel", { "data-source-id": s.id, style: { marginBottom: "16px" } },
      h("div.plate", null, `來源 · ${s.server || s.id}${s.instance ? ` · ${s.instance}` : ""}`,
        closed ? h("span.badge.idle", null, "休市") : null,
        h("span.badge." + (linkLevel || "idle"), { style: { letterSpacing: 0 } }, FX.dot(linkLevel), linkLabel)),
      h("div.readouts", { style: { marginBottom: "12px" } },
        rd(s.age_s === null ? "—" : secText(s.age_s), "最後聯繫", heartbeatTitle(s.last_heartbeat), "", { "data-live-heartbeat": FX.toSec(s.last_heartbeat) ?? "" }),
        rd(off.label || "未知", "券商時差", "券商服務器時間 − UTC；按實時根逐根量出"),
        rd(secText(s.clock_skew_s), "EA 時鐘偏差", "EA 電腦的 GMT − 本機時鐘；只影響延遲數字，不影響 K 線時間", skewWarn ? ".warn-v" : ""),
        rd(`${FX.num(s.queue || 0, 0)} / ${FX.num(s.dropped || 0, 0)}`, "排隊 / 溢出", "EA 那邊還沒發出去的實時點差記錄；溢出的根之後按補發根補上（沒有分鐘內點差）"),
        rd(FX.num(rj.count || 0, 0), "拒收包數", "格式或時間不合格、整包拒收的次數")),
      h("div.small.muted", { style: { marginBottom: "6px" } }, `${s.company || ""} · EA ${s.ea || "—"} · 來源標識 `, h("span.mono", null, s.id),
        " · 首次連上 ", FX.timeNode(s.first_seen)),
      table,
      h("div.grid-2", { style: { marginTop: "12px" } },
        h("div", null, h("h4", { style: { marginTop: 0 } }, "時差歷史"),
          segs.length ? h("ul.feed", null, segs.map((g) => h("li", null, h("span.t.mono", null, fmtOff(g.off)),
            h("span.w", null, FX.timeNode(g.from), " → ", FX.timeNode(g.to))))) : h("p.small.muted", null, "還沒有實時根，時差未知。"),
          off.pending ? h("p.small", null, h("span.badge.warn", null, "觀測到新時差 " + fmtOff(off.pending.off)), ` 已 ${off.pending.n} 根，連續 3 根才確認`) : null,
          h("p.small.muted", null, "券商在夏令時會換時差。補發的歷史根只知道服務器時間：跨越時差變化、換算不了的不寫進正式數據。")),
        h("div", null, h("h4", { style: { marginTop: 0 } }, "最近拒收"),
          rj.recent && rj.recent.length ? h("ul.feed", null, rj.recent.slice(0, 6).map((r) => h("li", null, h("span.t", { title: r.reason }, r.reason),
            h("span.w", null, FX.ago(r.at))))) : h("p.small.muted", null, "沒有。"))));
  }
  // 拒收明細（控制台計劃 P1-6）：辨認不出來源的拒收只記在接收端總數，這裡按原因分組列出
  const REJECT_HINT = { "請求體不完整": "多半是轉接隧道中斷時的半截請求；認不出來源，所以不記在各來源的「最近拒收」" };
  function rejectSummary(rj, ownerId = "receiver") {
    const recent = rj.recent || [];
    if (!rj.count) return null;
    const groups = new Map();
    for (const r of recent) {
      const g = groups.get(r.reason) || { n: 0, last: r.at, paths: new Set() };
      g.n += 1; g.paths.add((r.path || "").replace("/bridge/v1/", ""));
      groups.set(r.reason, g);
    }
    return h("details", { "data-refresh-key": `live-reject-summary:${ownerId}` }, h("summary.small.muted", null, `拒收明細（累計 ${rj.count} 包；下列為最近 ${recent.length} 包）`),
      h("ul.feed", null, [...groups.entries()].map(([reason, g]) => h("li", null,
        h("span.t", null, `${reason} × ${g.n}`),
          h("span.w", null, FX.timeNode(g.last, "min", "最近 "), `；${[...g.paths].filter(Boolean).join("、")}`),
        REJECT_HINT[reason] ? h("div.small.muted", null, REJECT_HINT[reason]) : null))));
  }
  function fmtOff(off) {
    if (off === null || off === undefined) return "未知";
    const s = off >= 0 ? "+" : "−", m = Math.abs(off) / 60;
    return `UTC${s}${Math.floor(m / 60)}` + (m % 60 ? ":" + String(m % 60).padStart(2, "0") : "");
  }

  FX.views.live = function (main) {
    FX.setTitle("實時數據");
    const sub = h("div.sub", null, "MT4 只讀 EA 推送的實時 M1 與點差。各來源分開監看與保存；本頁不會自動切換主備來源。實時資料另行保存，不會進回測用的歷史 K 線。 ",
      FX.connectivityLink("測試工作站與接收端連線"));
    const statusBox = h("div", null, FX.loading());
    const statusFailure = h("div.live-status-failure");
    const chartPanel = h("section.panel", { hidden: true });
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "實時數據"), sub)), statusFailure, statusBox, chartPanel);
    let timer = null, dead = false, chart = null, candles = null, spreadSeries = null, sel = null, chartTimer = null;
    let statusSeq = 0, barsSeq = 0, lastStatus = null, statusObservedAt = null, barsObservedAt = null, barsKey = "", barsHaveChart = false, statusFailed = false;
    const sourceTablePrefs = Object.create(null);
    const pickBox = h("div.seg-btns"), chartNote = h("span.small.muted", { role: "status", "aria-live": "polite" }), chartHost = h("div.live-chart");
    chartPanel.append(h("div.plate", null, "最近 2 小時（買價 M1，到最後一根為止）"), h("div.toolbar", { style: { marginBottom: "8px" } }, pickBox, h("span.grow"), chartNote), chartHost,
      h("p.small.muted", { style: { marginBottom: 0 } }, "灰色的是補發根（沒有分鐘內點差）；下方柱子是每根的收盤點差（point）。實時數據不是回測數據，只在這頁畫。"));

    function render(v) {
      const refreshed = h("div");
      if (v.market_feed && FX.marketFeed) refreshed.appendChild(FX.marketFeed(v.market_feed));
      statusBox.querySelectorAll(".live-source-panel").forEach((panel) => {
        const pref = sourceTablePrefs[panel.dataset.sourceId];
        pref.scrollLeft = panel.querySelector(".table-wrap").scrollLeft;
      });
      if (!v.running) { refreshed.appendChild(notRunning(v)); chartPanel.hidden = !v.sources.length; }
      else {
        const rj = v.rejects || {};
        refreshed.appendChild(h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, "接收端"),
          h("div.toolbar", null, FX.dot("ok"), h("b", null, "運行中"), h("span.mono", null, v.listen || ""),
            h("span.muted.small", null, FX.timeNode(v.started_at, "sec", "啟動於 "), `；拒收累計 ${rj.count || 0} 包`),
            Object.keys(v.unmapped || {}).length ? h("span.badge.warn", { title: "在 config/settings.yaml 的 bridge.symbol_map 加上" }, "未映射品種：" + Object.keys(v.unmapped).join("、")) : null),
          rejectSummary(rj, "receiver"),
          v.sources.length ? null : h("p.muted", { style: { marginBottom: 0 } }, "接收端在等 EA 連上。EA 裝好後會先發一個 hello，再補發歷史、按分鐘推送。")));
        chartPanel.hidden = !v.sources.length;
      }
      for (const s of v.sources) {
        const pref = sourceTablePrefs[s.id] || (sourceTablePrefs[s.id] = { sortKey: null, asc: true, scrollLeft: 0 });
        const panel = sourcePanel(s, v, pref);
        refreshed.appendChild(panel);
      }
      // 圖表選擇：只在選項變了時重建按鈕
      const opts = [];
      for (const s of v.sources) for (const x of s.symbols) opts.push({ source: s.id, symbol: x.symbol, label: `${x.symbol}` + (v.sources.length > 1 ? ` · ${s.server || s.id}` : "") });
      const key = opts.map((o) => o.source + "/" + o.symbol).join(",");
      if (pickBox.dataset.key !== key) {
        const previousSelection = sel && `${sel.source}/${sel.symbol}`;
        pickBox.dataset.key = key;
        if (!sel || !opts.some((o) => o.source === sel.source && o.symbol === sel.symbol)) sel = opts[0] || null;
        FX.fill(pickBox, opts.map((o) => h("button" + (sel && o.source === sel.source && o.symbol === sel.symbol ? ".on" : ""), {
          type: "button", onclick: (e) => {
            const previousSelection = sel && `${sel.source}/${sel.symbol}`;
            sel = o;
            pickBox.querySelectorAll("button").forEach((button) => button.classList.toggle("on", button === e.currentTarget));
            if (previousSelection !== `${sel.source}/${sel.symbol}`) loadBars(true);
          } }, o.label)));
        if (sel && previousSelection !== `${sel.source}/${sel.symbol}`) loadBars(true);
        if (!sel) {
          barsSeq += 1; barsKey = ""; barsObservedAt = null; barsHaveChart = false; clearTimeout(chartTimer); chartTimer = null;
          if (candles) candles.setData([]); if (spreadSeries) spreadSeries.setData([]);
          chartNote.textContent = "目前沒有可選的即時來源。";
        }
      }
      FX.refreshDetails(statusBox, ...refreshed.childNodes);
      statusBox.querySelectorAll(".live-source-panel").forEach((panel) => {
        const pref = sourceTablePrefs[panel.dataset.sourceId];
        panel.querySelector(".table-wrap").scrollLeft = pref.scrollLeft;
      });
    }
    function ensureChart() {
      if (chart) return;
      const o = FX.chartTheme();
      o.height = 280;
      chart = LightweightCharts.createChart(chartHost, o);
      candles = chart.addCandlestickSeries({ upColor: FX.cssVar("--pos"), downColor: FX.cssVar("--neg"), borderVisible: false,
        wickUpColor: FX.cssVar("--pos"), wickDownColor: FX.cssVar("--neg") });
      spreadSeries = chart.addHistogramSeries({ priceScaleId: "spread", color: FX.cssVar("--idle"), priceFormat: { type: "volume" } });
      chart.priceScale("spread").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
      candles.priceScale().applyOptions({ scaleMargins: { top: 0.06, bottom: 0.22 } });
    }
    function loadBars(fit) {
      if (!sel || dead) return;
      const my = sel, keyNow = `${my.source}/${my.symbol}`, request = ++barsSeq;
      if (barsKey && barsKey !== keyNow) {
        if (candles) candles.setData([]);
        if (spreadSeries) spreadSeries.setData([]);
        barsObservedAt = null; barsHaveChart = false;
      }
      barsKey = keyNow;
      clearTimeout(chartTimer);
      if (fit || !barsObservedAt) chartNote.textContent = `正在讀取 ${my.symbol}（${my.source}）…`;
      FX.get(`/api/live/bars?source=${encodeURIComponent(my.source)}&symbol=${encodeURIComponent(my.symbol)}&minutes=120`).then((d) => {
        if (dead || request !== barsSeq || !sel || keyNow !== `${sel.source}/${sel.symbol}`) return;
        ensureChart();
        candles.applyOptions({ priceFormat: { type: "price", precision: d.digits, minMove: Math.pow(10, -d.digits) } });
        const muted = FX.cssVar("--faint");
        candles.setData(d.bars.map((b) => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close,
          ...(b.backfill ? { color: muted, wickColor: muted } : {}) })));
        spreadSeries.setData(d.bars.filter((b) => b.spread !== null).map((b) => ({ time: b.time, value: b.spread })));
        if (fit) chart.timeScale().fitContent();
        barsObservedAt = new Date();
        barsHaveChart = d.bars.length > 0;
        FX.fill(chartNote, d.bars.length ? `${d.bars.length} 根，最後 ` : "找不到可繪製的 K 線（最多往回查 3 天）；", d.bars.length ? FX.timeNode(d.bars[d.bars.length - 1].time) : null,
          d.bars.length ? h("span.live-tz-label", null, `（${FX.tzLabel()}）`) : "", "讀取於 ", FX.timeNode(barsObservedAt, "sec"),
          h("span.live-source-state", null, " · " + sourceAvailability()));
        scheduleBars(keyNow);
      }).catch((e) => {
        if (dead || request !== barsSeq) return;
        FX.fill(chartNote, `讀取 ${my.symbol} 失敗：${e.message}`,
          barsObservedAt && barsHaveChart ? ["；圖表保留 ", FX.timeNode(barsObservedAt, "sec"), ` 的 ${my.symbol} 資料`] : "；尚無可顯示的資料");
        scheduleBars(keyNow);
      });
    }
    function scheduleBars(keyNow) {
      if (dead || barsKey !== keyNow) return;
      clearTimeout(chartTimer);
      chartTimer = setTimeout(() => { if (!dead && barsKey === keyNow) loadBars(false); }, 30000);
    }
    function sourceAvailability() {
      if (!lastStatus) return "來源狀態尚未讀取";
      const retained = barsHaveChart ? "；圖表顯示已保存資料" : "";
      if (statusFailed) return "來源狀態未確認" + retained;
      if (!lastStatus.running) return "接收端已停止" + retained;
      const source = (lastStatus.sources || []).find((item) => item.id === sel?.source);
      if (!source) return "來源已從接收端狀態移除" + retained;
      if (source.state === "offline") return "EA 心跳逾時" + retained;
      if (source.state === "stopped") return "接收端已停止" + retained;
      if (source.state === "broker_down") return "EA 在線 · 券商未連上" + retained;
      return "來源在線";
    }
    function updateChartSourceState() {
      const node = chartNote.querySelector(".live-source-state");
      if (node) node.textContent = " · " + sourceAvailability();
    }
    function load() {
      const request = ++statusSeq;
      FX.get("/api/live").then((v) => {
        if (dead || request !== statusSeq) return;
        lastStatus = v; statusObservedAt = new Date(); statusFailed = false; FX.clear(statusFailure); render(v); updateChartSourceState();
      }).catch((e) => {
        if (dead || request !== statusSeq) return;
        if (!lastStatus) FX.clear(statusBox).appendChild(FX.errorBox(e.message, load));
        else {
          statusFailed = true;
          FX.sourceFailure(statusFailure, statusObservedAt, "實時狀態", e);
          updateChartSourceState();
        }
      }).finally(() => { if (!dead && request === statusSeq) { clearTimeout(timer); timer = setTimeout(load, 5000); } });
    }
    load();
    const onTz = () => {
      const label = chartNote.querySelector(".live-tz-label");
      if (label) label.textContent = `（${FX.tzLabel()}）`;
      for (const node of statusBox.querySelectorAll("[data-live-heartbeat]")) {
        const stamp = node.getAttribute("data-live-heartbeat");
        node.setAttribute("title", heartbeatTitle(stamp === "" ? null : Number(stamp)));
      }
      for (const node of statusBox.querySelectorAll("[data-live-gap-times]")) {
        const gaps = JSON.parse(node.getAttribute("data-live-gap-times") || "[]");
        node.setAttribute("title", gapTitle(gaps));
      }
      if (chart) chart.applyOptions({ localization: FX.chartLocalization(), timeScale: { tickMarkFormatter: FX.tickFormatter } });
    };
    document.addEventListener("fx-tz", onTz);
    return { destroy() { dead = true; statusSeq += 1; barsSeq += 1; clearTimeout(timer); clearTimeout(chartTimer); document.removeEventListener("fx-tz", onTz); if (chart) chart.remove(); } };
  };

  /** 總覽的實時數據卡。 */
  FX.livePanel = function (lv) {
    if (!lv.running) {
      return h("div", null, h("div.toolbar", null, FX.dot("idle"), h("b", null, "接收端未啟動"),
        h("span.muted.small", null, "沒有 MT4 數據流時這是正常狀態。")), h("div.cmds", { style: { marginTop: "8px" } },
        h("div", null, h("code", null, ".venv/bin/" + lv.start_cmd), h("span", null, "啟動接收端"))));
    }
    if (!lv.sources.length) return h("div.toolbar", null, FX.dot("idle"), h("b", null, "接收端運行中"), h("span.muted.small", null, "等 EA 連上。"));
    const symLine = (x) => {
      const t = x.today || {};
      return h("span", { title: x.note || "" }, FX.dot(x.level), " ", h("b", null, x.symbol),
        x.session_status === "closed" ? " · 休市" : "",
        ` 最後一根 ${FX.fmtTime(x.last_bar)} · 今日 ${FX.num(t.bars || 0, 0)} 根` + (t.gap_open ? ` · 待補缺口 ${t.gap_open}` : ""));
    };
    const row = (s) => h("div.datarow", null,
      h("div.sym", { title: s.server }, FX.dot(s.session_status === "closed" ? "idle" :
        s.state !== "online" && FX.feedTakenOver?.(lv.market_feed, s.id, s.symbols) ? "warn" : STATE_DOT[s.state]), " ",
        h("span.small", null, s.session_status === "closed" ? "休市 · " : "", LINK_LABEL[s.state] || s.state_label)),
      h("div", null,
        h("div.small.muted", null, `${s.server || s.id} · 時差 ${s.offset || "未知"} · 最後聯繫 ${s.age_s === null ? "—" : secText(s.age_s) + "前"}`),
        h("div.seg-nums", null, s.symbols.map(symLine))));
    return h("div", null, lv.sources.map(row));
  };
})();
