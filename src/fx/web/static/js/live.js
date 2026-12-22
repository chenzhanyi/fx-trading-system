/* 實時數據：MT4 只讀 EA 推送的實時 M1 與點差（接收端 python -m fx bridge 寫的狀態文件 + data/live/）。
   首屏只顯示結論、異常原因與品種摘要；接收端／來源工程明細與 2 小時走勢圖預設收合並按需載入。 */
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

  const isSymbolClosed = (x) => x.session_status ? x.session_status === "closed" : x.market_open === false;
  const deviceName = (s) => FX.sourceLabel?.(s) || s.workstation || s.id || "未知來源";
  const hasQuote = ({ sym }) => Boolean(sym.last_bar || sym.bid_now > 0 || sym.spread_now > 0);

  function isSourceClosed(s) {
    const syms = s.symbols || [];
    return s.session_status === "closed" || (!s.session_status && syms.length > 0 && syms.every(isSymbolClosed));
  }

  function selectedLiveView(v) {
    const items = v.collection?.symbols;
    if (!Array.isArray(items)) return v;
    const active = items.filter((item) => item.enabled);
    const selected = new Set(active.map((item) => item.symbol));
    const disabled = items.filter((item) => !item.enabled);
    const disabledSymbols = new Set(disabled.map((item) => item.symbol));
    const disabledNames = new Set(disabled.flatMap((item) => [item.symbol, item.broker_symbol]));
    for (const map of [v.settings?.symbol_map, v.config?.symbol_map]) {
      for (const [alias, sym] of Object.entries(map || {})) {
        if (disabledSymbols.has(sym)) disabledNames.add(alias);
      }
    }
    // A disabled catalog entry may reuse an active entry's broker name.
    for (const item of active) {
      disabledNames.delete(item.symbol);
      disabledNames.delete(item.broker_symbol);
    }
    for (const [alias, sym] of Object.entries(v.collection.active_symbol_map || {})) {
      if (selected.has(sym)) disabledNames.delete(alias);
    }
    const sources = (v.sources || []).map((s) => {
      if (!Array.isArray(s.symbols)) return s;
      const symbols = s.symbols.filter((x) => selected.has(x.symbol));
      // The source's original session may include a symbol just removed in the console.
      return symbols.length === s.symbols.length ? s : { ...s, symbols, session_status: null };
    });
    const feed = v.market_feed;
    return { ...v, sources,
      market_feed: feed && { ...feed, routes: (feed.routes || []).filter((r) => selected.has(r.symbol)) },
      unmapped: Object.fromEntries(Object.entries(v.unmapped || {}).filter(([name]) => !disabledNames.has(name))) };
  }

  // 工作站回報包含小數秒，先取整會把超出時差或逾時上限的回報當成有效。
  const reportSeconds = (value) => typeof value === "string" ? Date.parse(value) / 1000 : value;

  function unconfirmedReason(v, s) {
    if (s.state !== "online") return LINK_LABEL[s.state] || "連線待確認";
    if (s.symbols_legacy || !Array.isArray(s.symbols)) return "尚無品種回報";
    if (Object.hasOwn(s, "symbols_reported_at")) {
      const at = reportSeconds(s.symbols_reported_at);
      if (!Number.isFinite(at)) return "尚無品種回報";
      const now = reportSeconds(v.now);
      const age = (Number.isFinite(now) ? now : Date.now() / 1000) - at;
      const maxAhead = v.config?.received_at_max_ahead_s ?? 5;
      if (age < -maxAhead || age > (v.config?.stale_after_s || 30)) return "品種回報已過期";
    }
    return null;
  }

  function collectionCoverage(v, stale) {
    const sources = v.sources || [], items = v.collection?.symbols;
    const managed = Array.isArray(items);
    const names = managed ? items.filter((item) => item.enabled).map((item) => item.symbol) :
      [...new Set(sources.flatMap((s) => (s.symbols || []).map((x) => x.symbol)))];
    const bySymbol = new Map(names.map((sym) => [sym, { reports: [], pending: [] }]));
    const unknown = new Map();
    const unavailable = !v.running ? "接收端未啟動" : stale ? "狀態讀取失敗" : !sources.length ? "等待 EA 連線" : null;
    for (const s of sources) {
      if (managed) {
        if (unavailable) continue;
        const reason = unconfirmedReason(v, s);
        if (reason) {
          // 舊伺服器來源保留在診斷，首頁依已登記的設備、終端與失聯原因合併。
          const key = JSON.stringify([s.workstation || s.display_workstation || s.id, s.instance, reason]);
          unknown.set(key, `${deviceName(s)}（${reason}）`);
          continue;
        }
      }
      for (const [sym, status] of bySymbol) {
        const row = (s.symbols || []).find((x) => x.symbol === sym);
        if (row) status.reports.push({ source: s, sym: row, closed: isSourceClosed(s) || isSymbolClosed(row) });
        else if (managed) status.pending.push(deviceName(s));
      }
    }
    return { bySymbol, unknown: managed ? unavailable || [...unknown.values()].join("、") : "",
      hasPending: [...bySymbol.values()].some((status) => status.pending.length) };
  }

  function routeHasIssue(feed) {
    if (!feed) return false;
    return Boolean(feed.partial) || (feed.routes || []).some((r) => !["primary", "closed"].includes(r.state));
  }

  function liveConclusion(v, coverage, stale) {
    const sources = v.sources || [];
    const routes = v.market_feed?.routes || [];
    if (!v.running) return ["idle", "接收端未啟動", "沒有實時數據流時屬正常狀態，無需操作。"];
    if (stale) return ["idle", "採集待確認", "暫時讀不到工作站的最新狀態。"];
    if (!sources.length && !routes.length) return ["idle", "等待 EA 連線", "接收端已運行，尚未收到 MT4 心跳。"];
    const allClosed = (sources.length > 0 && sources.every(isSourceClosed)) &&
      (!routes.length || routes.every((r) => r.state === "closed"));
    const uncoveredOffline = sources.some((s) => s.state === "offline" && !isSourceClosed(s) &&
      !FX.feedTakenOver?.(v.market_feed, s.id, s.symbols));
    if (uncoveredOffline || routes.some((r) => ["stale", "conflict"].includes(r.state))) {
      return ["fault", "行情異常", "來源心跳逾時或紀錄不一致，請檢視下方原因或測試連線。"];
    }
    const uncoveredBrokerDown = sources.some((s) => s.state === "broker_down" && !isSourceClosed(s) &&
      !FX.feedTakenOver?.(v.market_feed, s.id, s.symbols));
    if (uncoveredBrokerDown) return ["warn", "券商未連上", "EA 在線但無法連上券商伺服器，請確認工作站 MT4 登入狀態。"];
    if (routes.some((r) => r.state === "backup")) {
      return ["warn", "備援接手", "主來源暫停供應，目前由備援來源維持報價，下方已標明原因與起點。"];
    }
    const hasOpenGap = [...coverage.bySymbol.values()].some((status) => status.reports.some(({ sym: x }) => {
      const t = x.today || {};
      return t.gap_open || (t.gaps || []).some((g) => g.status === "given_up");
    }));
    if (hasOpenGap) return ["warn", "有待補缺口", "連線正常，系統會自動向 EA 補齊缺漏分鐘。"];
    if (Object.keys(v.unmapped || {}).length) return ["warn", "有未映射品種", "收到設定表以外的品種，可展開進階診斷查看。"];
    if (coverage.hasPending) return ["warn", "採集品種待同步",
      (allClosed ? "目前休市。" : "") + "工作站 EA 會在心跳時同步下方標示的品種。"];
    if (coverage.unknown) return ["idle", "採集待確認", (allClosed ? "目前休市。" : "") + coverage.unknown];
    if (v.market_feed?.partial || routes.some((r) => r.state === "unknown")) {
      return ["idle", "待確認", "部分行情來源紀錄暫時讀不到。"];
    }
    if (allClosed) return ["idle", "市場休市", "目前在休市時段，無需操作。"];
    if ([...coverage.bySymbol.values()].some(({ reports }) => reports.some((r) => !r.closed) && !reports.some(hasQuote))) {
      return ["idle", "等待報價", "工作站已回報採集清單，部分品種尚無報價。"];
    }
    return ["ok", "正常", "實時報價與點差接收正常，無需操作。"];
  }

  function liveSummaryCard(v, coverage, stale) {
    const [tone, label, advice] = liveConclusion(v, coverage, stale);
    const pipOf = (sym) => (v.pip || {})[sym];
    const routes = v.market_feed?.routes || [];
    const summaryRows = [];
    for (const sym of [...coverage.bySymbol.keys()].sort()) {
      const { reports, pending } = coverage.bySymbol.get(sym);
      const pendingNames = pending.join("、");
      if (!reports.length) {
        summaryRows.push(h("div.live-summary-row.live-summary-pending", { role: "row" },
          h("div.live-summary-cell", { role: "rowheader" }, FX.dot(pending.length ? "warn" : "idle"), h("b.mono", null, sym)),
          h("div.live-summary-cell", { role: "cell" }, h("span.muted", null, pending.length
            ? `待確認 · 等待工作站同步（${pendingNames}）` : "採集待確認")),
          h("div.live-summary-cell", { role: "cell" }, h("span.muted", null, "—")),
          h("div.live-summary-cell", { role: "cell" }, h("span.muted", null, "—"))));
        continue;
      }
      const route = routes.find((r) => r.symbol === sym);
      const picked = (route?.current_source && reports.find((i) => i.source.id === route.current_source)) ||
        reports.find((i) => i.source.state === "online") || reports[0];
      const { source, sym: x, closed } = picked;
      const onBackup = route?.state === "backup" && route.current_source === source.id;
      const t = x.today || {};
      const exhausted = (t.gaps || []).filter((g) => g.status === "given_up").length;
      const dotTone = closed ? "idle" : onBackup ? "warn" :
        source.state === "online" && !hasQuote(picked) ? "idle" : (STATE_DOT[source.state] || "idle");
      const feedNode = closed ? (pending.length ? `${deviceName(source)} · 休市` : "休市") :
        source.state === "online"
          ? deviceName(source) + (hasQuote(picked) ? "" : " · 等待報價")
          : (LINK_LABEL[source.state] || source.state_label || "待確認");
      const gapAttrs = (t.gaps || []).length ? {
        title: gapTitle(t.gaps),
        "data-live-gap-times": JSON.stringify(t.gaps.map((g) => ({ start: FX.toSec(g.start), end: FX.toSec(g.end), minutes: g.minutes, status: g.status }))),
      } : {};
      const gapNode = t.gap_open
        ? h("span.badge.warn", gapAttrs, `待補 ${t.gap_open} 處`)
        : exhausted
          ? h("span.badge.warn", gapAttrs, `未補齊 ${exhausted} 處`)
          : h("span.muted", null, t.gap_open === 0 || Array.isArray(t.gaps) ? "無缺口" : "待確認");
      summaryRows.push(h("div.live-summary-row", { role: "row" },
        h("div.live-summary-cell", { role: "rowheader" }, FX.dot(pending.length ? "warn" : dotTone), h("b.mono", null, sym)),
        h("div.live-summary-cell", { role: "cell" }, feedNode,
          onBackup ? h("span.badge.warn", null, "備援") : null,
          pending.length ? h("span.small", null, `${pendingNames}待同步`) : null),
        h("div.live-summary-cell", { role: "cell" },
          h("span", { title: x.spread_now !== undefined ? `${x.spread_now} point` : "" }, pipText(pips(x.spread_now, x, pipOf(sym))))),
        h("div.live-summary-cell", { role: "cell" }, gapNode)));
    }
    return h("section.panel.live-health", { "aria-label": "實時數據總覽" },
      h("div.live-result", { role: "status" },
        h("span.badge." + tone, null, FX.dot(tone), label),
        h("span.live-advice", null, advice,
          coverage.unknown && (tone === "warn" || tone === "fault")
            ? ` ${coverage.unknown}的採集狀態待確認。` : null),
        h("span.live-zone", null, FX.tzLabel())),
      summaryRows.length ? h("div.live-summary-list", { role: "table", "aria-label": "實時品種摘要" },
        h("div.live-summary-row.live-summary-head", { role: "row" },
          ["品種", "來源與採集狀態", "當前點差", "今日缺口"].map((c) => h("span", { role: "columnheader" }, c))),
        summaryRows) : null);
  }

  function notRunning(v) {
    const last = v.exists ? (v.stopped_at || v.updated_at) : null;
    return h("section.panel", { style: { marginBottom: "16px" } },
      h("div.plate", null, "接收端"),
      h("div.ann", { style: { marginBottom: "12px" } }, FX.dot("idle"),
        h("div", null, h("b", null, "接收端未啟動"),
          h("span", null, last ? ["上次運行到 ", FX.timeNode(last, "sec"), `（${FX.ago(last)}）。`] : "還沒有運行過。",
            "接收端沒在跑時 EA 發來的數據會留在 MT4 那邊，啟動後按缺口補回來；這不算異常。"))),
      h("div.cmds", null, (v.commands || []).map((c) => h("div", null, h("code", null, ".venv/bin/" + c.cmd), h("span", null, c.what)))),
      h("p.small.muted", { style: { marginBottom: 0 } }, `${v.settings?.bind_active ? "目前監聽" : "下次啟動配置"}：綁定 ${v.settings?.bind || "127.0.0.1"}:${v.settings?.port ?? ""}`,
        v.settings?.bind_active && v.settings?.bind_configured !== v.settings?.bind ? `（配置值 ${v.settings.bind_configured}）` : "",
        "；品種映射 ",
        Object.entries(v.settings?.symbol_map || {}).map(([a, b]) => `${a} → ${b}`).join("，") || "（空）", "。"));
  }

  function sourcePanel(s, v, tablePref) {
    const pipOf = (sym) => (v.pip || {})[sym];
    const symbols = (s.symbols || []).map((symbol) => ({
      ...symbol, session_status: symbol.session_status || (symbol.market_open === true ? "open" : isSymbolClosed(symbol) ? "closed" : "unknown"),
    }));
    const reportReason = v.running ? unconfirmedReason(v, s) : "接收端未啟動";
    const closed = isSourceClosed(s);
    const covered = s.state !== "online" && FX.feedTakenOver?.(v.market_feed, s.id, s.symbols);
    const linkLevel = closed && s.state !== "online" ? "idle" : covered ? "warn" : STATE_DOT[s.state];
    const linkLabel = covered ? "主來源停供，備援已接手" : LINK_LABEL[s.state] || s.state_label;
    const skewWarn = s.clock_skew_s !== null && s.clock_skew_s !== undefined && Math.abs(s.clock_skew_s) > ((v.config || {}).clock_skew_warn_s || 120);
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
    const wsName = FX.workstationLabel?.(s.workstation || s.id) || s.workstation;
    const plateTitle = wsName
      ? `來源 · ${wsName}${s.server ? ` · ${s.server}` : ""}${s.instance ? ` · ${s.instance}` : ""}`
      : `來源 · ${s.server || s.id}${s.instance ? ` · ${s.instance}` : ""}`;
    const switches = s.server_switches || [];
    return h("section.panel.live-source-panel", { "data-source-id": s.id, style: { marginBottom: "16px" } },
      h("div.plate", { style: { flexWrap: "wrap" } }, plateTitle,
        closed ? h("span.badge.idle", null, "休市") : null,
        h("span.badge." + (linkLevel || "idle"), { style: { letterSpacing: 0 } }, FX.dot(linkLevel), linkLabel)),
      h("div.readouts", { style: { marginBottom: "12px" } },
        rd(s.age_s === null || s.age_s === undefined ? "—" : secText(s.age_s), "最後聯繫", heartbeatTitle(s.last_heartbeat), "", { "data-live-heartbeat": FX.toSec(s.last_heartbeat) ?? "" }),
        rd(off.label || "未知", "券商時差", "券商服務器時間 − UTC；按實時根逐根量出"),
        rd(secText(s.clock_skew_s), "EA 時鐘偏差", "EA 電腦的 GMT − 本機時鐘；只影響延遲數字，不影響 K 線時間", skewWarn ? ".warn-v" : ""),
        rd(`${FX.num(s.queue || 0, 0)} / ${FX.num(s.dropped || 0, 0)}`, "排隊 / 溢出", "EA 那邊還沒發出去的實時點差記錄；溢出的根之後按補發根補上（沒有分鐘內點差）"),
        rd(FX.num(rj.count || 0, 0), "拒收包數", "格式或時間不合格、整包拒收的次數")),
      h("div.small.muted", { style: { marginBottom: "6px" } }, `${s.company || ""} · EA ${s.ea || "—"} · 來源標識 `, h("span.mono", null, s.id),
        " · 首次連上 ", FX.timeNode(s.first_seen)),
      switches.length ? h("div.small.muted", { style: { marginBottom: "6px" } },
        `最近切換券商伺服器：${switches[0].from_server || "—"} → ${switches[0].to_server || "—"}（`,
        FX.timeNode(switches[0].at, "min"), switches.length > 1 ? `，共 ${switches.length} 次` : "", "）") : null,
      reportReason && rows.length ? h("p.small.muted", null, `採集待確認（${reportReason}）。下表顯示已保存的品種資料。`) : null,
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
    const sub = h("div.sub", null, "MT4 實時報價與點差監控，供排障查核；不影響回測用歷史 K 線。 ",
      FX.connectivityLink("測試工作站與接收端連線"));
    const statusBox = h("div", null, FX.loading());
    const statusFailure = h("div.live-status-failure");
    const pickBox = h("div.seg-btns", { style: { maxWidth: "100%" } });
    const chartNote = h("span.small.muted", { role: "status", "aria-live": "polite" }), chartHost = h("div.live-chart");
    const chartPanel = h("section.panel", null,
      h("div.plate", null, "最近 2 小時（買價 M1，到最後一根為止）"),
      h("div.toolbar", { style: { marginBottom: "8px" } }, pickBox, h("span.grow"), chartNote),
      chartHost,
      h("p.small.muted", { style: { marginBottom: 0 } }, "下方柱狀圖為收盤點差（point）。底部灰色標記代表補發，沒有分鐘內點差。回測與調參只用正式資料。"));
    const chartDetails = h("details.live-details.live-chart-details", { hidden: true, "data-refresh-key": "live-chart" },
      h("summary", null, "展開最近 2 小時即時走勢與點差圖"),
      chartPanel);
    main.append(h("div.live-page", { style: { overflowWrap: "anywhere" } },
      h("div.page-head", null, h("div", null, h("h2", null, "實時數據"), sub)),
      statusFailure, statusBox, chartDetails));

    let dead = false, chart = null, candles = null, markBackfill, spreadSeries = null, sel = null, chartTimer = null;
    let statusSeq = 0, barsSeq = 0, lastStatus = null, statusObservedAt = null, barsObservedAt = null, barsKey = "", barsHaveChart = false, statusFailed = false;
    const sourceTablePrefs = Object.create(null);
    const collectionBusy = new Set();
    const draftBrokerSymbols = new Map();
    const brokerInputs = new Map();
    let collectionFeedback = null;

    function stopChartTimer() {
      clearTimeout(chartTimer);
      chartTimer = null;
    }

    async function toggleCollectionSymbol(item) {
      const sym = item.symbol;
      const nextEnabled = !item.enabled;
      const enabledNow = (lastStatus?.collection?.symbols || []).filter((x) => x.enabled).length;
      if (dead || collectionBusy.has(sym) || (!nextEnabled && enabledNow <= 1)) return;
      collectionBusy.add(sym);
      if (lastStatus) render(lastStatus);
      try {
        const res = await FX.post("/api/live/collection", { symbol: sym, enabled: nextEnabled });
        if (dead) return;
        collectionFeedback = {
          tone: "ok",
          text: nextEnabled
            ? (res?.history_linked ? `已開啟 ${sym} 實時採集，並同步啟用歷史數據自動更新。` : `已開啟 ${sym} 實時採集。`)
            : `已停止 ${sym} 實時採集（已保存的歷史數據維持不動）。`,
        };
        // The write is authoritative even while the next /api/live read is pending.
        // Apply this button's change only; another symbol can be saved concurrently.
        const collection = lastStatus?.collection;
        if (Array.isArray(collection?.symbols)) {
          const saved = res?.by_symbol?.[sym];
          const symbols = collection.symbols.map((row) => row.symbol === sym
            ? { ...row, ...saved, enabled: nextEnabled } : row);
          lastStatus = { ...lastStatus, collection: { ...collection, symbols } };
          render(lastStatus);
        }
        await statusPoll.refresh(true);
      } catch (e) {
        if (dead) return;
        collectionFeedback = {
          tone: "fault",
          text: `${sym} ${nextEnabled ? "開啟" : "停止"}採集失敗：${e.message || "請稍後重試"}`,
        };
      } finally {
        collectionBusy.delete(sym);
        if (!dead && lastStatus) render(lastStatus);
      }
    }

    async function saveBrokerSymbol(sym) {
      if (dead || collectionBusy.has(sym)) return;
      const inp = brokerInputs.get(sym);
      const raw = (draftBrokerSymbols.has(sym) ? draftBrokerSymbols.get(sym) : (inp?.value ?? "")).trim();
      if (!raw) {
        collectionFeedback = { tone: "fault", text: `${sym} 券商品種名稱不能為空。` };
        if (lastStatus) render(lastStatus);
        return;
      }
      collectionBusy.add(sym);
      if (lastStatus) render(lastStatus);
      try {
        const res = await FX.post("/api/live/collection", { symbol: sym, broker_symbol: raw });
        if (dead) return;
        const savedName = res?.broker_symbol || raw;
        draftBrokerSymbols.delete(sym);
        if (inp) {
          inp.value = savedName;
          inp.dataset.serverValue = savedName;
          inp.removeAttribute("data-user-editing");
        }
        collectionFeedback = {
          tone: "ok",
          text: `已儲存 ${sym} 券商品種名稱 ${savedName}，將在工作站 EA 下次同步時生效。`,
        };
        await statusPoll.refresh(true);
      } catch (e) {
        if (dead) return;
        collectionFeedback = {
          tone: "fault",
          text: `${sym} 儲存券商名稱失敗：${e.message || "請稍後重試"}`,
        };
      } finally {
        collectionBusy.delete(sym);
        if (!dead && lastStatus) render(lastStatus);
      }
    }

    function getBrokerInput(item, focusedBefore) {
      const sym = item.symbol;
      let inp = brokerInputs.get(sym);
      if (!inp) {
        inp = h("input.mono.live-collection-input", {
          type: "text",
          "aria-label": `${sym} 券商品種名稱`,
          "data-broker-symbol": sym,
          "data-focus-key": `live-col-broker:${sym}`,
          maxlength: "32",
          placeholder: sym,
          oninput: () => {
            draftBrokerSymbols.set(sym, inp.value);
            inp.setAttribute("data-user-editing", "true");
          },
          onchange: () => {
            draftBrokerSymbols.set(sym, inp.value);
          },
          onfocus: () => {
            inp.setAttribute("data-user-editing", "true");
          },
          onblur: () => {
            const cur = inp.value;
            if (cur === (inp.dataset.serverValue ?? item.broker_symbol)) {
              draftBrokerSymbols.delete(sym);
              inp.removeAttribute("data-user-editing");
            } else {
              draftBrokerSymbols.set(sym, cur);
              inp.setAttribute("data-user-editing", "true");
            }
          },
          onkeydown: (e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              saveBrokerSymbol(sym);
            }
          },
        });
        inp.value = item.broker_symbol;
        inp.dataset.serverValue = item.broker_symbol;
        brokerInputs.set(sym, inp);
      } else {
        const isFocused = focusedBefore === inp || document.activeElement === inp;
        const prevServer = inp.dataset.serverValue;
        if (prevServer !== undefined && inp.value !== prevServer) {
          draftBrokerSymbols.set(sym, inp.value);
          inp.setAttribute("data-user-editing", "true");
        }
        inp.dataset.serverValue = item.broker_symbol;
        if (!isFocused && !draftBrokerSymbols.has(sym) && !FX.isEditing()) {
          inp.value = item.broker_symbol;
        }
      }
      inp.disabled = collectionBusy.has(sym);
      return inp;
    }

    function collectionState(item, coverage) {
      if (!item.enabled) return h("span.live-collection-state.is-off.muted", null, "未開啟");
      const { reports, pending } = coverage.bySymbol.get(item.symbol);
      if (reports.length && !pending.length && !coverage.unknown) {
        const closed = reports.every((report) => report.closed);
        if (closed || !reports.some(hasQuote)) return h("span.live-collection-state.muted", null, FX.dot("idle"),
          h("span", null, closed ? "已同步 · 休市" : "已同步 · 等待報價"));
        return h("span.live-collection-state.is-active", null, FX.dot("ok"), h("span", null, "採集中"));
      }
      const notes = [];
      if (reports.length) notes.push(reports.map((report) => deviceName(report.source)).join("、") + "已回報");
      if (pending.length) notes.push(reports.length ? pending.join("、") + "待同步" : `待確認（等 EA 同步） · ${pending.join("、")}`);
      if (coverage.unknown) notes.push(`待確認 · ${coverage.unknown}`);
      return h("span.live-collection-state.is-pending", null, FX.dot(pending.length ? "warn" : "idle"),
        h("span", null, notes.join("，")));
    }

    function collectionDetails(v, focusedBefore, coverage) {
      const items = v.collection?.symbols;
      if (!Array.isArray(items) || !items.length) return null;
      const enabledCount = items.filter((item) => item.enabled).length;
      const feedbackNode = h("div.live-collection-status", { role: "status", "aria-live": "polite" },
        collectionFeedback ? [FX.dot(collectionFeedback.tone),
          h("span", { class: collectionFeedback.tone === "fault" ? "neg" : null }, collectionFeedback.text)] : null);
      const listRows = items.map((item) => {
        const sym = item.symbol;
        const busy = collectionBusy.has(sym);
        const isLastEnabled = item.enabled && enabledCount <= 1;
        const hints = [];
        if (item.history_enabled) hints.push(h("span.small.muted.live-collection-hint", null, "歷史自動更新中"));
        if (!item.backtest_usd_ready) hints.push(h("span.small.faint.live-collection-hint", null, "僅採集與歷史（非美元計價）"));
        const actionLabel = item.enabled ? "停止採集" : "開啟採集";
        const btn = h("button.btn.live-collection-btn", {
          type: "button",
          disabled: busy || isLastEnabled,
          title: isLastEnabled ? "至少須保留一個啟用的實時採集品種" : null,
          "aria-label": `${sym} ${actionLabel}`,
          "data-focus-key": `live-col-toggle:${sym}`,
          onclick: () => toggleCollectionSymbol(item),
        }, busy ? "處理中…" : actionLabel);
        return h("div.live-collection-row", { role: "listitem", "data-symbol": sym },
          h("div.live-collection-info", null,
            h("div.live-collection-title", null,
              h("b.mono", null, sym),
              item.broker_symbol && item.broker_symbol !== sym
                ? h("span.small.muted.live-collection-broker", null, `券商名 ${item.broker_symbol}`) : null,
              collectionState(item, coverage)),
            hints.length ? h("div.live-collection-hints", null, hints) : null),
          btn);
      });
      const advRows = items.map((item) => {
        const sym = item.symbol;
        const busy = collectionBusy.has(sym);
        const inp = getBrokerInput(item, focusedBefore);
        const saveBtn = h("button.btn.live-collection-save", {
          type: "button",
          disabled: busy,
          "aria-label": `儲存 ${sym} 券商名稱`,
          "data-focus-key": `live-col-save:${sym}`,
          onclick: () => saveBrokerSymbol(sym),
        }, busy ? "處理中…" : "儲存名稱");
        return h("div.live-collection-adv-row", { "data-symbol": sym },
          h("span.live-collection-adv-label", null,
            h("b.mono", null, sym),
            item.enabled ? h("span.small.muted", null, "（已開啟）") : h("span.small.faint", null, "（未開啟）")),
          h("div.live-collection-adv-ctrl", null, inp, saveBtn));
      });
      const advDetails = h("details.live-collection-advanced", { "data-refresh-key": "live-collection-advanced" },
        h("summary.small.muted", null, "進階設定：自訂券商品種名稱（如後綴 .m / pro）"),
        h("p.small.muted.live-collection-adv-note", null, "若券商報價名稱帶有後綴（例如 GBPUSD.m 或 XAUUSDpro），可在此覆寫並儲存。"),
        h("div.live-collection-adv-list", null, advRows));
      return h("details.live-details.live-collection-details", { "data-refresh-key": "live-collection" },
        h("summary", null, `管理採集品種（已開啟 ${enabledCount} / ${items.length}）`),
        h("section.panel.live-collection-panel", null,
          h("p.small.muted.live-collection-intro", null,
            "開啟後將自動同步啟用「歷史數據」OANDA 自動補齊，並在工作站 EA 下次連線／心跳時自動同步訂閱。"),
          feedbackNode,
          h("div.live-collection-list", { role: "list", "aria-label": "採集品種清單" }, listRows),
          advDetails));
    }

    function render(raw) {
      const v = selectedLiveView(raw);
      const coverage = collectionCoverage(v, statusFailed);
      const focusedBefore = statusBox.contains(document.activeElement) ? document.activeElement : null;
      const focusedSelStart = focusedBefore && typeof focusedBefore.selectionStart === "number" ? focusedBefore.selectionStart : null;
      const focusedSelEnd = focusedBefore && typeof focusedBefore.selectionEnd === "number" ? focusedBefore.selectionEnd : null;
      const refreshed = h("div");
      refreshed.appendChild(liveSummaryCard(v, coverage, statusFailed));
      const feedNode = v.market_feed && FX.marketFeed ? FX.marketFeed(v.market_feed) : null;
      const showFeedTop = v.running && !statusFailed && Boolean(feedNode) && routeHasIssue(v.market_feed);
      if (showFeedTop) refreshed.appendChild(feedNode);
      const colNode = collectionDetails(v, focusedBefore, coverage);
      if (colNode) refreshed.appendChild(colNode);

      statusBox.querySelectorAll(".live-source-panel").forEach((panel) => {
        const pref = sourceTablePrefs[panel.dataset.sourceId];
        if (pref) pref.scrollLeft = panel.querySelector(".table-wrap")?.scrollLeft || 0;
      });

      const sources = v.sources || [];
      const rj = v.rejects || {};
      const diagChildren = [];
      if (feedNode && !showFeedTop) diagChildren.push(feedNode);
      if (!v.running) {
        diagChildren.push(notRunning(v));
      } else {
        diagChildren.push(h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, "接收端"),
          h("div.toolbar", null, FX.dot("ok"), h("b", null, "運行中"), h("span.mono", null, v.listen || ""),
            h("span.muted.small", null, FX.timeNode(v.started_at, "sec", "啟動於 "), `；拒收累計 ${rj.count || 0} 包`),
            Object.keys(v.unmapped || {}).length ? h("span.badge.warn", { title: "在 config/settings.yaml 的 bridge.symbol_map 加上" }, "未映射品種：" + Object.keys(v.unmapped).join("、")) : null),
          rejectSummary(rj, "receiver"),
          sources.length ? null : h("p.muted", { style: { marginBottom: 0 } }, "接收端在等 EA 連上。EA 裝好後會先發一個 hello，再補發歷史、按分鐘推送。")));
      }
      for (const s of sources) {
        const pref = sourceTablePrefs[s.id] || (sourceTablePrefs[s.id] = { sortKey: null, asc: true, scrollLeft: 0 });
        diagChildren.push(sourcePanel(s, v, pref));
      }
      const diagLabel = v.running
        ? `進階診斷：接收端與來源明細（運行中 · ${sources.length} 個來源` + (rj.count ? ` · 拒收 ${rj.count} 包` : "") + "）"
        : "進階診斷：接收端設定與啟動命令";
      refreshed.appendChild(h("details.live-details", { "data-refresh-key": "live-diagnostics" },
        h("summary", null, diagLabel),
        ...diagChildren));

      chartDetails.hidden = !sources.length;
      if (!sources.length) stopChartTimer();

      // 圖表選擇：只在選項變了時重建按鈕；僅在展開狀態才發起 /api/live/bars 請求
      const opts = [];
      for (const s of sources) for (const x of s.symbols || []) opts.push({ source: s.id, symbol: x.symbol, label: `${x.symbol}` + (sources.length > 1 ? ` · ${FX.sourceLabel ? FX.sourceLabel(s) : (s.server || s.id)}` : "") });
      const key = opts.map((o) => o.source + "/" + o.symbol).join(",");
      if (pickBox.dataset.key !== key) {
        const previousSelection = sel && `${sel.source}/${sel.symbol}`;
        pickBox.dataset.key = key;
        if (!sel || !opts.some((o) => o.source === sel.source && o.symbol === sel.symbol)) sel = opts[0] || null;
        FX.fill(pickBox, opts.map((o) => h("button" + (sel && o.source === sel.source && o.symbol === sel.symbol ? ".on" : ""), {
          type: "button", style: { maxWidth: "100%", whiteSpace: "normal", height: "auto", minHeight: "28px" }, onclick: (e) => {
            const prev = sel && `${sel.source}/${sel.symbol}`;
            sel = o;
            pickBox.querySelectorAll("button").forEach((button) => button.classList.toggle("on", button === e.currentTarget));
            if (chartDetails.open && prev !== `${sel.source}/${sel.symbol}`) loadBars(true);
          } }, o.label)));
        if (sel && chartDetails.open && previousSelection !== `${sel.source}/${sel.symbol}`) loadBars(true);
        if (!sel) {
          barsSeq += 1; barsKey = ""; barsObservedAt = null; barsHaveChart = false; stopChartTimer();
          clearBars();
          chartNote.textContent = "目前沒有可選的即時來源。";
        }
      }
      FX.refreshDetails(statusBox, ...refreshed.childNodes);
      if (focusedBefore && statusBox.contains(focusedBefore) && document.activeElement !== focusedBefore) {
        focusedBefore.focus?.({ preventScroll: true });
        if (focusedSelStart !== null && typeof focusedBefore.setSelectionRange === "function") {
          try { focusedBefore.setSelectionRange(focusedSelStart, focusedSelEnd ?? focusedSelStart); } catch (_) { /* 忽略 */ }
        }
      }
      statusBox.querySelectorAll(".live-source-panel").forEach((panel) => {
        const pref = sourceTablePrefs[panel.dataset.sourceId];
        const wrap = panel.querySelector(".table-wrap");
        if (pref && wrap) wrap.scrollLeft = pref.scrollLeft;
      });
    }

    function clearBars() {
      candles?.setData([]);
      spreadSeries?.setData([]);
      markBackfill?.([]);
    }

    function ensureChart() {
      if (chart) return;
      ({ chart, candles } = FX.candleChart(chartHost, { height: 280 }));
      spreadSeries = chart.addHistogramSeries({ priceScaleId: "spread", color: FX.cssVar("--idle"), priceFormat: { type: "volume" } });
      chart.priceScale("spread").applyOptions({ scaleMargins: { top: 0.82, bottom: 0.03 } });
      markBackfill = FX.barFlags(chart, FX.cssVar("--faint"));
      candles.priceScale().applyOptions({ scaleMargins: { top: 0.06, bottom: 0.22 } });
    }

    function loadBars(fit) {
      if (!sel || dead || !chartDetails.open || document.hidden || document.visibilityState === "hidden") return;
      const my = sel, keyNow = `${my.source}/${my.symbol}`, request = ++barsSeq;
      if (barsKey && barsKey !== keyNow) {
        clearBars();
        barsObservedAt = null; barsHaveChart = false;
      }
      barsKey = keyNow;
      stopChartTimer();
      if (fit || !barsObservedAt) chartNote.textContent = `正在讀取 ${my.symbol}（${my.source}）…`;
      FX.get(`/api/live/bars?source=${encodeURIComponent(my.source)}&symbol=${encodeURIComponent(my.symbol)}&minutes=120`).then((d) => {
        if (dead || request !== barsSeq || !sel || keyNow !== `${sel.source}/${sel.symbol}`) return;
        ensureChart();
        candles.applyOptions({ priceFormat: { type: "price", precision: d.digits, minMove: Math.pow(10, -d.digits) } });
        candles.setData(d.bars);
        markBackfill(d.bars.filter((b) => b.backfill));
        spreadSeries.setData(d.bars.filter((b) => b.spread !== null).map((b) => ({ time: b.time, value: b.spread })));
        if (fit) {
          const n = d.bars.length, capacity = FX.candleCapacity(chart);
          if (n > capacity) chart.timeScale().setVisibleLogicalRange({ from: n - capacity, to: n - 1 });
          else chart.timeScale().fitContent();
        }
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
      if (dead || !chartDetails.open || document.hidden || document.visibilityState === "hidden" || barsKey !== keyNow) return;
      stopChartTimer();
      chartTimer = setTimeout(() => { if (!dead && chartDetails.open && barsKey === keyNow) loadBars(false); }, 30000);
    }

    function sourceAvailability() {
      if (!lastStatus) return "來源狀態尚未讀取";
      const retained = barsHaveChart ? "；圖表顯示已保存資料" : "";
      if (statusFailed) return "來源狀態未確認" + retained;
      if (!lastStatus.running) return "接收端已停止" + retained;
      const source = (lastStatus.sources || []).find((item) => item.id === sel?.source);
      if (!source) return "來源已從接收端狀態移除" + retained;
      const reason = unconfirmedReason(lastStatus, source);
      return reason ? reason + retained : "來源在線";
    }

    function updateChartSourceState() {
      const node = chartNote.querySelector(".live-source-state");
      if (node) node.textContent = " · " + sourceAvailability();
    }

    chartDetails.addEventListener("toggle", () => {
      if (dead) return;
      if (chartDetails.open) {
        if (sel) {
          const keyNow = `${sel.source}/${sel.symbol}`;
          if (barsKey !== keyNow || !barsObservedAt) loadBars(true);
          else {
            if (chart) chart.timeScale().fitContent();
            scheduleBars(keyNow);
          }
        }
      } else {
        stopChartTimer();
      }
    });

    async function load(signal) {
      const request = ++statusSeq;
      try {
        const v = await FX.get("/api/live", { signal });
        if (dead || signal?.aborted || request !== statusSeq) return;
        statusFailed = false;
        render(v);
        lastStatus = v; statusObservedAt = new Date(); FX.clear(statusFailure); updateChartSourceState();
        if (chartDetails.open && sel && !chartTimer && barsKey === `${sel.source}/${sel.symbol}` && barsObservedAt) {
          scheduleBars(barsKey);
        }
      } catch (e) {
        if (dead || signal?.aborted || request !== statusSeq) return;
        if (!lastStatus) FX.clear(statusBox).appendChild(FX.errorBox(e.message, () => statusPoll.refresh(true)));
        else {
          statusFailed = true;
          FX.sourceFailure(statusFailure, statusObservedAt, "實時狀態", e);
          render(lastStatus);
          updateChartSourceState();
        }
      }
    }

    const statusPoll = FX.visiblePoll(async (signal) => {
      await load(signal);
      return 5000;
    }, stopChartTimer);
    statusPoll.refresh();

    const onTz = () => {
      const zone = statusBox.querySelector(".live-zone");
      if (zone) zone.textContent = FX.tzLabel();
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
    return { destroy() {
      dead = true; statusSeq += 1; barsSeq += 1;
      statusPoll.destroy(); stopChartTimer();
      document.removeEventListener("fx-tz", onTz);
      if (chart) chart.remove();
    } };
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
        h("div.small.muted", null, `${FX.sourceLabel ? FX.sourceLabel(s, true) : (s.server || s.id)} · 時差 ${s.offset || "未知"} · 最後聯繫 ${s.age_s === null ? "—" : secText(s.age_s) + "前"}`),
        h("div.seg-nums", null, s.symbols.map(symLine))));
    return h("div", null, lv.sources.map(row));
  };
})();
