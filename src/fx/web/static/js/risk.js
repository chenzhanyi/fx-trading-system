/* Read-only account risk history and recorded decision evidence. */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const STATE = {
    disabled: ["已合併但停用", "idle"], missing: ["尚無模擬資料", "idle"],
    stale: ["資料過舊", "warn"], normal: ["正常", "ok"],
  };
  const RESERVATION_STATE = { open: "有效預約", unknown: "狀態待確認", consumed: "已轉為持倉", released: "已釋放" };
  const DECISION_PHASE = { reserved: "已預約", filled: "已處理成交，待確認", acknowledged: "已確認" };
  const decisionPhase = (value) => Object.hasOwn(DECISION_PHASE, value) ? DECISION_PHASE[value] : value;
  const SIZING = { signal_lots: "照抄各管道自己的手數", shared_equity: "按共用總資金換算" };
  const sizingText = (mode) => mode ? SIZING[mode] || "未知方式" : "未記錄";
  const DIRECTION = { long: "做多", short: "做空" };
  const lotsText = (v) => v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? "—" : FX.num(Number(v), 2) + " 手";
  function lotsPair(lots) {
    if (!lots) return null;
    return `管道 ${lotsText(lots.pipeline)} → 帳戶 ${lotsText(lots.account)}`;
  }
  function capitalPanel(s) {
    const scheduled = s.scheduled_sizing;
    const note = s.sizing_mode === "shared_equity"
      ? "所有納入的影子管道共用這一筆資金。按風險比例下單的管道，開倉手數按「帳戶淨值 ÷ 該管道當時自身資金」等比換算，向下取到手數步長，低於最小手就不開；固定手數的管道照舊。部分平倉、平倉與盈虧按同一比例計入帳戶。"
      : "所有納入的影子管道共用這一筆資金的風控上限；開倉手數目前照抄各管道自己的手數。";
    return h("section.panel.risk-evidence.risk-capital", null, h("h3", null, "共用總資金"),
      h("dl.risk-kv", null,
        h("dt", null, "目前淨值／初始資金"), h("dd", null, h("span.mono", null, `${show(s.equity)} ／ ${show(s.initial_balance)}`)),
        h("dt", null, "手數換算方式"), h("dd", null, sizingText(s.sizing_mode)),
        scheduled ? h("dt", null, "已排定的下一版") : null,
        scheduled ? h("dd", null, `第 ${scheduled.version} 版自 ${scheduled.effective_from ? FX.fmtTime(scheduled.effective_from, "sec") : "未記錄"} 起：${sizingText(scheduled.sizing_mode)}`) : null),
      h("p.small.muted", null, note));
  }
  function positionLotsPanel(rows) {
    const items = Array.isArray(rows) ? rows : [];
    return h("section.panel.risk-evidence.risk-position-lots", null, h("h3", null, "持倉手數（管道 → 帳戶）"),
      items.length ? h("ul.risk-reasons", null, ...items.map((r) => h("li", null,
        h("b", null, r.channel || "通道未知"), " · ", r.symbol || "—", " · ", DIRECTION[r.direction] || "—", " · ",
        h("span.mono", null, lotsPair(r)))))
        : h("p.small.muted", null, "目前沒有持倉"));
  }
  const LABELS = {
    state: "狀態", label: "狀態標籤", reason_code: "原因代碼", next_action: "下一步",
    as_of: "資料時間", freshness_age_seconds: "資料年齡（秒）", stale: "過舊",
    equity: "淨值", realized_equity: "已實現淨值", peak_equity: "淨值峰值",
    day_start_equity: "日初淨值", open_risk_usd: "未平倉風險（USD）",
    positions: "持倉快照", orders: "委託快照", quotes: "報價快照", market_quote: "報價快照",
    reservations: "預約記錄", current_reservations: "目前有效預約",
    historical_reservations: "歷史預約記錄", reservation: "預約狀態",
    config_version: "風控設定版本", config_hash: "風控設定雜湊",
    decision_id: "判定編號", id: "判定編號", channel: "通道", signal_id: "訊號編號", input_hash: "輸入雜湊",
    event_ns: "事件時間", phase: "階段", first_reason: "首要原因", reasons: "全部原因",
    actual: "已記錄實際值", limit: "已記錄限制值", pre_risk: "判定前風險", post_risk: "判定後風險",
  };
  const show = (v) => v === null || v === undefined || v === "" ? "—" : typeof v === "boolean" ? (v ? "是" : "否") : String(v);
  const reasonText = (value) => FX.reasonLabel(value, value);
  const labelOf = (k) => LABELS[k] || String(k).replaceAll("_", " ");
  function eventTime(ns) {
    if (ns === null || ns === undefined || ns === "") return "—";
    const n = Number(ns);
    return Number.isFinite(n) ? FX.fmtTime(n / 1e9, "sec") : "—";
  }
  function valueNode(key, value, depth) {
    if (value instanceof Node) return value;
    if (value === null || value === undefined || value === "") return h("span.muted", null, "未記錄");
    if (Array.isArray(value)) {
      if (!value.length) return h("span.muted", null, "無項目");
      return h("details.risk-nested", null, h("summary", null, `${value.length} 項`), h("div.risk-nested-body", null,
        ...value.map((item, i) => h("div.risk-nested-row", null, h("b", null, String(i + 1)), valueNode(String(i + 1), item, (depth || 0) + 1)))));
    }
    if (typeof value === "object") {
      const entries = Object.entries(value);
      if (!entries.length) return h("span.muted", null, "空" );
      if ((depth || 0) > 3) return h("code.risk-code", null, JSON.stringify(value));
      return h("details.risk-nested", null, h("summary", null, `${entries.length} 個欄位`), h("dl.risk-kv.risk-nested-body", null,
        ...entries.flatMap(([k, v]) => [h("dt", null, labelOf(k)), h("dd", null, valueNode(k, v, (depth || 0) + 1))])));
    }
    return h(typeof value === "number" ? "span.mono" : "span", { class: key === "config_hash" ? "risk-code" : undefined }, show(value));
  }
  function kvPanel(title, pairs, className = "") {
    const rows = pairs.filter(([, v]) => v !== undefined);
    return h("section.panel.risk-evidence" + (className ? "." + className : ""), null, h("h3", null, title), rows.length
      ? h("dl.risk-kv", null, ...rows.flatMap(([label, value]) => [h("dt", null, label), h("dd", null, valueNode(label, value, 0))]))
      : h("p.small.muted", null, "沒有已記錄項目"));
  }
  function statePanel(account) {
    const s = account || {};
    const label = s.state === "normal" ? FX.stateLabel("fresh") : s.label || FX.stateLabel(s.state);
    const card = h("section.panel.risk-state-panel.risk-freshness", { "data-state": s.state || "unknown" },
      h("div.risk-state-line", null, h("strong", null, "資料新鮮度"), FX.stateBadge(s.state || "unknown", { label, title: s.reason_code || "資料新鮮度" })),
      h("p.small.muted", null, s.reason_code ? reasonText(s.reason_code) : "新鮮度未知"),
      s.next_action ? h("p.small.muted", null, s.next_action) : null,
      s.owner ? h("p.small.muted", null, "負責：" + s.owner) : null,
      s.as_of ? h("p.small.muted", null, "狀態時間 " + FX.fmtTime(s.as_of, "sec")) : null,
      s.freshness_age_seconds !== null && s.freshness_age_seconds !== undefined ? h("p.small.muted", null, "資料年齡約 " + FX.num(s.freshness_age_seconds, 0) + " 秒") : null);
    return card;
  }
  function reservationView(items, historical = false) {
    const rows = Object.entries(items || {});
    if (!rows.length) return h("span.muted", null, "無項目");
    return h("details.risk-nested", null,
      h("summary", null, `${rows.length} 筆${historical ? "歷史預約" : "目前預約"}`),
      h("div.risk-nested-body", null, ...rows.map(([id, item]) => h("div.risk-nested-row", null,
        h("b.mono", null, id), " · ", historical && item.state === "open" ? "上次觀測仍有效" : RESERVATION_STATE[item.state] || "狀態未知",
        historical && item.state === "open" ? "（目前狀態待確認）" : null,
        historical && item.state === "unknown" ? "（狀態不明；未確認已釋放）" : null,
        item.symbol ? " · " + item.symbol : "",
        item.created_ns ? " · " + eventTime(item.created_ns) : ""))));
  }
  function operationState(snapshot) {
    const s = snapshot || {};
    if (s.halted === true) return ["halted", "已停止入場"];
    if (s.daily_locked === true) return ["daily_locked", "日內鎖定"];
    if (s.manual_mode === "halted") return ["halted", "人工停入場"];
    if (s.manual_mode === "reduce_only") return ["waiting", "人工只減倉"];
    if (s.ready === false) return ["waiting", "尚未就緒"];
    if (s.ready === true) return ["ready", "可受理"];
    return ["unknown", "狀態未知"];
  }
  function reasonsBlock(first, all, labels) {
    const rows = Array.isArray(all) ? all : [];
    return h("section.panel.risk-evidence", null, h("h3", null, "判定原因"),
      first ? h("div.risk-reason-first", null, h("b", null, "首要原因　"), first) : h("p.small.muted", null, "沒有首要原因記錄"),
      rows.length ? h("details", null, h("summary.small", { style: { cursor: "pointer", marginTop: "8px" } }, `查看全部 ${rows.length} 項原因`),
        h("ul.risk-reasons", null, ...rows.map((reason, index) => h("li", null, typeof reason === "object" ? valueNode("reason", reason, 0) : labels?.[index] || reasonText(reason))))) : null);
  }
  function actualLimit(actual, limit) {
    if (actual === "未留證" || limit === "未留證" || actual === null || actual === undefined || actual === "" || limit === null || limit === undefined || limit === "") return h("span.muted", null, "未留證");
    const evidence = (v) => v && typeof v === "object" && Object.prototype.hasOwnProperty.call(v, "value")
      ? h("span.mono", null, String(v.value), v.unit ? " " + v.unit : "") : valueNode("evidence", v, 0);
    return h("div.risk-pair", null, h("span", null, "實際值　", evidence(actual)), h("span", null, "限制值　", evidence(limit)));
  }

  FX.views.risk = function (main) {
    FX.setTitle("帳戶風控");
    const root = h("div.risk-page");
    const heading = h("div.page-head", null, h("div", null, h("h2", null, "帳戶風控"),
      h("div.sub", null, "檢視已記錄的帳戶狀態與風控判定證據。")));
    const banner = h("div.risk-banner", null, h("span.badge.idle", null, "唯讀"), h("span", null, "本頁不會觸發任何風控計算"),
      h("button.btn", { type: "button", style: { marginLeft: "auto" }, onclick: () => { loadCompareReports(); load(page); } }, "重新整理"));
    const reportsPanel = h("section.panel.risk-compare-reports", null,
      h("div.risk-list-head", null, h("div", null, h("h3", null, "固定快照比對報告"),
        h("p.small.muted", null, "此處列出已保存的固定快照比對報告。"))),
      h("div.risk-compare-list", null, h("p.small.muted", null, "讀取已保存報告…")));
    const reportList = reportsPanel.lastChild;
    const stateHost = h("div.risk-overview"), snapHost = h("div.risk-evidence-grid"), listPanel = h("section.panel", null,
      h("div.risk-list-head", null, h("div", null, h("h3", null, "已記錄判定"), h("p.small.muted", null, "展開單筆判定可查看完整原因、判定前後風險與輸入雜湊。"))),
      h("div.risk-list")), listHost = listPanel.lastChild, pager = h("div.risk-pagination");
    root.append(heading, banner, stateHost, snapHost, reportsPanel, listPanel, pager); main.appendChild(root);
    const PAGE_SIZE = 25;
    let dead = false, generation = 0, page = 1, totalPages = 0;
    const pendingDetails = new Set(), loadedDetails = new Set();

    async function loadCompareReports() {
      try {
        const body = await FX.get("/api/risk/account/compare-reports");
        if (dead) return;
        const rows = body.reports || [];
        FX.clear(reportList);
        if (!rows.length) {
          reportList.appendChild(h("div.empty", null, h("b", null, "目前沒有已保存的比對報告"),
            "將 Account.compare 輸出的 JSON 放入 reports/risk/compare 後，重新載入本頁即可查看。"));
          return;
        }
        for (const row of rows) {
          const advanced = row.status === "advanced";
          const label = row.status_label || "證據不足";
          const compared = row.status === "compared";
          const result = compared ? (row.equal ? "一致" : "不一致") : "";
          const evidence = [
            ["結果", result || "未記錄"],
            ["報告版本", row.version ?? "未記錄"], ["風控設定版本", row.config_version ?? "未記錄"],
            ["快照識別", row.snapshot_id ?? "未記錄"], ["輸入雜湊", row.input_hash ?? "未記錄"],
            ["設定雜湊", row.config_hash ?? "未記錄"], ["快照截止事件", row.end_event_id ?? "未記錄"],
            ["比對結束時的最新事件", row.latest_event_id ?? "未記錄"],
          ];
          const card = h("article.risk-compare-row", { "data-status": row.status || "insufficient" },
            h("div.risk-compare-title", null, h("b", null, row.filename || "未命名報告"),
              FX.stateBadge(advanced ? "warn" : compared ? (row.equal ? "ok" : "warn") : "unknown", { label })),
            advanced ? h("p.small.risk-compare-advanced", null, "快照之後資料已推進，報告可能不再對應目前帳本。", row.message ? " " + row.message : "") : null,
            !advanced && row.message ? h("p.small.muted", null, row.message) : null,
            h("dl.risk-kv", null, ...evidence.flatMap(([key, value]) => [h("dt", null, key), h("dd", null, valueNode(key, value, 0))])),
            row.mismatch_count ? h("details", null, h("summary", null, `差異欄位 ${row.mismatch_count} 項`),
              h("ul.risk-reasons", null, ...(row.mismatch_fields || []).map((field) => h("li", null, field)))
            ) : null);
          reportList.appendChild(card);
        }
      } catch (e) {
        if (!dead) FX.fill(reportList, h("p.small.muted", null, "已保存比對報告未載入：" + e.message));
      }
    }
    loadCompareReports();

    function renderDecisionDetail(details) {
      const d = details && details.decision;
      if (!d) return h("p.small.muted", null, "沒有收到判定詳情。");
      const meta = [
        ["判定時間", eventTime(d.event_ns)], ["通道", d.channel], ["階段", decisionPhase(d.phase)], ["訊號編號", d.signal_id],
        ["風控設定版本", d.config_version], ["風控設定雜湊", d.config_hash], ["輸入雜湊", d.input_hash],
      ];
      const items = [kvPanel("判定記錄", meta.map(([k, v]) => [k, v])),
        reasonsBlock(d.first_reason_label || (d.first_reason ? reasonText(d.first_reason) : null), d.reasons, d.reason_labels),
        kvPanel("手數", d.lots ? [["管道手數", lotsText(d.lots.pipeline)], ["帳戶手數", lotsText(d.lots.account)],
          ["換算方式", sizingText(d.lots.sizing_mode)],
          ...(d.lots.account_equity !== undefined && d.lots.account_equity !== null ? [["換算時帳戶淨值", d.lots.account_equity]] : []),
          ...(d.lots.pipeline_balance !== undefined && d.lots.pipeline_balance !== null ? [["管道當時自身資金", d.lots.pipeline_balance]] : []),
          ...(d.lots.pipeline_pnl_usd !== undefined && d.lots.pipeline_pnl_usd !== null ? [["管道已實現盈虧（USD）", d.lots.pipeline_pnl_usd], ["計入帳戶的盈虧（USD）", d.lots.account_pnl_usd]] : [])] : []),
        kvPanel("判定前風險", Object.entries(d.pre_risk || {}).map(([k, v]) => [labelOf(k), v])),
        kvPanel("判定後風險", Object.entries(d.post_risk || {}).map(([k, v]) => [labelOf(k), v])),
        kvPanel("行情與預約記錄", [["報價快照", d.market_quote], ["已記錄的預約狀態", d.reservation]])];
      items.push(kvPanel("已記錄限制證據", [["實際值／限制值", actualLimit(d.actual, d.limit)]]));
      return h("div.risk-decision-content", null, h("div.risk-evidence-grid", null, items));
    }
    async function loadDetail(key, details, content) {
      if (dead || !key || loadedDetails.has(key) || pendingDetails.has(key)) return;
      const token = generation;
      pendingDetails.add(key);
      FX.fill(content, h("p.small.muted", null, "讀取已保存的判定詳情…"));
      try {
        const body = await FX.get("/api/risk/account/decision/" + encodeURIComponent(key));
        if (dead || token !== generation || !details.isConnected) return;
        FX.fill(content, renderDecisionDetail(body));
        loadedDetails.add(key);
      } catch (e) {
        if (dead || token !== generation || !details.isConnected) return;
        FX.fill(content, FX.errorBox(e.message, () => loadDetail(key, details, content)));
      } finally {
        pendingDetails.delete(key);
      }
    }
    function renderRows(items) {
      FX.clear(listHost);
      const rows = items || [];
      if (!rows.length) {
        listHost.appendChild(h("div.empty", null, h("b", null, "目前沒有已記錄判定"), "這個頁面只顯示已持久化的判定記錄。"));
        return;
      }
      rows.forEach((row) => {
        const id = row.decision_id || row.id;
        const key = String(id ?? "");
        const state = STATE[row.state] || [row.state_label || "已記錄", "idle"];
        const phase = row.phase ? " · " + decisionPhase(row.phase) : "";
        const summary = h("summary", null,
          h("span.risk-decision-title", null, h("b.mono", null, key || "判定"), " · ", row.channel || "通道未知", phase,
            row.lots ? h("span.small.mono", null, " · " + lotsPair(row.lots)) : null,
            h("span.risk-first-reason", null, row.first_reason_label || (row.first_reason ? reasonText(row.first_reason) : "未記錄首要原因"))),
          FX.stateBadge(row.state || "unknown", { label: state[0] }),
          h("span.small.muted", null, eventTime(row.event_ns)));
        const content = h("div.risk-decision-content", null, h("p.small.muted", null, "讀取已保存的判定詳情…"));
        const details = h("details.risk-decision", null, summary, content);
        details.addEventListener("toggle", () => { if (details.open) loadDetail(key, details, content); });
        listHost.appendChild(details);
      });
    }
    function renderPager() {
      const prev = h("button.btn", { type: "button", disabled: page <= 1, onclick: () => load(page - 1) }, "上一頁");
      const next = h("button.btn", { type: "button", disabled: page >= totalPages, onclick: () => load(page + 1) }, "下一頁");
      FX.fill(pager, prev, h("span.risk-pagination-label", null, totalPages ? `第 ${page}／${totalPages} 頁 · 共 ${FX.num(currentTotal, 0)} 筆` : "沒有分頁資料"), next);
    }
    let currentTotal = 0;
    async function load(nextPage) {
      const token = ++generation;
      page = Math.max(1, nextPage || 1);
      pendingDetails.clear(); loadedDetails.clear();
      FX.fill(stateHost, h("section.panel", null, h("div.loading", null, "讀取帳戶風控記錄…")));
      FX.fill(snapHost);
      FX.fill(listHost, h("div.loading", null, "讀取判定記錄…"));
      FX.fill(pager);
      try {
        const body = await FX.get(`/api/risk/account?page=${page}&page_size=${PAGE_SIZE}`);
        if (dead || token !== generation) return;
        const account = body.account || {};
        const initialSnapshot = body.snapshot || {};
        const op = operationState(initialSnapshot);
        FX.fill(stateHost, statePanel(account),
          kvPanel(account.state === "normal" ? "入場作業狀態" : "上次記錄的作業狀態（資料新鮮度不足）",
            [[account.state === "normal" ? "目前狀態" : "上次觀測", FX.stateBadge(op[0], { label: op[1] })],
              ["已就緒", initialSnapshot.ready], ["已停止", initialSnapshot.halted], ["日內鎖定", initialSnapshot.daily_locked]], "risk-operation-state"));
        const s = body.snapshot || {};
        const mainMetrics = h("div.risk-metrics", null,
          ...[["帳戶淨值", s.equity], ["已實現淨值", s.realized_equity], ["淨值峰值", s.peak_equity], ["日初淨值", s.day_start_equity], ["未平倉風險（USD）", s.open_risk_usd]].map(([label, value]) => h("div.risk-metric", null, h("span", null, label), h("b", null, show(value)))));
        const topState = stateHost.firstElementChild;
        if (topState) topState.appendChild(mainMetrics);
        FX.fill(snapHost,
          capitalPanel(s),
          positionLotsPanel(s.position_lots),
          kvPanel("風控設定", [["風控設定版本", s.config_version], ["風控設定雜湊", s.config_hash]]),
          kvPanel("市場與持倉快照", [["持倉快照", s.positions], ["委託快照", s.orders], ["報價快照", s.quotes],
            ["資料新鮮期間內的有效預約", reservationView(s.current_reservations)],
            ["歷史預約記錄", reservationView(s.historical_reservations, true)]]));
        const decisionSet = body.decisions || {};
        currentTotal = Number(decisionSet.total) || 0;
        page = Number(decisionSet.page) || page;
        totalPages = Number(decisionSet.pages) || 0;
        renderRows(decisionSet.items || []);
        renderPager();
      } catch (e) {
        if (dead || token !== generation) return;
        FX.fill(stateHost, FX.errorBox(e.message, () => load(page)));
        FX.fill(listHost, h("p.small.muted", null, "判定列表未載入。"));
        FX.fill(pager);
      }
    }
    load(1);
    return () => { dead = true; generation++; };
  };
})();
