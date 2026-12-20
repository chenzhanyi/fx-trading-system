/* 首屏顯示各品種的行情、補齊進度和完整性。底層文件及質量統計僅供展開檢查。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const SEG = { tune: "調參段", validate: "驗證段", holdout: "保留段" };
  const SRC = { archive: "FXCM 離線包", oanda: "OANDA", "oanda-gap": "OANDA 回補", "fxcm-public": "FXCM 公開檔", mixed: "跨來源" };
  const NS = "http://www.w3.org/2000/svg";
  const fmtInt = (n) => FX.num(n, 0);

  function svg(tag, attrs, ...kids) {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) el.setAttribute(k, String(v));
    for (const k of kids.flat(Infinity)) if (k) el.appendChild(typeof k === "string" ? document.createTextNode(k) : k);
    return el;
  }
  function segOfYear(y, segs) {
    const t = `${y}-01-01`;
    for (const k of ["tune", "validate", "holdout"]) {
      const r = segs[k];
      if (r && t >= r[0] && (!r[1] || t < r[1])) return k;
    }
    return "out";
  }

  /** 按年的點差中位數柱狀圖；顏色按年份所在的段。 */
  function spreadChart(sym, years, segs, pip) {
    const ys = Object.keys(years).sort();
    if (!ys.length) return h("p.muted.small", null, "沒有數據。");
    const W = 420, H = 180, L = 34, R = 4, T = 22, B = 24;
    // 縱軸按數據最大值定：取「好看」的步長（1、2、5 × 10^k），頂端刻度不低於最大值，柱子和數值都畫得下
    const vmax = Math.max(0, ...ys.map((y) => +years[y].spread_median_pips || 0));
    let step = 0.1;
    for (const k of [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000]) { step = k; if (vmax / k <= 5) break; }
    while (vmax / step > 5) step *= 10;
    const top = Math.max(step, Math.ceil(vmax / step - 1e-9) * step);
    const bw = (W - L - R) / ys.length;
    const yv = (v) => T + (H - T - B) * (1 - Math.min(v, top) / top);
    const thin = [];
    for (let i = 0; i * step <= top + 1e-9; i++) thin.push(+(i * step).toFixed(6));
    const title = `${sym} 每年點差中位數（點）`;
    return svg("svg", { class: "spark", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": title },
      svg("title", null, title),
      thin.map((v) => [svg("line", { class: "gridl", x1: L, x2: W - R, y1: yv(v), y2: yv(v) }),
        svg("text", { x: L - 6, y: yv(v) + 3, "text-anchor": "end" }, FX.num(v, step < 1 ? 1 : 0))]),
      svg("line", { class: "axis", x1: L, x2: W - R, y1: H - B, y2: H - B }),
      ys.map((y, i) => {
        const v = years[y].spread_median_pips || 0;
        const x = L + i * bw + bw * 0.18, w = bw * 0.64;
        const seg = segOfYear(y, segs);
        return [svg("rect", { class: "bar " + seg, x, y: yv(v), width: w, height: Math.max(0, H - B - yv(v)), rx: 2 },
          svg("title", null, `${y}（${SEG[seg] || "段外"}）：中位 ${v} 點` + (sym === "XAUUSD" ? `（${FX.num(v * pip, 2)} 美元）` : ""))),
        svg("text", { class: "val", x: x + w / 2, y: Math.max(11, yv(v) - 4), "text-anchor": "middle" }, FX.num(v, v >= 10 ? 0 : 1)),
        svg("text", { x: x + w / 2, y: H - B + 14, "text-anchor": "middle" }, "’" + String(y).slice(2))];
      }));
  }

  /** 來源分佈：顯示佔比，懸停看根數。 */
  function srcText(s) {
    const e = Object.entries(s || {}).sort((a, b) => b[1] - a[1]);
    if (!e.length) return "—";
    const tot = e.reduce((a, [, n]) => a + n, 0) || 1;
    return h("span.nowrap", { title: e.map(([k, n]) => `${SRC[k] || k} ${fmtInt(n)} 根`).join("\n") },
      e.map(([k, n]) => `${SRC[k] || k} ${n === tot ? "全部" : FX.num(n / tot * 100, 0) + "%"}`).join(" · "));
  }

  function inventoryTable(sym, tfs, order) {
    const rows = order.map((tf) => ({ tf, ...tfs[tf] }));
    return FX.sortableTable([
      { key: "tf", label: "週期", fmt: (v) => h("b.mono", null, v) },
      { key: "years", label: "文件年份", sortable: false, fmt: (v, r) => !v.length ? h("span.neg", null, r.tf === "M1" ? "沒有文件" : "沒有合成") : h("span.mono.nowrap", null, `${v[0]}–${v[v.length - 1]}`, h("span.muted", null, `（${r.files} 個）`)) },
      { key: "first", label: "起", get: (r) => FX.toSec(r.first), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)), optional: true },
      { key: "last", label: "止", get: (r) => FX.toSec(r.last), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)) },
      { key: "rows", label: "根數", num: true, fmt: fmtInt },
      { key: "tune", label: "調參段", num: true, get: (r) => (r.segments || {}).tune, fmt: fmtInt, optional: true },
      { key: "validate", label: "驗證段", num: true, get: (r) => (r.segments || {}).validate, fmt: fmtInt, optional: true },
      { key: "holdout", label: "保留段", num: true, get: (r) => (r.segments || {}).holdout, fmt: fmtInt },
      { key: "sources", label: "來源", sortable: false, fmt: (v) => h("span.small", null, srcText(v)), optional: true },
      { key: "updated", label: "文件更新", get: (r) => FX.toSec(r.updated), fmt: (v) => h("span.small.muted.nowrap", { title: FX.fmtTime(v, "sec") }, FX.ago(v)) },
    ], rows, { tableClass: "small" });
  }

  function segTable(segs, pip) {
    const rows = ["tune", "validate", "holdout"].filter((k) => segs[k]).map((k) => ({ k, ...segs[k] }));
    return FX.sortableTable([
      { key: "k", label: "段", fmt: (v) => h("span.badge.seg-" + v, null, SEG[v]) },
      { key: "rows", label: "M1 根數", num: true, fmt: fmtInt },
      { key: "gaps", label: "缺口", num: true, fmt: fmtInt, title: "按來源及品種排除已核實休市，待核實時段另列" },
      { key: "longest_gap_min", label: "最長缺口", num: true, fmt: (v) => FX.durationText(v * 60), optional: true },
      { key: "spread_median_pips", label: "點差中位", num: true, fmt: (v) => FX.num(v, 2) },
      { key: "spread_p95_pips", label: "點差 P95", num: true, fmt: (v) => FX.num(v, 2), optional: true },
      { key: "anomalies", label: "異常根數", num: true, fmt: (v) => h("span", { class: v ? "neg" : "" }, fmtInt(v)), title: "重複時刻、時間不遞增、價格缺失或無效、高低價或買賣價倒置" },
      { key: "sources", label: "來源", sortable: false, fmt: (v) => h("span.small", null, srcText(v)), optional: true },
    ], rows, { tableClass: "small" });
  }

  function yearTable(years, segs) {
    const rows = Object.entries(years).map(([y, r]) => ({ y, seg: segOfYear(y, segs), ...r }));
    return FX.sortableTable([
      { key: "y", label: "年", fmt: (v) => h("span.mono", null, v) },
      { key: "seg", label: "段", fmt: (v) => SEG[v] ? h("span.badge.seg-" + v, null, SEG[v]) : "段外" },
      { key: "rows", label: "根數", num: true, fmt: fmtInt },
      { key: "gaps", label: "缺口", num: true, fmt: fmtInt },
      { key: "longest_gap_min", label: "最長缺口", num: true, fmt: (v) => FX.durationText(v * 60), optional: true },
      { key: "spread_median_pips", label: "點差中位", num: true, fmt: (v) => FX.num(v, 2) },
      { key: "spread_p95_pips", label: "P95", num: true, fmt: (v) => FX.num(v, 2), optional: true },
      { key: "anomalies", label: "異常", num: true, fmt: (v) => h("span", { class: v ? "neg" : "" }, fmtInt(v)) },
      { key: "sources", label: "來源", sortable: false, fmt: (v) => h("span.small", null, srcText(v)), optional: true },
    ], rows, { sortKey: "y", tableClass: "small" });
  }

  const reading = (tone, label, note, issues) => ({ tone, label, note, issues });

  // 每個結論只採用目前的證據。曾經供應的來源不能當成目前來源。
  function quote(route, partial) {
    if (route?.state === "closed") return reading("idle", "休市");
    if (route?.state === "conflict") return reading("warn", "待確認", "來源紀錄不一致");
    if (route?.current_source && ["primary", "backup"].includes(route.state)) {
      const source = ({ "windows-office": "辦公室工作站", "windows-mt4": "家用工作站",
        "fxcm-usddemo02": "FXCM Demo02", "fxcm-usdreal03": "FXCM Real03" })[route.current_source] || route.current_source;
      if (route.state === "backup") return reading("warn", "降級", source + " 接手");
      return partial ? reading("idle", "待確認", "來源紀錄不全") : reading("ok", "正常", source);
    }
    if (route?.reason === "broker_disconnected") return reading("fault", "斷線", "券商已斷線");
    if (route?.reason === "receiver_stopped") return reading("fault", "斷線", "接收已停止");
    if (route?.reason === "other_account") return reading("warn", "待確認", "登入帳戶不符");
    return reading("idle", "待確認", route?.state === "stale" ? "未收到近期行情" : "暫無來源紀錄");
  }

  const deviceName = (id) => ({ "windows-office": "辦公室工作站", "windows-mt4": "家用工作站" }[id] || id);
  function links(meta) {
    const devices = meta.connections?.devices || [];
    const states = { normal: ["ok", "正常"], error: ["fault", "連線異常"], partial: ["warn", "部分異常"],
      unauthorized: ["fault", "授權失敗"],
      mt4_stopped: ["warn", "MT4 未啟動"], receiver_stopped: ["fault", "接收未啟動"],
      link_down: ["fault", "回傳中斷"], waiting_ea: ["idle", "等待行情"], paused: ["idle", "演練暫停"], closed: ["idle", "休市"], unknown: ["idle", "待確認"] };
    function indicator(state, prefix = "") {
      const [tone, label] = states[state] || states.unknown;
      return h("span.history-connection", { role: "cell" }, FX.dot(tone), prefix || null, h("b." + tone, null, label));
    }
    function row(title, station, feed, source) {
      return h("div.history-device", { role: "row" }, h("span", { role: "rowheader" }, title),
        indicator(station), indicator(feed, source));
    }
    return h("section.history-links", { role: "table", "aria-label": "設備連線狀態" },
      h("div.history-link-head", { role: "row" }, ["設備", "設備連線", "行情接口"].map((t) =>
        h("span", { role: "columnheader" }, t))),
      devices.map((d) => row(deviceName(d.id), d.station, d.feed)),
      row("本機主控", "normal", meta.tracking.oanda_auth_failed ? "unauthorized" : meta.tracking.oanda, "OANDA"));
  }

  function linkDetails(devices) {
    if (!devices?.length) return null;
    const reason = { online: "已連線", expired: "心跳逾時", broker_down: "終端無法連上券商",
      closed: "休市", unverified: "暫無可核實的連線紀錄" };
    const tips = { paused: "斷網演練期間暫停回傳", mt4_stopped: "請在這台工作站開啟 MT4 並確認已登入。",
      receiver_stopped: "請檢查工作站上的行情執行器。", link_down: "主控與工作站的行情回傳連線中斷。",
      waiting_ea: "本機行情接收已啟動，正在等待 MT4 行情心跳。" };
    return h("section.panel", null, h("div.plate", null, "設備與行情接口"),
      devices.map((device) => h("div.history-terminal", null, h("strong", null, deviceName(device.id)),
        device.interfaces?.length ? device.interfaces.map((item) => h("div.small", null,
          [item.terminal, item.source, reason[item.reason] || reason.unverified].filter(Boolean).join(" · "))) :
          h("div.small", null, tips[device.feed] || reason.unverified))));
  }

  function coverage(info, source) {
    const last = info?.last_closed && [(source === "oanda" ? "OANDA" : source === "archive" ? "FXCM" : ""),
      FX.fmtTime(info.last_closed)].filter(Boolean).join(" · ");
    switch (info?.state) {
      case "archived": return reading("ok", "年度檔齊備");
      case "missing_archive": return reading("warn", "缺年度檔", info.missing_years.join("、"));
      case "latest": return reading("ok", "已補齊至最新", last);
      case "lagging": {
        const m = info.lag_minutes;
        const lag = m >= 1440 ? Math.floor(m / 1440) + " 天" : m >= 60 ? Math.floor(m / 60) + " 小時" : m + " 分鐘";
        return reading("warn", "落後 " + lag, last || "建議補齊");
      }
      case "incomplete": return reading("warn", "尚未補齊", "部分週期未更新");
      case "missing": return reading("warn", "尚無歷史數據", "建議補齊");
      case "invalid": return reading("fault", "時間異常", "請檢查記錄時間");
      case "unreadable": return reading("fault", "讀取失敗", "請檢查歷史文件");
      default: return reading("idle", "待確認");
    }
  }

  function integrity(d, q, sym) {
    if (Object.values(d.inventory?.[sym] || {}).some((tf) => tf.bad_files)) return reading("fault", "文件無法讀取");
    if (d.coverage?.[sym]?.state === "invalid") return reading("fault", "時間異常");
    if (["missing", "missing_archive"].includes(d.coverage?.[sym]?.state)) return reading("idle", "待補齊後檢查");
    if (q === undefined || q?.state === "running") return reading("run", "檢查中");
    if (q === null) return reading("idle", "檢查結果讀取失敗");
    if (q.state === "failed") return reading("warn", "檢查失敗");
    if (q.stale && !q.unchanged?.includes(sym)) {
      if (d.tracking?.running && d.tracking.quality !== "failed") {
        const previous = q.result?.symbols?.[sym]?.issues;
        if (previous?.length && previous.every((i) => i.kind === "gap"))
          return reading("warn", "有報價缺口", "重新核對中", previous);
        return reading("run", "重新檢查中");
      }
      return reading("idle", "待確認", "檢查已過期");
    }
    if (q.state !== "idle" || typeof q.stale !== "boolean") return reading("idle", "待確認");
    const result = q.result?.symbols?.[sym];
    if (!Array.isArray(result?.issues) || !Object.keys(result.years || {}).length) return reading("idle", "尚未檢查");
    const review = result.summary?.review || 0;
    const partial = d.tracking?.symbols?.[sym]?.repairs?.some((r) => r.remaining > 0);
    if (!result.issues.length && partial) return reading("idle", "仍有零星缺報價", "來源未提供完整報價");
    if (!result.issues.length) return review ? reading("idle", "休市待核實") : reading("ok", "未發現缺漏");
    const error = result.issues.some((i) => i.kind !== "gap");
    const gaps = result.issues.some((i) => i.kind === "gap");
    return reading(error ? "fault" : "warn", error ? (gaps ? "有缺口及異常" : "數據異常") : "有報價缺口",
      review ? (d.symbols[sym].history_only ? review + " 段待核實" : "另有時段待核實") : null, result.issues);
  }

  function intervals(sym, issues) {
    const onlyGaps = issues.every((i) => i.kind === "gap");
    function span(item) {
      const a = FX.fmtTime(item.start), b = FX.fmtTime(item.end);
      const end = a.slice(0, 10) === b.slice(0, 10) ? b.slice(11) : b;
      const why = { price: "價格異常", time: "時間重複或錯序", gap: "缺報價" }[item.kind];
      return h("div.history-range", null, onlyGaps ? null : why + " ",
        h("time", { datetime: item.start }, a),
        a === b ? null : [" – ", h("time", { datetime: item.end }, end)]);
    }
    const more = issues.length - 1;
    return h("div.history-issues", null, span(issues[0]),
      more ? h("details", { "data-refresh-key": "issues-" + sym },
        h("summary", null, "其餘 " + more + " 段"),
        h("div.history-ranges", { tabindex: "0", "aria-label": sym + " 其他異常區間" }, issues.slice(1).map(span))) : null);
  }

  const columns = ["行情接口", "歷史可用", "數據完整性"];

  function savedGroup(rows, meta) {
    if (!rows.length) return null;
    const span = meta.coverage?.[rows[0].sym];
    const complete = rows.every((r) => r.history.tone === "ok");
    function row({ sym, history, check, action }) {
      const item = history.tone === "ok" ? check : history;
      const label = item.issues?.every((i) => i.kind === "gap") ? item.issues.length + " 段缺報價" : item.label;
      const fields = [h("b.mono", null, sym), h("span.history-reading", null, FX.dot(item.tone),
        h("strong." + item.tone, null, label), item.note && h("span.history-note", null, item.note))];
      const description = item.issues ? h("details", { "data-refresh-key": "archive-" + sym },
        h("summary.history-saved", null, fields, h("span.history-more", null, "查看區間")),
        intervals(sym, item.issues)) : h("div.history-saved", { "aria-label": sym }, fields);
      return h("div.history-saved-row", null, description, action);
    }
    return h("section.history-archive", { "aria-label": "離線歷史" },
      h("div.history-saved-head", null, h("h3", null, "離線歷史"),
        h("span.muted", null, span?.first_year ? "原始檔 " + span.first_year + "–" + span.last_year : "暫停更新"),
        h("span.history-files", null, FX.dot(complete ? "ok" : "warn"),
          complete ? rows.length + " 個品種年度檔齊備" : "有年度檔待檢查")),
      rows.map(row));
  }

  // 只在用戶打開時合併。暫報不參與正式歷史的健康度與缺口判定。
  function recentDialog(sym, trigger) {
    const dialog = h("dialog.history-preview", { "aria-label": sym + " 近期行情" });
    const status = h("div.history-preview-status", { role: "status" });
    const legend = h("div.history-price");
    const plot = h("div.history-plot", { "aria-label": "已收盤的分鐘買價" });
    const close = h("button.btn", { type: "button", onclick: () => dialog.close() }, "關閉");
    const retry = h("button.history-link", { type: "button", onclick: refresh }, "重新整理");
    dialog.append(h("div.history-preview-header", null, h("h3", null, h("span.mono", null, sym), " 近期行情"), close),
      h("div.history-preview-line", null, status, retry), legend, plot,
      h("p.small.muted", null, "顯示最近有報價的 24 小時買價。", h("b.history-provisional", null, "底部紫色標記代表工作站暫報"),
        "，正式報價到齊後自動取代。回測與調參只用正式資料。"));
    let chart, series, markProvisional, byTime, last, timer, digits;
    const control = new AbortController();
    function dispose() {
      clearTimeout(timer);
      control.abort();
      chart?.remove();
      chart = null;
      dialog.remove();
    }
    function show(bar) {
      if (!bar) { FX.clear(legend); return; }
      const origin = bar.provisional ? (FX.workstationLabel(bar.source) || "工作站") + " 暫報" :
        (SRC[bar.source] || "正式報價");
      FX.fill(legend, h("time", null, FX.fmtTime(bar.time) + " " + FX.tzLabel()),
        h("strong", { class: bar.provisional ? "history-provisional" : "muted" }, origin),
        ...[["開", "open"], ["高", "high"], ["低", "low"], ["收", "close"]].map(([label, key]) =>
          h("span", null, label + " " + FX.price(bar[key], digits))));
    }
    function display(data) {
      const bars = data.bars;
      digits = data.digits;
      last = bars.at(-1);
      if (!last) {
        plot.hidden = true;
        byTime?.clear();
        series?.setData([]);
        markProvisional?.([]);
        show(null);
        FX.fill(status, FX.dot("idle"), data.partial ? "部分來源無法讀取，請稍後重試。" : "近一週尚無已收盤的報價。");
        return;
      }
      plot.hidden = false;
      const pending = bars.some((b) => b.provisional);
      const note = (pending ? "含工作站暫報" : "僅顯示正式報價") + (data.partial ? " · 部分報價待核實" : "");
      FX.fill(status, FX.dot(data.partial ? "warn" : pending ? "run" : "ok"), note);
      byTime = new Map(bars.map((b) => [b.time, b]));
      if (!chart) {
        ({ chart, candles: series } = FX.candleChart(plot, {
          priceLineVisible: false, priceFormat: { type: "price", precision: digits, minMove: 10 ** -digits },
        }));
        markProvisional = FX.barFlags(chart, FX.cssVar("--history-provisional", "#bd97ff"));
        chart.subscribeCrosshairMove((p) => show(byTime.get(p.time) || last));
      }
      series.setData(bars);
      markProvisional(bars.filter((b) => b.provisional));
      show(last);
    }
    async function refresh() {
      clearTimeout(timer);
      retry.disabled = true;
      try {
        const data = await FX.get("/api/data/recent?symbol=" + encodeURIComponent(sym),
          { token: true, signal: control.signal });
        if (dialog.open) display(data);
      } catch {
        if (dialog.open) FX.fill(status, FX.dot("warn"), last ? "更新受阻，仍顯示上次報價。" : "暫時無法讀取行情。");
      } finally {
        retry.disabled = false;
        if (dialog.open) timer = setTimeout(refresh, 60000);
      }
    }
    dialog.addEventListener("close", () => {
      dispose();
      if (trigger.isConnected) trigger.focus();
    }, { once: true });
    document.body.appendChild(dialog);
    dialog.showModal();
    plot.hidden = true;
    FX.fill(status, FX.loading());
    refresh();
    return () => { if (dialog.open) dialog.close(); };
  }

  function instrument({ sym, feed, history, check, action, liveCollecting, collectionState, preview }) {
    const items = action ? [history, check] : [feed, history, check];
    const pending = collectionState ? collectionState !== "receiving" : feed.tone !== "ok" && feed.label !== "降級";
    const closed = collectionState ? collectionState === "closed" : feed.label === "休市";
    const title = "查看 " + sym + " 近期行情";
    const symbol = preview ? h("button.history-symbol", { type: "button", title, "aria-label": title,
      "aria-haspopup": "dialog", onclick: (e) => preview(sym, e.currentTarget) }, sym,
      svg("svg", { width: 15, height: 15, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true },
        svg("path", { d: "M1 12l4-5 4 3 6-8M10 2h5v5", stroke: "currentColor", "stroke-width": 1.5 }))) : sym;
    return h("article.history-row", { "aria-label": sym },
      h("h3", null, symbol, liveCollecting ? h("span.history-live-tag" + (pending ? ".pending" : ""),
        { title: "已開啟 MT4 實時採集" }, pending ? (closed ? "休市" : "實時待確認") : "實時採集中") : null),
      h("dl", null, items.map(({tone, label, note, issues}, i) => [
        h("dt", null, columns[i + (action ? 1 : 0)]),
        h("dd", null, h("div.history-reading", null, FX.dot(tone), h("strong." + tone, null, label),
          note ? h("span.history-note", null, note) : null), issues ? intervals(sym, issues) : null)
      ])), action);
  }

  function conclusion(rows, tracked) {
    if (tracked) {
      if (!rows.length) return ["idle", "已暫停", "從離線歷史加入品種即可開始更新。"];
      if (rows.some((r) => r.history.tone === "fault" || r.check.tone === "fault"))
        return ["fault", "數據異常", "請核對下方的異常記錄。"];
      if (tracked.running === false) return ["warn", "更新服務未連線", "請檢查研究派工服務。"];
      if (tracked.oanda_auth_failed) return ["fault", "更新受阻", "請檢查 OANDA 行情金鑰，系統會自動重試。"];
      if (rows.some((r) => r.state === "retry")) return ["warn", "更新受阻", "系統會自動重試。"];
      if (rows.some((r) => ["syncing", "backfill", "repairing", "queued"].includes(r.state)))
        return ["run", "自動更新中", "正在追蹤最新行情並回補缺口。"];
      if (rows.some((r) => r.check.issues || r.check.label === "仍有零星缺報價")) return ["warn", "仍有缺口", "有可用報價時會自動補齊。"];
      if (rows.some((r) => r.history.tone === "warn")) return ["run", "自動更新中", "正在等待新收盤的報價。"];
      if (rows.some((r) => r.check.tone === "run")) return ["run", "檢查中", "正在重新核對完整性。"];
      if (rows.some((r) => r.check.tone !== "ok" || r.history.tone !== "ok"))
        return ["idle", "自動更新中", "部分時段仍待核對。"];
      return ["ok", "正常", "行情已更新，無需操作。"];
    }
    const gaps = rows.some((r) => r.check.issues?.some((i) => i.kind === "gap"));
    if (rows.some((r) => r.feed.tone === "fault")) return ["fault", "行情斷線", "請檢查行情連線。"];
    if (rows.some((r) => r.history.tone === "fault")) return ["fault", "歷史數據異常", "請檢查歷史文件。"];
    if (rows.some((r) => r.check.tone === "fault")) return ["fault", "數據異常", "請核對下方的異常記錄。"];
    if (rows.some((r) => r.history.tone === "warn")) {
      return ["warn", "建議更新", gaps ? "可更新近期行情，舊缺口另列於下方。" : "歷史數據尚未補齊。"];
    }
    if (gaps) return ["warn", "有報價缺口", "下方已排除核實的休市時段。"];
    if (rows.some((r) => r.feed.tone === "warn")) return ["warn", "行情需留意", "請檢查行情來源。"];
    if (rows.some((r) => r.check.tone === "warn")) return ["warn", "檢查失敗", "請重新檢查完整性。"];
    if (rows.some((r) => r.check.tone === "run")) return ["run", "檢查中", "正在核對歷史數據。"];
    if (!rows.length || rows.some((r) => r.history.tone === "idle" || r.check.tone === "idle" ||
        (r.feed.tone === "idle" && r.feed.label !== "休市"))) return ["idle", "待確認", "尚有資料待核對。"];
    return ["ok", "正常", "即時追蹤的品種已補齊，無需操作。"];
  }

  FX.views.data = function (main) {
    FX.setTitle("歷史數據");
    let meta, quality, dead = false, qualityTimer, pullTimer, refreshTimer;
    let qualityRequest = 0, updating = false, loading = false, requestedCycle = null;
    const invBox = h("div", null, FX.loading()), qBox = h("div", null, FX.loading());
    const spreadReportBox = h("div", null, FX.loading());
    const feedBox = h("div"), qHead = h("div.toolbar"), msg = h("div");
    const steps = h("div.small.muted", {tabindex: "-1"}), commands = h("div.cmds#data-cmds");
    const pullStatus = h("div.history-progress", { role: "status" });
    const pull = h("button.btn.primary", { type: "button", disabled: true, onclick: startPull, title: "補齊近期行情與 COT，數據變動時自動檢查完整性" },
      svg("svg", { width: 17, height: 17, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
        "stroke-width": 1.8, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": true },
        svg("path", { d: "M20 11a8 8 0 0 0-14-5L3 9m0-5v5h5M4 13a8 8 0 0 0 14 5l3-3m0 5v-5h-5" })),
      "更新行情與 COT");
    const result = h("div.history-result", { role: "status" }, FX.loading("正在檢查數據…"));
    const ledger = h("div.history-ledger");
    const modeStatus = h("div.history-mode-status", {role: "status"});
    const diagnostics = h("details.history-details", null, h("summary", null, "查看底層文件與根數明細"),
      h("section.panel", null, h("div.plate", null, "數據質量"), qHead, msg, qBox),
      h("section.panel", null, h("div.plate", null, "文件與根數"), invBox),
      feedBox, h("section.panel", null, h("div.plate", null, "更新進度"), steps),
      h("section.panel", null, h("div.plate", null, "跨來源點差報告"), spreadReportBox),
      h("section.panel", null, h("div.plate", null, "終端機命令"), commands));
    const liveManageBar = h("div.history-live-nav", null,
      h("a.history-link.history-live-manage", { href: "#/live" }, "管理實時採集品種 →"));
    main.append(h("div.history-page", null,
      h("div.page-head", null, h("h2", null, "歷史數據"), pull),
      pullStatus, modeStatus, h("section.panel.history-health", { "aria-label": "數據健康度" }, result, ledger), liveManageBar, diagnostics));

    const switching = new Set();
    let switchTimer, closePreview;
    function preview(sym, trigger) {
      closePreview?.();
      closePreview = recentDialog(sym, trigger);
    }
    function switchButton(sym, enabled) {
      const text = enabled ? "移至離線" : "加入自動更新";
      return h("button.btn.history-switch", { type: "button", disabled: switching.has(sym) || updating,
        "aria-label": sym + " " + text, "data-focus-key": sym,
        title: enabled ? "停止歷史更新，保留已存資料與實時採集" : "同步開啟實時採集、追到最新並自動補缺，不啟用交易",
        onclick: async () => {
          if (dead || switching.has(sym)) return;
          switching.add(sym);
          renderHealth();
          try {
            await FX.post("/api/data/tracking", { symbol: sym, enabled: !enabled });
            if (!dead) {
              clearTimeout(switchTimer);
              switchTimer = setTimeout(() => FX.clear(modeStatus), 6000);
              FX.fill(modeStatus, FX.dot("ok"), sym + (enabled ? " 已暫停歷史更新，資料已保留。" : " 已加入自動更新，將在背景補齊。"));
              if (meta?.tracking?.symbols?.[sym]) {
                meta.tracking.symbols[sym] = { ...meta.tracking.symbols[sym],
                  enabled: !enabled, state: enabled ? "offline" : "queued" };
                meta.coverage[sym] = enabled ? { state: "archived" } : { state: "unknown" };
              }
              await refresh();
            }
          } catch {
            clearTimeout(switchTimer);
            if (!dead) FX.fill(modeStatus, FX.dot("fault"), sym + " 切換失敗，請稍後重試。");
          } finally {
            switching.delete(sym);
            if (!dead) renderHealth();
          }
        } }, switching.has(sym) ? "處理中…" : text);
    }

    function renderHealth() {
      if (!meta || dead) return;
      const routes = meta.market_feed?.routes || [];
      const symbols = Object.keys(meta.symbols || {});
      const modes = meta.tracking?.symbols;
      const active = (s) => modes?.[s]?.enabled ?? !meta.symbols[s].history_only;
      const health = (sym) => {
        const state = modes?.[sym]?.state;
        const history = coverage(meta.coverage?.[sym], meta.inventory?.[sym]?.M1?.last_source);
        if (meta.tracking?.running !== false && ["syncing", "queued", "backfill"].includes(state) &&
            !["fault", "ok"].includes(history.tone)) {
          history.label = state === "queued" ? "等待更新" : "正在補齊";
          history.tone = "run";
        } else if (state === "retry" && history.tone !== "fault") {
          history.label = "等待重試";
          history.tone = "warn";
        }
        const check = integrity(meta, quality, sym);
        if (state === "repairing" && check.tone !== "fault") {
          check.label = "正在回補缺口";
          check.tone = "run";
        }
        const liveCollecting = Boolean(meta.live_collection?.by_symbol?.[sym]?.enabled);
        return { sym, history, check, state, liveCollecting, action: modes?.[sym]?.can_update ? switchButton(sym, active(sym)) : null };
      };
      const rows = symbols.filter(active).map((sym) => ({
        ...health(sym), preview, collectionState: meta.collection_state ? meta.collection_state[sym] || "unknown" : null,
        feed: quote(routes.find((r) => r.symbol === sym), meta.market_feed?.partial),
      }));
      const saved = symbols.filter((s) => !active(s)).sort().map(health);
      const [tone, label, advice] = conclusion(rows, meta.tracking);
      const check = [...rows, ...saved].some((r) => ["idle", "warn"].includes(r.check.tone) &&
        !["休市待核實", "仍有零星缺報價"].includes(r.check.label) && !r.check.issues && !["missing", "missing_archive"].includes(meta.coverage?.[r.sym]?.state));
      FX.fill(result, h("span.badge." + tone, null, FX.dot(tone), label), h("span.history-advice", null, advice),
        check && quality ? h("button.history-link", { type: "button", onclick: () => {
          diagnostics.open = true;
          qHead.querySelector("button")?.focus();
        } }, "前往完整性檢查") : null,
        quality === null ? h("button.history-link", { type: "button", onclick: () => loadQuality() }, "重試完整性檢查") : null,
        h("span.history-zone", null, FX.tzLabel()));
      const headings = modes ? ["自動更新", "歷史可用", "數據完整性", "管理"] : ["品種", ...columns];
      FX.refreshDetails(ledger, modes ? links(meta) : null,
        rows.length ? h("div.history-columns", { "aria-hidden": "true" },
          headings.map((label) => h("span", null, label))) : null, rows.map(instrument),
        savedGroup(saved, meta));
    }

    function reportTable(records, columns) {
      if (!records.length) return h("p.muted.small", null, "無可用樣本。");
      return FX.sortableTable(columns.map(([key, label, format]) => ({ key, label,
        fmt: (value) => format ? format(value) : (value == null ? "—" : String(value)) })), records, { tableClass: "small" });
    }
    function renderSpreadReports(data) {
      if (dead) return;
      FX.clear(spreadReportBox);
      if (!data.reports.length) {
        spreadReportBox.appendChild(FX.empty("尚無點差報告", "請先執行 fx data spread-report --symbol EURUSD。預設會把 JSON 報告寫到專案根目錄 reports/spread/，每個品種需指定 --symbol。"));
        return;
      }
      const sourceLabel = (v) => ({ archive: "歷史包", oanda: "OANDA", compared: "已比較",
        missing_group: "分組樣本缺失", missing_or_zero_baseline: "歷史基準為零或缺失" })[v] || v || "—";
      for (const report of data.reports) {
        spreadReportBox.append(h("h4", null, report.symbol, h("span.muted.small", null, `　${report.filename}`)),
          h("p.small.muted", null, `報告年份：${(report.years || []).join("、") || "全部可用年份"}　即時來源篩選：${report.live_source || "全部來源"}　依品種交易時段排除休市：${report.session_applied ? "是" : "否"}`),
          h("p.small.muted", null, `點差定義：${report.spread_definition}，單位 pip。歷史基準：${report.archive_baseline_status === "available" ? FX.num(report.archive_pooled_median, 3) + " pip" : "不可用"}`),
          h("p.small.muted", null, `比較規則：${report.comparison_rule}`),
          h("div.grid-2", null,
            h("div", null, h("h5", null, "歷史來源"), reportTable(report.archive, [["source", "來源", sourceLabel], ["year", "UTC 年"], ["spread_n", "點差樣本數"], ["spread_median", "中位數 (pip)", (v) => FX.num(v, 3)], ["spread_p99", "P99 (pip)", (v) => FX.num(v, 3)]])),
            h("div", null, h("h5", null, "實時來源"), reportTable(report.live, [["source", "來源", sourceLabel], ["year", "UTC 年"], ["spread_n", "點差樣本數"], ["spread_median", "中位數 (pip)", (v) => FX.num(v, 3)], ["spread_p99", "P99 (pip)", (v) => FX.num(v, 3)]]))),
          h("h5", null, "與歷史基準比較"), reportTable(report.comparison,
            [["source", "來源", sourceLabel], ["year", "UTC 年"], ["group_median", "分組中位數 (pip)", (v) => FX.num(v, 3)], ["ratio", "基準比值", (v) => v == null ? "—" : String(v)], ["different", "差異超過二倍", (v) => v == null ? "證據不足" : v ? "是" : "否"], ["comparison_status", "狀態", sourceLabel]]),
          ...(report.hints || []).map((hint) => h("p.small.muted", null, hint)), h("hr"));
      }
    }
    function loadSpreadReports() {
      if (dead) return;
      FX.get("/api/data/spread-reports").then(renderSpreadReports).catch((e) => {
        if (dead) return;
        FX.clear(spreadReportBox).appendChild(FX.errorBox("讀取點差報告失敗：" + (e.message || e), loadSpreadReports));
      });
    }
    loadSpreadReports();

    function renderInventory(d) {
      FX.clear(invBox);
      FX.clear(feedBox);
      FX.fill(feedBox, linkDetails(d.connections?.devices),
        d.market_feed && FX.marketFeed ? FX.marketFeed(d.market_feed) : null);
      const repairs = Object.entries(d.tracking?.symbols || {}).flatMap(([s, row]) =>
        (row.repairs || []).map((item) => h("p.small", null, s + " · " + FX.fmtTime(item.start) +
          " – " + FX.fmtTime(item.end) + " · 已補 " + item.added + " 分鐘 · 尚缺 " + item.remaining + " 分鐘　" +
          (item.sources || []).map((x) => SRC[x] || x).join("、"))));
      if (repairs.length) feedBox.append(h("section.panel", null, h("div.plate", null, "自動回補紀錄"), repairs));
      const segLine = h("p.small.muted", { style: { marginTop: 0 } }, "三段分界（左閉右開，UTC）：",
        ...Object.entries(d.segments || {}).map(([k, [a, b]]) => h("span", { style: { marginRight: "12px" } }, h("span.badge.seg-" + k, null, SEG[k]), " ", h("span.mono", null, `${a} 至 ${b || "今"}`))));
      invBox.appendChild(segLine);
      for (const [sym, tfs] of Object.entries(d.inventory || {})) {
        invBox.append(h("h4", null, sym, h("span.muted.small", null, `　一點 = ${d.symbols[sym].pip_size}`)), h("div.table-wrap", null, inventoryTable(sym, tfs, d.timeframes.filter((tf) => !d.symbols[sym].history_only || tf === "M1" || tfs[tf]?.files))));
      }
      invBox.appendChild(h("p.small.muted", null, "保留段（2024 年起）在這裡只有根數和質量統計。近期行情只提供最新 24 小時買價，不開放指定保留段日期。歷史包的 volume 是成交量、OANDA 的是報價次數，不能跨來源比較。"));
      FX.fill(commands, (d.commands || []).map((c) => h("div", null, h("code", null, ".venv/bin/" + c.cmd), h("span", null, c.what))));
    }

    const busy = (state) => ["running", "queued", "already_running"].includes(state);
    const stepLabels = { fxcm_demo02: "家用工作站", fxcm_real03: "辦公室工作站", cot_poll: "COT",
      home_sync: "同步", oanda_history: "歷史數據" };
    const stepStates = { queued: "等候中", running: "更新中", success: "完成", completed: "完成",
      closed: "休市", fresh: "已是最新", partial: "部分完成", error: "失敗", failed: "失敗" };
    function renderSteps(snapshot) {
      const list = snapshot?.steps || [];
      FX.fill(steps, list.length ? list.map((s) => h("div", null, stepLabels[s.id] || s.id, " · ", stepStates[s.state] || s.state)) : "暫無更新紀錄。");
    }
    function schedulePoll(delay) {
      updating = pull.disabled = true;
      FX.fill(pullStatus, FX.dot("run"), "正在更新行情與 COT…");
      clearTimeout(pullTimer);
      pullTimer = setTimeout(poll, delay);
    }
    async function startPull() {
      if (dead || updating || loading) return;
      updating = pull.disabled = true;
      FX.fill(pullStatus, FX.dot("run"), "正在送出更新…");
      try {
        const reply = await FX.post("/api/operations/pull", {});
        if (dead) return;
        if (reply.accepted === false) throw new Error();
        if (reply.state !== "already_running") requestedCycle = reply.cycle_id;
        renderSteps(reply.status);
        schedulePoll(1500);
      } catch {
        if (dead) return;
        updating = pull.disabled = false;
        FX.fill(pullStatus, FX.dot("fault"), "更新未能送出，請稍後重試。");
      }
    }
    async function poll() {
      if (dead) return;
      try {
        const { pull: snapshot } = await FX.get("/api/operations");
        if (dead) return;
        if (!snapshot?.state) throw new Error();
        renderSteps(snapshot);
        if (busy(snapshot.state)) return schedulePoll(3000);
        const historyDone = snapshot.state === "completed" || (snapshot.state === "completed_with_errors" &&
          snapshot.steps?.some((step) => step.id === "oanda_history" && ["completed", "success"].includes(step.state)));
        const recheck = historyDone && requestedCycle && snapshot.cycle_id === requestedCycle;
        requestedCycle = null;
        const labels = { completed: "更新完成。", completed_with_errors: "部分更新失敗。",
          interrupted: "更新中斷，請重試。", failed: "更新失敗，請重試。", quiesced: "更新已暫停。" };
        const done = snapshot.state === "completed";
        FX.fill(pullStatus, FX.dot(done ? "ok" : "warn"), labels[snapshot.state] || "無法確認更新結果。",
          done ? null : h("button.history-link", { type: "button", onclick: () => {
            diagnostics.open = true;
            steps.focus();
          } }, "查看更新進度"));
        updating = false;
        refresh(recheck);
      } catch {
        if (dead) return;
        FX.fill(pullStatus, FX.dot("warn"), "暫時查不到進度，正在重試…");
        pullTimer = setTimeout(poll, 5000);
      }
    }

    async function refresh(recheck = false) {
      if (dead || loading || updating) return;
      clearTimeout(refreshTimer);
      loading = true;
      pull.disabled = true;
      try {
        const request = FX.get("/api/data");
        quality = undefined;
        loadQuality(recheck === true);
        const d = await request;
        if (dead) return;
        meta = d;
        renderHealth();
        renderSteps(d.pull);
        if (busy(d.pull?.state)) schedulePoll(1500);
        renderInventory(d);
        if (quality) renderQuality(quality);
      } catch (e) {
        if (dead) return;
        meta = null;
        FX.clear(ledger);
        FX.fill(result, FX.dot("idle"), "暫時無法讀取數據狀態。",
          h("button.history-link", { type: "button", onclick: refresh }, "重試"));
        FX.fill(invBox, FX.errorBox(e.message, refresh));
      } finally {
        loading = false;
        pull.disabled = updating;
        const running = meta?.tracking?.running !== false && (quality?.stale && meta?.tracking?.running ||
          Object.values(meta?.tracking?.symbols || {}).some((s) =>
            ["syncing", "queued", "backfill", "repairing"].includes(s.state)));
        // 平時在分鐘收盤後留出下載與重檢的時間，避免每次剛好讀到上一分鐘。
        const nextCheck = meta?.tracking?.running ? Math.max(6000, 60000 - ((Date.now() - 15000) % 60000)) : 60000;
        if (!dead && !updating) refreshTimer = setTimeout(refreshVisible, running ? 6000 : nextCheck);
      }
    }
    function refreshVisible() {
      if (dead || document.hidden) return;
      if (!diagnostics.open) refresh();
      else {
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(refreshVisible, 60000);
      }
    }

    function recalc(btn) {
      if (btn.disabled) return;
      btn.disabled = true;
      FX.clear(msg);
      FX.post("/api/data/quality", {}).then(() => {
        if (dead) return;
        FX.refreshStatus();
        loadQuality();
      }).catch((e) => { msg.appendChild(FX.errorBox(e.message)); btn.disabled = false; });
    }
    async function loadQuality(recheck = false) {
      if (dead) return;
      const request = ++qualityRequest;
      clearTimeout(qualityTimer);
      try {
        const q = await FX.get("/api/data/quality");
        if (dead || request !== qualityRequest) return;
        // 只在本頁發起的更新成功後補跑已失效的檢查。首次載入與旁觀其他更新均只讀。
        if (recheck === true && q.state !== "running" && (q.stale || !q.result)) {
          await FX.post("/api/data/quality", {});
          if (dead || request !== qualityRequest) return;
          return loadQuality();
        }
        quality = q;
        if (meta && !loading) renderQuality(q);
        if (q.state === "running") qualityTimer = setTimeout(loadQuality, 1500);
      } catch (e) {
        if (dead || request !== qualityRequest) return;
        quality = null;
        FX.clear(qHead);
        FX.fill(qBox, FX.errorBox(e.message, loadQuality));
      }
      if (!loading) renderHealth();
    }
    function renderQuality(q) {
      const running = q.state === "running";
      const btn = h("button.btn" + (q.result ? "" : ".primary"), { type: "button", disabled: running, onclick: () => recalc(btn), title: "只讀數據文件做統計，不改任何數據；保留段也只算根數、缺口、點差" }, running ? "計算中…" : "重新計算");
      FX.fill(qHead,
        running ? h("span.badge.run", null, FX.dot("run"), "正在計算 " + (q.progress || "")) :
          q.computed_at ? h("span", null, "上次計算 ", h("b.mono", null, FX.fmtTime(q.computed_at)), h("span.muted", null, `（${FX.ago(q.computed_at)}）`)) : h("span.muted", null, "還沒有算過。"),
        q.stale && !running ? h("span.badge.warn", { title: "數據文件在上次計算之後改過" }, "數據已變，結果是舊的") : null,
        q.state === "failed" ? h("span.badge.fault", { title: q.error || "" }, "上次計算失敗") : null,
        h("span.grow"), btn);
      FX.clear(msg);
      if (q.state === "failed" && q.error) msg.appendChild(FX.errorBox("計算失敗：" + q.error));
      if (running && !q.result) { FX.clear(qBox).appendChild(FX.loading("正在計算，通常幾秒到一分鐘…")); return; }
      FX.clear(qBox);
      if (!q.result) { qBox.appendChild(FX.empty("還沒有質量統計", "點右上角「重新計算」：逐年統計缺口、點差、異常根數。只讀數據，不改數據。")); return; }
      const res = q.result, segs = meta?.segments || {};
      qBox.appendChild(h("p.small.muted", { style: { marginTop: "4px" } },
        `按品種和來源排除已確認休市，交易時段內連續缺報價超過 ${res.gap_minutes} 分鐘才計為缺口。待核實時段另列，跨年缺口按恢復報價的年份計一次。`));
      const charts = h("div.grid-2", { style: { margin: "8px 0 4px" } });
      for (const [sym, r] of Object.entries(res.symbols)) {
        if (r.summary) {
          const pending = (r.audit || []).filter((item) => item.status === "review");
          qBox.append(h("p.small", null, h("b.mono", null, sym), "　已排除 " + r.summary.closed + " 段 · 待核實 " +
            r.summary.review + " 段 · 缺報價 " + r.summary.gaps + " 段"));
          if (pending.length) qBox.append(h("details.history-review", null,
            h("summary", null, sym + " 待核實區間"),
            h("div.history-ranges", { tabindex: "0" }, pending.map((item) => h("p.small", null,
              (SRC[item.source] || (item.source === "unknown" ? "來源待核實" : item.source)) + " · " + FX.fmtTime(item.start) + " – " + FX.fmtTime(item.end),
              item.events?.length ? " · " + item.events.join("、") : "")))));
        }
        charts.appendChild(h("div", null, h("h4", { style: { marginTop: 0 } }, sym + " 每年點差中位數",
          h("span.muted.small", null, sym === "XAUUSD" ? "　（點，1 點 = 0.01 美元）" : "　（點）")),
        spreadChart(sym, r.years, segs, r.pip_size)));
      }
      qBox.append(charts, h("div.legend-row", null, ["tune", "validate", "holdout"].map((k) => h("span", null, h("span.swatch", { style: { background: `var(--seg-${k})` } }), SEG[k]))));
      for (const [sym, r] of Object.entries(res.symbols)) {
        qBox.append(h("h4", null, sym + " 按段"), h("div.table-wrap", null, segTable(r.segments, r.pip_size)),
          h("details", null, h("summary.small", { style: { cursor: "pointer", margin: "6px 0" } }, sym + " 按年明細"), h("div.table-wrap", null, yearTable(r.years, segs))));
      }
    }
    function onTz() {
      renderHealth();
      if (meta) renderInventory(meta);
      if (quality) renderQuality(quality);
    }
    refresh();
    document.addEventListener("fx-tz", onTz);
    document.addEventListener("visibilitychange", refreshVisible);
    return { destroy() {
      dead = true;
      closePreview?.();
      clearTimeout(switchTimer);
      clearTimeout(qualityTimer);
      clearTimeout(pullTimer);
      clearTimeout(refreshTimer);
      document.removeEventListener("fx-tz", onTz);
      document.removeEventListener("visibilitychange", refreshVisible);
    } };
  };
})();
