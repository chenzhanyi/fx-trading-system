/* 策略篩選：任務中心、批次排隊、單策略結果。 */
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
  const ST = { pass: ["通過", "ok"], fail: ["不通過", "neg"], unchecked: ["未查", "muted"], not_run: ["未跑", "muted"],
    pending_cohort: ["待批次裁定", "warn"], batch_cancelled: ["批次已取消", "muted"], redundant: ["冗餘", "muted"],
    candidate: ["候選", "ok"], statistical_fail: ["統計未通過", "neg"],
    not_reached: ["未到此項", "muted"], not_applicable: ["不適用", "muted"] };
  const stText = (s) => (ST[s] || [s])[0];
  const stCell = (s) => h("span." + ((ST[s] || [])[1] || "muted"), null, stText(s));
  const pips = (x) => (x === null || x === undefined ? "—" : FX.pips(x, true) + " 點");
  const v2GateName = (id) => ({ A1: "雙重重抽樣下界", A2: "成本壓力", A3: "年份與盈利集中度",
    A5: "驗證段（第二批）", A4: "相關性去重", correlation: "相關性去重", "1": "調參段樣本與下界", "2": "基準期望",
    "3": "成本壓力", "4": "參數鄰域", "5": "驗證段" })[id] || "篩選條件";

  function freezeBadge(fz) {
    const cls = fz.status === "frozen" ? "span.badge.frozen" : fz.status === "mismatch" ? "span.badge.fault" : "span.badge.idle";
    return h(cls, null, fz.label);
  }
  function corrText(r) {
    if (r.ruleset_id === "two_round_v2") {
      if (r.cohort_status === "batch_cancelled") return "批次已取消";
      return r.correlation?.label || (r.cohort_status === "pending_cohort" ? "待整組相關性裁定" : "—");
    }
    if (!r.passed) return "—";
    return r.correlation ? r.correlation.label : "還沒比較";
  }
  function stale(r) {
    return r.record_state === "stale" ? h("div.small.neg", null, `記錄是 v${r.record_version} 的，與現在的策略不符，需重新篩選`) : null;
  }

  const HISTORY_WARNING = "僅顯示已使用的開發／調參區間；不含保留段。";
  const REPLAY_WARNING = "未保存逐筆結果；依相同凍結與設定重新計算。";
  const UNAVAILABLE_WARNING = "無法確認凍結版本與實際計算完全一致，圖表不可用。";
  const SCREEN_INTENT_WARNING = "圖示用於理解結果；修改策略須升版本並計入家族與多重比較，不得為通過門檻調參。";
  const HOLDOUT_KEY = /holdout|validation|validate/i;
  function hasForbiddenHistoryKey(value, depth = 0) {
    if (!value || typeof value !== "object" || depth > 8) return false;
    return Object.entries(value).some(([key, child]) => HOLDOUT_KEY.test(key) || hasForbiddenHistoryKey(child, depth + 1));
  }
  function historyTime(value, period) {
    if (typeof value !== "string") return false;
    const t = Date.parse(value), start = Date.parse(period.start), end = Date.parse(period.end_exclusive);
    return Number.isFinite(t) && t >= start && t < end;
  }
  function historyGroupInside(value, grain, period) {
    if (typeof value !== "string" || (grain === "month" ? !/^\d{4}-\d{2}$/.test(value) : !/^\d{4}$/.test(value))) return false;
    const parts = value.split("-"), year = Number(parts[0]), month = parts.length > 1 ? Number(parts[1]) : 1;
    if (!Number.isInteger(year) || year < 1 || !Number.isInteger(month) || month < 1 || month > 12) return false;
    const start = Date.UTC(year, month - 1, 1), end = grain === "month"
      ? Date.UTC(year, month, 1) : Date.UTC(year + 1, 0, 1);
    return start < Date.parse(period.end_exclusive) && end > Date.parse(period.start);
  }
  function validHistoryChart(data, code) {
    if (!data || typeof data !== "object" || data.code !== code) return { ok: false, reason: "圖表回應與策略代號不符。" };
    if (hasForbiddenHistoryKey(data)) return { ok: false, reason: "圖表資料範圍欄位不符合安全契約，已停止顯示。" };
    const warnings = Array.isArray(data.warnings) && data.warnings.every((x) => typeof x === "string") ? data.warnings : [];
    if (data.available !== true) return { ok: true, available: false, warnings, reason: data.reason || "目前無法確認資料來源。" };
    const period = data.period;
    const classification = data.classification;
    // A 類：規則第 1 版看九年開發段；第 2 版起只看調參段（與 B 相同）。
    const expectedPeriod = classification === "A" ? (data.period?.id === "tune" ? "tune" : "development") :
      (classification === "B" || classification === "legacy") ? "tune" : null;
    if (!period || !["development", "tune"].includes(period.id) || period.id !== expectedPeriod ||
        typeof period.start !== "string" || typeof period.end_exclusive !== "string" ||
        !Number.isFinite(Date.parse(period.start)) || !Number.isFinite(Date.parse(period.end_exclusive)) ||
        Date.parse(period.start) >= Date.parse(period.end_exclusive) ||
        Date.parse(period.end_exclusive) > Date.parse("2024-01-01T00:00:00Z") ||
        !["開發段", "調參段"].includes(period.label)) {
      return { ok: false, reason: "圖表區間不符合開發段／調參段或 2024 前截止契約，已停止顯示。" };
    }
    const boundary = data.boundary;
    const boundaryTime = boundary && typeof boundary.time === "string" ? Date.parse(boundary.time) : NaN;
    const nineYearA = classification === "A" && period.id === "development";
    const expectedBoundaryLabel = nineYearA ? "全系統調參／驗證分界（A 仍以九年整段計）" :
      (classification === "A" || classification === "B") ? "調參／驗證分界" : "調參段末";
    if (!boundary || !Number.isFinite(boundaryTime) || boundary.label !== expectedBoundaryLabel ||
        (nineYearA && !(Date.parse(period.start) < boundaryTime && boundaryTime < Date.parse(period.end_exclusive))) ||
        (!nineYearA && boundaryTime !== Date.parse(period.end_exclusive))) {
      return { ok: false, reason: "圖表分界與已記錄區間不一致，已停止顯示。" };
    }
    if (!["stored", "replayed"].includes(data.source) || !warnings.includes(HISTORY_WARNING) ||
        (data.source === "replayed" && !warnings.includes(REPLAY_WARNING))) {
      return { ok: false, reason: "圖表缺少必要來源警語，已停止顯示。" };
    }
    const arrays = [data.trades, data.equity, data.drawdown, data.monthly, data.yearly, data.gates];
    if (arrays.some((x) => !Array.isArray(x)) || !data.summary || typeof data.summary !== "object") {
      return { ok: false, reason: "圖表資料不完整，已停止顯示。" };
    }
    if (data.trades.some((t) => !historyTime(t.entry_time, period) || !historyTime(t.exit_time, period)) ||
        data.equity.some((p) => !historyTime(p.time, period)) ||
        data.drawdown.some((p) => !historyTime(p.time, period)) ||
        data.monthly.some((x) => !historyGroupInside(x.period, "month", period)) ||
        data.yearly.some((x) => !historyGroupInside(x.period, "year", period))) {
      return { ok: false, reason: "圖表資料超出所示區間，已停止顯示。" };
    }
    const ordered = (rows) => rows.every((row, i) => i === 0 || Date.parse(row.time) > Date.parse(rows[i - 1].time));
    if (!Array.isArray(data.pips) || !ordered(data.pips) ||
        data.pips.some((p) => !historyTime(p.time, period) || !Number.isFinite(p.cum_pips) || !Number.isFinite(p.drawdown_pips))) {
      return { ok: false, reason: "累計點數序列無效，已停止顯示。" };
    }
    if (!ordered(data.equity) || !ordered(data.drawdown) ||
        data.equity.some((p) => !Number.isFinite(p.equity_usd)) ||
        data.drawdown.some((p) => !Number.isFinite(p.drawdown_usd) || !Number.isFinite(p.drawdown_pct))) {
      return { ok: false, reason: "資金曲線或回撤序列無效，已停止顯示。" };
    }
    if (data.gates.some((g) => !g ||
        (classification === "A" && !["A1", "A2", "A3", "A4"].includes(String(g.id))) ||
        (classification !== "A" && !["1", "2", "3", "4"].includes(String(g.id))) ||
        !g.period || g.period.id !== period.id || g.period.label !== period.label ||
        g.period.start !== period.start || g.period.end_exclusive !== period.end_exclusive ||
        typeof g.reason !== "string" || !g.metrics || typeof g.metrics !== "object")) {
      return { ok: false, reason: "篩選門檻資料不符合圖表區間契約，已停止顯示。" };
    }
    return { ok: true, available: true, period, boundary, warnings };
  }
  // 收合區讀完資料時可能還沒有寬度。三張圖都等容器可見才建立，尺寸變動後完整顯示同一段紀錄。
  function historyPlot({ points, title, color, compact, boundary }, addCleanup) {
    const box = h(compact ? "div.chart.dd" : "div.chart.eq");
    const marker = boundary ? h("span.screen-history-edge", { hidden: true, "aria-hidden": "true" }) : null;
    const plot = h("div.screen-history-plot", { role: "group", "aria-label": title }, box, marker);
    let chart, observer, frame, disposed = false;
    const placeEdge = () => {
      if (!marker || !chart || disposed) return;
      const scale = chart.timeScale();
      const boundarySecond = boundary.time;
      const x = boundary.internal ? scale.timeToCoordinate(boundarySecond) : scale.width();
      marker.hidden = !Number.isFinite(x) || x <= 0 || x > scale.width();
      if (!marker.hidden) {
        marker.style.left = `${box.clientLeft + x}px`;
        marker.style.bottom = `${box.clientTop + scale.height()}px`;
      }
    };
    const onTz = () => chart?.applyOptions({ localization: FX.chartLocalization(),
      timeScale: { tickMarkFormatter: FX.tickFormatter } });
    function dispose() {
      if (disposed) return;
      disposed = true;
      observer?.disconnect();
      cancelAnimationFrame(frame);
      window.removeEventListener("resize", layout);
      document.removeEventListener("toggle", layout, true);
      document.removeEventListener("fx-tz", onTz);
      chart?.remove();
    }
    function layout() {
      const width = box.clientWidth, height = box.clientHeight;
      if (disposed || !box.isConnected || !width || !height) return;
      try {
        if (!chart) {
          const options = FX.wideChart(height);
          chart = window.LightweightCharts.createChart(box, { ...options, autoSize: false, width, height,
            timeScale: { ...options.timeScale, lockVisibleTimeRangeOnResize: true },
            handleScroll: false, handleScale: false });
          const line = chart.addLineSeries({ color, lineWidth: 2, priceLineVisible: false });
          line.setData(points);
          if (marker) {
            chart.timeScale().subscribeSizeChange(placeEdge);
            chart.timeScale().subscribeVisibleLogicalRangeChange(placeEdge);
          }
          document.addEventListener("fx-tz", onTz);
        } else {
          chart.resize(width, height);
        }
        chart.timeScale().fitContent();
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(placeEdge);
      } catch (_) {
        dispose();
        FX.fill(plot, h("p.small.warn", { role: "alert" }, `${title}圖表無法顯示，請重新整理頁面。`));
      }
    }
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(layout);
      observer.observe(box);
    } else {
      window.addEventListener("resize", layout);
      document.addEventListener("toggle", layout, true);
      frame = requestAnimationFrame(layout);
    }
    addCleanup(dispose);
    return plot;
  }

  // 按每筆風險 1% 複利的示意資金曲線：只作參考，不是篩選口徑（控制台計劃 P0-1）
  function riskSimView(sim, addCleanup) {
    const box = h("div.group", null, h("h4", null, `按每筆風險 ${FX.num((sim?.fraction ?? 0.01) * 100, 0)}% 模擬的資金曲線`),
      h("p.small.warn", null, "示意，非篩選口徑：按出場順序複利、不考慮同時持倉，期初與篩選相同。"));
    if (!sim || !Array.isArray(sim.points) || sim.points.length < 2) {
      box.appendChild(h("p.small.muted", null, sim?.unavailable_reason || "沒有可模擬的成交。"));
      return box;
    }
    const start = sim.points[0].equity;
    box.appendChild(h("p.small", null, `期初 ${FX.usd(start)} → 期末 ${FX.usd(sim.final)}；最大回撤 ${FX.pct(sim.max_drawdown_pct)}`));
    box.appendChild(historyPlot({ title: "示意權益", color: "#60a5fa",
      points: sim.points.map((x) => ({ time: Math.floor(Date.parse(x.time) / 1000), value: x.equity })) }, addCleanup));
    return box;
  }
  function historyGateReason(gate) {
    const m = gate?.metrics || {};
    if (!["A1", "1"].includes(String(gate?.id))) return gate?.reason || "沒有補充原因。";
    const trades = m.n_trades ?? m.bootstrap?.sample_size;
    const thresholdTrades = m.threshold_trades;
    const lower = m.bootstrap?.lower_bound;
    const thresholdLower = m.threshold_lower_bound;
    if (![trades, thresholdTrades, lower, thresholdLower].every((x) => typeof x === "number" && Number.isFinite(x)))
      return gate?.reason || "沒有足夠的已記錄數值說明此門。";
    return `已記錄狀態：${stText(gate.status)}。成交 ${FX.num(trades, 0)} 筆（門檻至少 ${FX.num(thresholdTrades, 0)} 筆）；重抽樣採用下界 ${FX.pips(lower, true)}（門檻大於 ${FX.pips(thresholdLower, true)}）。`;
  }
  function screenRecordedRangeText(rec, isV2) {
    const key = isV2 ? (rec.lineage?.classification === "A" ? (rec.ranges?.development ? "development" : "tune")
      : rec.lineage?.classification === "B" ? "tune" : null)
      : (rec.gates?.["1"] || rec.gates?.["2"] ? "tune" : null);
    const pair = key && rec.ranges?.[key];
    return Array.isArray(pair) && pair.length === 2 ? `${key} ${FX.rangeText(pair[0], pair[1])}` : "";
  }
  FX.screenHistoryChart = { validate: validHistoryChart, gateReason: historyGateReason,
    recordedRangeText: screenRecordedRangeText,
    HISTORY_WARNING, REPLAY_WARNING, UNAVAILABLE_WARNING, SCREEN_INTENT_WARNING };

  // ── 批次篩選表：篩選、排序預設、全選（純函數，便於單獨驗證） ──
  const BATCH_CAP = 50;
  const STATUS_FILTERS = [
    ["all", "全部", () => true],
    ["todo", "可篩選（已凍結、未篩選）", (r) => r.freeze?.status === "frozen" && r.record_state === "none" &&
      !r.tune_required && !r.legacy_screen && (hasLegacy(r) ? r.eligible === true : r.eligible !== false)],
    ["legacy", "舊版處理", (r) => hasLegacy(r)],
    ["tune", "待調優（B 類正式流程）", (r) => Boolean(r.tune_required) && !r.tune_excluded && !r.tune_convert],
    ["convert", "待轉調參（參數全固定的舊版本）", (r) => Boolean(r.tune_convert)],
    ["excluded", "已排除（調優第一批不合格）", (r) => Boolean(r.tune_excluded)],
    ["stale", "需重篩（結果屬舊版本）", (r) => r.record_state === "stale"],
    ["batch_cancelled", "批次已取消", (r) => r.record_state === "current" && r.cohort_status === "batch_cancelled"],
    ["pending", "首輪統計完成・待候選裁定", (r) => r.record_state === "current" && r.cohort_status === "pending_cohort"],
    ["redundant", "統計通過・相關性冗餘", (r) => r.record_state === "current" && r.cohort_status === "redundant"],
    ["failed", "已篩選・未通過統計門", (r) => r.record_state === "current" && !r.passed &&
      !["pending_cohort", "redundant", "batch_cancelled"].includes(r.cohort_status)],
    ["passed", "已通過篩選條件", (r) => r.record_state === "current" && Boolean(r.passed)],
    ["unfrozen", "未凍結", (r) => r.freeze?.status !== "frozen"],
  ];
  const SORT_PRESETS = [
    ["code", "代號", { sortKey: "code", asc: true }],
    ["newest", "最後篩選（新→舊）", { sortKey: "screened_at", asc: false }],
    ["oldest", "最後篩選（舊→新）", { sortKey: "screened_at", asc: true }],
    ["gates", "通過門數（多→少）", { sortKey: "passed_gates", asc: false }],
  ];
  const shownStatuses = (r) => (r.gate_statuses || r.gates || []).filter((g) => g !== "not_applicable");
  const passedGates = (r) => shownStatuses(r).filter((g) => g === "pass" || g === "candidate").length;
  function gateCountText(r) {
    if (r.record_state === "none") {
      if (r.job_state === "running") return "進行中";
      if (["skipped", "error", "interrupted"].includes(r.job_state)) return "尚無門檻結果";
      return "未開始";
    }
    const total = shownStatuses(r).length;
    return total ? `${passedGates(r)}/${total}` : "無可計數條件";
  }
  function matchesBase(r, f) {
    if (f.symbol && r.symbol !== f.symbol) return false;
    if (f.timeframe && r.timeframe !== f.timeframe) return false;
    const q = (f.q || "").trim().toLowerCase();
    return !q || `${r.code} ${r.name || ""}`.toLowerCase().includes(q);
  }
  /** 各狀態選項的數量：只受品種、週期、搜尋影響，不受狀態本身影響。 */
  function statusCounts(rows, f) {
    const base = rows.filter((r) => matchesBase(r, f));
    return Object.fromEntries(STATUS_FILTERS.map(([key, , test]) => [key, base.filter(test).length]));
  }
  function filterRows(rows, f) {
    const test = (STATUS_FILTERS.find(([key]) => key === f.status) || STATUS_FILTERS[0])[2];
    return rows.filter((r) => matchesBase(r, f) && test(r));
  }
  /** 全選：items 是目前可見的行（依顯示順序）{code, version, valid}。 */
  function planSelectAll(items, selected, cap) {
    const valid = items.filter((i) => i.valid);
    const picked = (i) => selected.get(i.code) === i.version;
    const have = valid.filter(picked);
    if (valid.length && have.length === valid.length) return { action: "clear", codes: valid.map((i) => i.code), skipped: 0 };
    const add = [];
    let size = selected.size;
    for (const i of valid) if (!picked(i) && size + add.length < cap) add.push(i);
    if (!add.length && have.length) return { action: "clear", codes: have.map((i) => i.code), skipped: 0 };
    return { action: "select", add: add.map((i) => [i.code, i.version]), skipped: valid.length - have.length - add.length };
  }
  FX.screenTable = { BATCH_CAP, STATUS_FILTERS, SORT_PRESETS, passedGates, statusCounts, filterRows, planSelectAll,
    statusText: stText, v2GateName };
  const VIEW_KEY = "fx.screen.view";
  function loadView() {
    const out = { status: "all", symbol: "", timeframe: "", q: "", sort: { sortKey: "code", asc: true } };
    try {
      const v = JSON.parse(localStorage.getItem(VIEW_KEY) || "null") || {};
      if (STATUS_FILTERS.some(([k]) => k === v.status)) out.status = v.status;
      for (const k of ["symbol", "timeframe", "q"]) if (typeof v[k] === "string") out[k] = v[k];
      if (typeof v.sortKey === "string" && typeof v.asc === "boolean") out.sort = { sortKey: v.sortKey, asc: v.asc };
    } catch (e) { /* 沒有儲存或無痕模式 */ }
    return out;
  }
  function saveView(f, sort) {
    try { localStorage.setItem(VIEW_KEY, JSON.stringify({ status: f.status, symbol: f.symbol, timeframe: f.timeframe, q: f.q, ...sort })); }
    catch (e) { /* 無痕模式 */ }
  }

  const QUEUE_PATH = "/api/screen/jobs";
  const QUEUE_LINK = "#/screen?view=tasks";
  const WORKER_HELP = "自動將不同策略分派到仍有篩選名額的工作站。名額用完或暫停接收時會排隊。派工未連上時可用本機。手動指定會等待該工作站。";
  const JOB_STATE = {
    queued: ["排隊中", "idle"], running: ["進行中", "run"], done: ["已完成", "ok"],
    skipped: ["已略過", "warn"],
    error: ["失敗", "fault"], interrupted: ["已中斷", "warn"], cancelled: ["已取消", "idle"],
  };
  const TIMING_LABEL = {
    queue_wait: "排隊", remote_prepare: "本機核對", remote_pack: "打包", remote_upload: "上傳",
    remote_launch: "遠端啟動與等候", remote_compute: "遠端計算", remote_download: "下載",
    remote_verify: "結果核對", remote_cleanup: "清理", other: "其他（含本機計算）",
  };
  const WORKER_STATE = {
    ...FX.dispatchLabels, local: "可用", busy: "忙碌", shadow_only: "只跑影子，不接篩選",
  };
  const activeJob = (job) => job?.state === "queued" || job?.state === "running";
  const strategyLink = (code) => "#/screen/" + encodeURIComponent(code);
  const tuningLink = (code) => strategyLink(code) + "?view=tuning";
  const deepResearchLink = (code, batch) => "#/strategies/" + encodeURIComponent(code) +
    "?view=manual-deep" + (batch ? "&batch=" + encodeURIComponent(batch) : "");
  const researchLink = (code, batch, selectedCase) => strategyLink(code) + "?view=research&batch=" +
    encodeURIComponent(batch) + (selectedCase ? "&case=" + encodeURIComponent(selectedCase) : "");
  const researchBatchId = (id) => typeof id === "string" && /^[a-f0-9]{12}$/.test(id);
  const researchCaseId = (id) => typeof id === "string" && /^(?:0[1-9]|[1-9]\d{1,2})$/.test(id);
  FX.researchPromotionAction = (code, batch, row) => {
    if (batch.strategy !== code || batch.mode !== "manual_deep" || batch.basis !== "usd" ||
        !researchBatchId(batch.id) || !researchCaseId(row.id) || row.status !== "done") return null;
    return h("a.nowrap", { href: researchLink(code, batch.id, row.id), "aria-label": "核對候選 " + row.id + " 並送審" }, "核對送審");
  };
  const legacyLink = (code) => strategyLink(code) + "?view=legacy";
  const hasLegacy = (r) => Boolean(r.legacy_screen || r.legacy_disposition || r.archived);
  // The catalogue carries the last disposition, not a fresh assessment of this version's evidence.
  const needsLegacy = (r) => hasLegacy(r) && r.record_state !== "current" && !activeJob({ state: r.job_state }) &&
    (r.legacy_screen === true || (r.legacy_screen == null && !r.eligible && !r.tune_required));
  const rowLink = (r) => needsLegacy(r) ? legacyLink(r.code) : strategyLink(r.code);
  const LEGACY_STATUS = { pending: "待處理", qualified: "已補辦資格", deferred: "已暫緩",
    review: "待人工複核", closed: "人工複核已結案", preserved: "已保留歷史紀錄" };
  const LEGACY_ACTION = { qualify: "依證據補辦資格", defer: "暫緩此版本", review: "轉人工複核",
    close_review: "記錄結論並結案", reopen: "重開人工複核", preserve: "保留歷史紀錄" };
  const legacyStatus = (status) => LEGACY_STATUS[status] || "舊版缺少兩輪制資料";
  function archivedVerdict(record) {
    if (record.passed === true) return "舊制通過";
    if (record.stopped_at != null) return "舊制停在門 " + record.stopped_at;
    return record.passed === false ? "舊制未通過" : "舊制已有紀錄";
  }
  function resultCell(reason, row) {
    const disposition = row.legacy_disposition
      ? h("div.small", null, "上次處置 · " + legacyStatus(row.legacy_disposition)) : null;
    if (row.archived && row.record_state !== "current") {
      return h("div", null, archivedVerdict(row.archived), h("div.small.muted", null, "本版新制未開始"), disposition);
    }
    if (row.legacy_screen && row.record_state !== "current") {
      return disposition || h("span.badge", null, "舊版缺少兩輪制資料");
    }
    if (row.tune_required) {
      const tuning = !row.tune_excluded && row.formal_tuning;
      const [, label, explanation] = tuning ? tuningConclusion(tuning) : [];
      return h("div", null, disposition,
        tuning ? h("div.screen-tuning-state", null,
          h("a", { href: tuningLink(row.code), "data-tuning-code": row.code,
            "aria-label": `${row.code} v${row.freeze.version} 正式調優 · ${label}` }, label),
          explanation ? h("span.small.muted", null, explanation) : null)
          : h("span.badge", { title: row.tune_required }, row.tune_excluded ? "已排除" : row.tune_convert ? "待轉調參" : "待調優"),
        reason ? h("span.small", { title: "未經調優、用預設參數跑出的舊篩選數字，僅供參考" }, " ", reason) : null);
    }
    if (!reason) return disposition || "—";
    return h("div", null, disposition, row.ruleset_label ? h("span.badge", { title: "篩選規則版本" }, row.ruleset_label) : null, " ", reason);
  }
  const workerState = (worker) => WORKER_STATE[worker.state] || (worker.available ? "可用" : "待確認");
  const lowMemory = (worker) => worker.low_memory === true || worker.admission?.ok === false;
  const stationName = (id, fallback) => FX.workstationLabel(id) || (id === "local" ? "本機" : fallback || id);

  function screenFailureText(job, workers = []) {
    if (!job || !["error", "interrupted"].includes(job.state)) return "";
    const label = stationName(job.worker, workers.find((w) => w.id === job.worker)?.label || job.worker_label) || "工作站";
    const reason = job.message || "";
    if (job.failure_kind === "worker_timeout") return label + "連線逾時，未收到回測結果。";
    if (job.state === "interrupted") return "上次執行中斷，尚無篩選結論。";
    if (/未回傳有效回測結果|輸出不是有效結果/.test(reason)) return label + "未回傳可用的回測結果，原因待確認。";
    if (/記憶體不足|MemoryError/.test(reason)) return label + "上次記憶體不足，未完成回測。";
    if (/驗證段(保護|已用)|已使用驗證段/.test(reason)) return "需先核對此版本的驗證段使用紀錄。";
    if (/拒絕篩選/.test(reason)) return "此版本未符合送篩條件，請核對凍結與資格紀錄。";
    return "上次篩選未完成，原因見進階診斷。";
  }
  const jobCancelPath = (job) => QUEUE_PATH + "/" + encodeURIComponent(job.id) + "/cancel";
  const jobPathFor = (code) => "/api/screen/" + encodeURIComponent(code) + "/job";
  const recoveryLabel = (strategy) => strategy.recovery?.kind === "new_version"
    ? `送篩新版 v${strategy.version}` : `重試篩選 v${strategy.version}`;

  // Earlier consoles only expose the v2 refusal in the worker's completed attempt.
  function applyLegacyRefusal(strategy, latest) {
    if (strategy.legacy_screen !== undefined || strategy.record_state === "current" || !latest || activeJob(strategy)) return strategy;
    if (latest.version === strategy.version && latest.state === "error" &&
        latest.message?.includes("凍結版本沒有兩輪制家族、分類與來源證據")) {
      return { ...strategy, legacy_screen: true, eligible: false, reasons: [latest.message] };
    }
    return strategy;
  }

  function submitScreenJob(strategy, worker) {
    const body = { version: strategy.version, worker: worker || "auto" };
    if (strategy.recovery?.kind === "retry") body.retry_of = strategy.recovery.job_id;
    return FX.post(jobPathFor(strategy.code), body);
  }

  function secondsText(value) {
    const seconds = Math.max(0, Math.round(value));
    const minutes = Math.floor(seconds / 60);
    return minutes ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`;
  }
  function phaseList(phases) {
    return Object.keys(TIMING_LABEL).filter((key) => Number.isFinite(phases?.[key]) && phases[key] >= 0.5)
      .map((key) => `${TIMING_LABEL[key]} ${secondsText(phases[key])}`).join(" · ");
  }
  function timingBlock(job) {
    const timings = job?.timings;
    if (!timings || !Number.isFinite(timings.total)) return null;
    const parts = phaseList(timings);
    const gates = (job.timings_by_gate || []).filter((gate) => phaseList(gate.phases));
    return h("div.small.muted.screen-timings", null,
      h("span", null, `耗時 ${secondsText(timings.total)}` + (parts ? `：${parts}` : "")),
      gates.length ? h("details", null, h("summary", null, "各門耗時"),
        h("ul", null, gates.map((gate) => h("li", null, `${gate.gate}：${phaseList(gate.phases)}`)))) : null);
  }

  function syncWorkers(select, workers) {
    const key = JSON.stringify(workers);
    if (select.dataset.workers === key) return;
    if (document.activeElement === select && select.options.length) return;
    const selected = select.value;
    FX.fill(select, workers.map((w) => h("option", { value: w.id, disabled: w.enabled === false },
      stationName(w.id, w.label) + (lowMemory(w) ? " · 記憶體不足" : WORKER_STATE[w.state] ? " · " + WORKER_STATE[w.state] : ""))));
    if (workers.some((w) => w.id === selected && w.enabled !== false)) select.value = selected;
    select.dataset.workers = key;
  }

  function jobIndicator(job, workers, onCancel) {
    const [label, tone] = JOB_STATE[job.state] || [job.state, "idle"];
    const workerId = job.worker || job.progress_detail?.worker || job.worker_requested;
    const worker = stationName(workerId, job.worker_label || workers.find((w) => w.id === workerId)?.label);
    const detail = job.progress_detail;
    const counted = Number.isInteger(detail?.completed) && Number.isInteger(detail?.total)
      && detail.total > 0 && detail.completed >= 0 && detail.completed <= detail.total;
    const measured = counted && (detail.total > 1 || detail.completed > 0);
    const started = FX.toSec(job.started);
    return h("div.screen-job-indicator", null,
      h("div.screen-job-line", null, h("span.badge." + tone, null, label),
        job.source === "automatic" ? h("span.small.muted", null, job.retry_of ? "自動重試" : "自動派單") : null,
        worker ? h("span.small.muted", null, (job.worker || job.progress_detail?.worker ? "執行工作站：" : "工作站偏好：") + worker) : null,
        job.state === "running" && started !== null ? h("span.small.muted.screen-elapsed", { "data-started": started }, elapsedText(started)) : null),
      job.state === "running" ? h("div.screen-job-progress", null,
        h("span.small", null, job.progress || "正在執行篩選"),
        h("progress", { "aria-label": measured ? "目前階段完成數" : "篩選進行中",
          max: measured ? detail.total : null, value: measured ? detail.completed : null }),
        counted ? h("span.small.muted.screen-progress-count", null, `本階段 ${detail.completed} / ${detail.total}`) : null) : null,
      job.message && job.state !== "running" ? jobMessage(job) : null,
      job.state === "queued" && job.id && onCancel ? h("div", null, h("button.btn.ghost", { type: "button",
        "data-screen-cancel": job.id, "data-focus-key": `screen-task-${job.id}-cancel`, "aria-label": `取消 ${job.code} v${job.version} 的排隊`, onclick: (event) => onCancel(job, event.currentTarget) }, "取消")) : null);
  }
  function jobMessage(job, attrs = {}) {
    const errorText = FX.errorText(job.message, job.state === "error" ? "neg" : "muted");
    const detail = errorText.querySelector?.("details");
    if (detail && job.id) detail.setAttribute("data-refresh-key", `screen-task-${job.id}-error`);
    const copy = errorText.querySelector?.("button.err-copy");
    if (copy && job.id) copy.setAttribute("data-focus-key", `screen-task-${job.id}-copy`);
    return h("div.small", attrs, errorText,
      job.diagnostic ? h("div.small.muted", null, "診斷檔：" + job.diagnostic) : null);
  }
  function elapsedText(started) {
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - started));
    const minutes = Math.floor(seconds / 60);
    return "已執行 " + (minutes ? minutes + " 分 " : "") + seconds % 60 + " 秒";
  }
  function updateElapsed(container) {
    for (const elapsed of container.querySelectorAll(".screen-elapsed")) {
      elapsed.textContent = elapsedText(Number(elapsed.dataset.started));
    }
  }

  // 工作站引擎版本與 Mac 不同（待更新）⟹ 一鍵遠程更新（原地更新後端代碼；失敗自動還原）
  function updateButton(worker) {
    const msg = h("span.small.muted", null);
    const button = h("button.btn.small", { "data-focus-key": "ws-update:" + worker.id, onclick: async () => {
      if (!window.confirm(`把 ${worker.label || worker.id} 的工作程式更新到 Mac 目前的版本？約需一到兩分鐘，期間它不接新任務。`)) return;
      button.disabled = true;
      try {
        await FX.post("/api/shadow/deploy", { worker: worker.id });
        msg.textContent = "更新中…完成後狀態會自動變回空閒";
      } catch (err) {
        msg.textContent = err.message;
        button.disabled = false;
      }
    } }, "遠程更新");
    return h("span", null, button, msg);
  }

  const tuningBusy = (worker) => worker.occupancy === "optimize" || (worker.tuning?.active || 0) > 0;
  const TUNING_STATE = { queued: "排隊中", paused: "已暫停" };

  // 調優那行：口徑同篩選（進行數／上限），每批列出策略、版本與已完成的組數
  function tuningLines(worker) {
    const tuning = worker.tuning;
    if (!tuning?.batches?.length) return [];
    const head = h("span.small.muted", null, `調優 ${tuning.active}/${tuning.slots}` +
      (tuning.queued ? ` · 排隊 ${tuning.queued} 批` : ""));
    return [head, ...tuning.batches.map((batch) => h("a.small", { href: strategyLink(batch.code),
      "data-focus-key": `screen-worker-tune-${batch.id}` },
      `${batch.code} v${batch.version} · 第 ${batch.done}/${batch.total} 組` +
      (TUNING_STATE[batch.state] ? ` · ${TUNING_STATE[batch.state]}` : "") +
      (batch.message ? ` · ${batch.message}` : "")))];
  }

  function workerLimitText(worker) {
    if (lowMemory(worker) && worker.admission_text) return worker.admission_text;
    if (tuningBusy(worker) && !(worker.active_screens > 0)) return "調優進行中，這台暫不接新的篩選";
    const blocked = worker.blocked;
    if (blocked?.reason === "shadow") return `影子管道 ${blocked.shadow_count} 條運行中，暫無篩選名額`;
    if (blocked?.reason !== "memory") return "";
    const figures = [];
    if (Number.isFinite(blocked.live_free_mib)) figures.push(`可用實體記憶體 ${FX.num(blocked.live_free_mib / 1024, 1)} GiB`);
    if (Number.isFinite(blocked.cost_mib)) figures.push(`每項預估 ${FX.num(blocked.cost_mib / 1024, 1)} GiB`);
    return "新篩選需等待記憶體餘量" + (figures.length ? `（${figures.join("，")}）` : "");
  }

  function workerOccupancy(workers, jobs) {
    const stations = workers.filter((worker) => worker.id !== "auto");
    if (!stations.length) return null;
    const running = jobs.filter((job) => job.state === "running" && job.worker);
    return h("ul.screen-worker-slots", { "aria-label": "工作站使用狀態" }, stations.map((worker) => {
      const stationJobs = running.filter((job) => job.worker === worker.id);
      const active = worker.active_screens ?? stationJobs.length;
      const screening = active > 0 || worker.occupancy === "screen";
      const low = worker.state === "ready" && lowMemory(worker);
      const label = screening ? "篩選中" : tuningBusy(worker) ? "調優中"
        : worker.occupancy === "shadow" ? "影子運行占滿" : worker.occupancy === "memory" || low ? "記憶體不足" : workerState(worker);
      const limitText = workerLimitText(worker);
      const tone = screening || worker.state === "busy" ? "run" : low ? "warn" : worker.available ? "ok" : "idle";
      return h("li", null, h("div.screen-job-line", null, h("strong", null, worker.label),
        h("span.badge." + tone, null, label), !screening && worker.state === "incompatible" ? updateButton(worker) : null),
        worker.screen_slots != null ? h("span.small.muted", null, `篩選 ${active}/${worker.screen_slots}` +
          (worker.free_slots == null ? "" : ` · 可再接 ${worker.free_slots} 項`)) : null,
        stationJobs.map((job) => h("a.small", { href: strategyLink(job.code), "data-focus-key": `screen-worker-job-${job.id}` },
          `${job.code} v${job.version}`)),
        tuningLines(worker),
        limitText ? h("span.small.muted", null, limitText) : null);
    }));
  }

  function sizeText(bytes) {
    for (const [scale, suffix] of [[2 ** 30, "GiB"], [2 ** 20, "MiB"], [2 ** 10, "KiB"]]) {
      if (bytes >= scale) return FX.num(bytes / scale, 1) + " " + suffix;
    }
    return FX.num(bytes, 0) + " B";
  }

  function historicalDataPanel() {
    const sync = FX.marketSync;
    const { active: cacheActive, jobTime: cacheJobTime } = sync;
    const heading = h("h3#screen-cache-title", null, "工作站歷史資料");
    const automatic = h("div.screen-cache-auto", { hidden: true });
    const stationChoices = h("div.screen-cache-choices");
    const symbolChoices = h("div.screen-cache-choices");
    const available = h("p.small.muted", { role: "status" });
    const legacyNotice = h("p.small.muted", { hidden: true }, "舊同步紀錄未保存資料版本，重新同步後即可確認。");
    const feedback = h("div.screen-batch-feedback");
    const status = h("div");
    const jobs = h("ul.screen-cache-jobs", { "aria-label": "歷史資料同步進度" });
    const submit = h("button.btn", { type: "button", onclick: submitSync }, "預先同步歷史資料");
    const manual = h("details.screen-cache-history.screen-cache-manual", null,
      h("summary", null, "手動核對與同步"),
      h("p.small.muted", null, "手動勾選只同步一次，不會啟動回測或更改訂閱。"),
      h("div.screen-cache-controls", null,
        h("fieldset", null, h("legend", null, "工作站"), stationChoices),
        h("fieldset", null, h("legend", null, "品種"), symbolChoices)),
      h("div.toolbar", null, submit, available), feedback);
    const section = h("section.panel.screen-job-panel.screen-cache", { hidden: true, "aria-labelledby": "screen-cache-title" },
      heading, automatic, h("p.small.muted", null, "只同步調參段、驗證段與所需暖機資料，排除保留段。"),
      status, legacyNotice, jobs, manual);

    const selectedStations = new Set(), selectedSymbols = new Set();
    let workers = [], snapshot = { symbols: [], jobs: [] };
    let workersConfirmed = false;
    let disposed = false, ready = false, sending = false, timer = null;
    let cacheReadGeneration = 0, lastCacheReadAt = null, cacheSnapshotLoaded = false;

    function stationLabels(rows) {
      const counts = new Map();
      for (const row of rows) counts.set(row.label, (counts.get(row.label) || 0) + 1);
      return rows.map((row) => ({ ...row, displayLabel: counts.get(row.label) > 1 ? `${row.label}（${row.id}）` : row.label }));
    }

    function showAutomatic(error) {
      const { auto_sync_workers: autoWorkers, auto_symbols: autoSymbols, symbols: manifest } = snapshot;
      automatic.hidden = !error && !autoWorkers.length;
      if (error) {
        FX.fill(automatic, h("p.small.neg", { role: "alert" }, "自動同步待確認，", error));
        return;
      }
      if (!autoWorkers.length) return;
      const names = autoWorkers.map((id) => stationName(id, workers.find((w) => w.id === id)?.label));
      const waiting = autoSymbols.filter((symbol) => !manifest.some((item) => item.symbol === symbol && item.files > 0));
      FX.fill(automatic,
        h("strong", null, "自動同步已開啟 · " + names.join("、")),
        h("p.small", null, autoSymbols.length ? "跟隨「歷史數據」的自動更新品種 · " + autoSymbols.join("、")
          : "在「歷史數據」加入自動更新後，工作站會跟著同步。"),
        waiting.length ? h("p.small.warn", { role: "status" }, waiting.join("、") + " 等待主控取得研究區間的行情。") : null);
    }

    function fillChoices(container, items, selected, limit, empty) {
      const key = JSON.stringify(items);
      if (container.dataset.choices !== key) {
        const focused = document.activeElement?.parentElement?.parentElement === container ? document.activeElement.value : null;
        FX.fill(container, items.length ? items.map(({ id, label, description }) => {
          const input = h("input", { type: "checkbox", value: id, onchange: () => {
            if (input.checked) selected.add(id); else selected.delete(id);
            // Keep background status/queue refreshes from replacing choices while
            // the user is assembling an unsent sync request.
            if (selectedStations.size || selectedSymbols.size) section.setAttribute("data-user-editing", "true");
            else section.removeAttribute("data-user-editing");
            updateForm();
          } });
          return h("label", null, input, h("span", null, label, description ? h("small.muted", null, description) : null));
        }) : h("p.small.muted", null, empty));
        container.dataset.choices = key;
        if (focused) Array.from(container.querySelectorAll("input")).find((input) => input.value === focused)?.focus({ preventScroll: true });
      }
      const busyStations = new Set(snapshot.jobs.filter(cacheActive).map((job) => job.worker));
      for (const input of container.querySelectorAll("input")) {
        input.checked = selected.has(input.value);
        const busy = selected === selectedStations && busyStations.has(input.value);
        input.disabled = sending || (!input.checked && (busy || selected.size >= limit));
        input.parentElement.title = busy ? "已有同步任務排隊或進行中" : "";
        input.parentElement.classList.toggle("sync-pending", busy);
      }
    }

    function updateForm() {
      const { symbols: manifest, config_error: configError, sync_workers: eligible } = snapshot;
      const busyStations = new Set(snapshot.jobs.filter(cacheActive).map((job) => job.worker));
      const stations = workers.filter((worker) => worker.enabled !== false && !["auto", "local"].includes(worker.id)
        && (!eligible || eligible.includes(worker.id)));
      // Keep selections that still exist in the latest snapshot, even while
      // the user is editing. Polling must never submit choices that vanished.
      if (!sending) {
        if (workersConfirmed) {
          for (const id of selectedStations) if (!stations.some((worker) => worker.id === id)) selectedStations.delete(id);
        }
        for (const id of selectedSymbols) if (!manifest.some((item) => item.symbol === id && item.files > 0)) selectedSymbols.delete(id);
        if (!selectedStations.size && !selectedSymbols.size && section.hasAttribute?.("data-user-editing")) {
          section.removeAttribute("data-user-editing");
        }
      }
      fillChoices(stationChoices, stationLabels(stations.map(({ id, label }) => ({ id, label: stationName(id, label) })))
        .map(({ id, displayLabel }) => ({ id, label: displayLabel })), selectedStations, 8, "尚無啟用的 Windows 工作站。");
      const symbols = manifest.filter((item) => item.files > 0);
      fillChoices(symbolChoices, symbols.map((item) => ({ id: item.symbol, label: item.symbol,
        description: `${item.files} 個來源檔 · 約 ${sizeText(item.bytes)}` })), selectedSymbols, 16, "目前沒有可同步的品種。");
      const selectedFiles = symbols.filter((item) => selectedSymbols.has(item.symbol));
      const files = selectedFiles.reduce((n, item) => n + item.files, 0);
      const bytes = selectedFiles.reduce((n, item) => n + item.bytes, 0);
      const selectedBusy = [...selectedStations].some((id) => busyStations.has(id));
      const text = !workersConfirmed ? "工作站名單待確認。" : selectedBusy ? "所選工作站已有同步任務，請等候或取消該站勾選。" : selectedStations.size && selectedSymbols.size
        ? `${selectedStations.size} 台工作站 · ${selectedSymbols.size} 個品種 · 每台約 ${files} 個來源檔（${sizeText(bytes)}）`
        : "請勾選工作站及要同步的品種。";
      if (available.textContent !== text) available.textContent = text;
      submit.disabled = !ready || !workersConfirmed || sending || Boolean(configError) || !selectedStations.size || !selectedSymbols.size
        || selectedBusy;
    }

    function cacheHistoryRow(job, isCurrent) {
      const [stateLabel, stateTone] = job.state === "syncing" ? ["同步中", "run"] : JOB_STATE[job.state] || [job.state || "狀態未知", "idle"];
      const measured = job.bytes_total > 0 && job.bytes_completed >= 0 && job.bytes_completed <= job.bytes_total;
      const counts = job.files_total > 0 ? `${job.files_completed || 0} / ${job.files_total} 檔 · ${job.cache_hits || 0} 檔沿用 · 傳送 ${sizeText(job.bytes_uploaded || 0)}` : "";
      const when = cacheJobTime(job);
      const message = (!isCurrent || job.trigger === "auto") && job.message && job.state !== "syncing"
        ? FX.errorText(job.message, job.state === "error" ? "neg" : "muted") : null;
      const detail = message?.querySelector?.("details");
      if (detail && job.id) {
        detail.setAttribute("data-refresh-key", `screen-sync-${job.id}-error`);
        detail.querySelector("summary")?.setAttribute("data-focus-key", `screen-sync-${job.id}-summary`);
      }
      return h("li", null, h("div.screen-job-line", null, h("span.badge." + stateTone, null, stateLabel),
        h("span.small.muted", null, job.trigger === "auto" ? "自動同步 · " : "", (job.symbols || []).join("、")),
        when ? h("span.small.screen-cache-time", null, FX.timeNode(when)) : null),
        measured ? h("span.small.muted", null, `核對 ${sizeText(job.bytes_completed)} / ${sizeText(job.bytes_total)}`) : null,
        counts ? h("span.small.muted", null, counts) : null, message ? h("span.small", null, message) : null);
    }

    function renderJobs() {
      const { jobs: syncJobs, symbols, config_error, auto_sync_workers, auto_symbols } = snapshot;
      const key = JSON.stringify([syncJobs, workers.map(({ id, label, enabled }) => [id, label, enabled]), symbols, config_error, auto_sync_workers, auto_symbols]);
      if (jobs.dataset.sync === key) return;
      jobs.dataset.sync = key;
      const configured = workers.filter((w) => !["auto", "local"].includes(w.id));
      const stationIds = [...new Set([...configured.filter((w) => w.enabled !== false).map((w) => w.id),
        ...syncJobs.map((job) => job.worker).filter((id) => id && !["auto", "local"].includes(id))])];
      const cardStations = stationLabels(stationIds.map((id) => ({ id,
        label: stationName(id, configured.find((worker) => worker.id === id)?.label || syncJobs.find((job) => job.worker === id && job.worker_label)?.worker_label) })));
      let hasLegacyUnversionedSuccess = false;
      const rendered = cardStations.map(({ id: workerId, displayLabel: label }) => {
        const worker = configured.find((w) => w.id === workerId);
        const { recent, active, following, results, stationLabel, stationTone, currentAttempt, legacy } =
          sync.station(snapshot, workerId, { enabled: worker?.enabled !== false });
        hasLegacyUnversionedSuccess ||= legacy;
        let currentMessage = null;
        if (currentAttempt?.trigger === "auto" && currentAttempt.retry_after && following) {
          currentMessage = h("span.small", null, "上次傳輸未完成，系統會再試。");
        } else if (currentAttempt && currentAttempt.message && (cacheActive(currentAttempt) || ["error", "interrupted", "cancelled"].includes(currentAttempt.state))) {
          currentMessage = FX.errorText(currentAttempt.message, currentAttempt.state === "error" ? "neg" : "muted");
          const details = currentMessage.querySelector?.("details");
          if (details && currentAttempt.id) {
            details.setAttribute("data-refresh-key", `screen-sync-${currentAttempt.id}-error`);
            details.querySelector("summary")?.setAttribute("data-focus-key", `screen-sync-${currentAttempt.id}-summary`);
          }
        }
        const symbolRows = results.map(({ item, result }) => h("div.screen-cache-symbol", null,
          h("strong", null, item.symbol), h("span.badge." + result.tone, null, result.label),
          result.timeJob && result.timeLabel && cacheJobTime(result.timeJob)
            ? h("span.small.screen-cache-time", null, result.timeLabel + " ", FX.timeNode(cacheJobTime(result.timeJob))) : null));
        const progress = active && active.state === "syncing"
          ? h("div.screen-cache-progress", null,
            h("progress", { "aria-label": `${label} 同步進度`, max: active.bytes_total > 0 ? active.bytes_total : null,
              value: active.bytes_total > 0 ? Math.min(active.bytes_completed || 0, active.bytes_total) : null }),
            h("span.small.muted", null, [active.files_total > 0 ? `${active.files_completed || 0} / ${active.files_total} 檔已核對` : `${active.files_completed || 0} 檔已核對`,
              active.eta_seconds > 0 ? `預計還需 ${FX.num(active.eta_seconds, 0)} 秒` : ""].filter(Boolean).join(" · "))) : null;
        const historyRows = recent.map((job) => cacheHistoryRow(job, job === currentAttempt));
        const historyDetails = historyRows.length ? h("details.screen-cache-history", {
          "data-refresh-key": `screen-sync-history-${workerId}`,
        }, h("summary", { "data-focus-key": `screen-sync-history-${workerId}-summary` }, `最近同步紀錄（${historyRows.length}）`),
        h("ul.screen-cache-history-list", null, ...historyRows)) : null;
        let card = Array.from(jobs.childNodes).find((node) => node.nodeType === 1 && node.dataset.worker === workerId);
        if (!card) card = h("li.screen-cache-card", { "data-worker": workerId });
        FX.refreshDetails(card,
          h("div.screen-job-line.screen-cache-card-head", null, h("strong", null, label), h("span.badge." + stationTone, null, stationLabel)),
          progress,
          currentMessage ? h("div.screen-cache-current-message", null, currentMessage) : null,
          h("div.screen-cache-symbols", null, symbolRows.length ? symbolRows : h("p.small.muted", null, "目前沒有可同步的品種。")),
          historyDetails);
        return card;
      });
      legacyNotice.hidden = !hasLegacyUnversionedSuccess;
      const existingCards = Array.from(jobs.childNodes).filter((node) => node.nodeType === 1);
      const sameOrder = rendered.length === existingCards.length && rendered.every((card, index) => existingCards[index] === card);
      if (!sameOrder) FX.refreshDetails(jobs, ...rendered);
    }

    async function load() {
      if (disposed) return;
      clearTimeout(timer);
      const generation = ++cacheReadGeneration;
      try {
        const data = await sync.read();
        if (disposed || generation !== cacheReadGeneration || sending) return;
        // Keep prior choices visible but disabled if a manifest refresh failed.
        const { config_error: configError, auto_sync_workers: autoWorkers } = data;
        snapshot = configError ? { ...data, symbols: snapshot.symbols } : data;
        if (!cacheSnapshotLoaded) manual.open = !autoWorkers.length;
        showAutomatic(data.auto_error || (configError && autoWorkers.length ? "請核對歷史資料設定。" : ""));
        lastCacheReadAt = new Date().toISOString();
        cacheSnapshotLoaded = true;
        ready = true;
        section.hidden = false;
        FX.fill(status, configError ? h("p.small.neg", { role: "alert" }, configError) : null);
        updateForm();
        renderJobs();
      } catch (error) {
        if (disposed || generation !== cacheReadGeneration) return;
        ready = false;
        automatic.hidden = true;
        section.hidden = error.status === 404 && !cacheSnapshotLoaded;
        if (!section.hidden) {
          if (cacheSnapshotLoaded) FX.sourceFailure(status, lastCacheReadAt, "歷史資料同步", error);
          else if (error.status !== 404) FX.fill(status, FX.errorBox("暫時無法讀取同步狀態：" + error.message, load));
        }
        updateForm();
      } finally {
        if (!disposed && generation === cacheReadGeneration) timer = setTimeout(load, snapshot.jobs.some(cacheActive) ? 2500 : 10000);
      }
    }

    async function submitSync() {
      if (submit.disabled || disposed) return;
      const request = { workers: [...selectedStations], symbols: [...selectedSymbols] };
      sending = true;
      updateForm();
      FX.fill(feedback, h("p.small.muted", { role: "status" }, "正在建立同步任務…"));
      try {
        const result = await sync.submit(request);
        if (disposed) return;
        snapshot = sync.withJobs(snapshot, result.jobs);
        selectedStations.clear();
        section.removeAttribute("data-user-editing");
        renderJobs();
        FX.fill(feedback, h("p.small", { role: "status" }, `已加入 ${result.jobs.length} 台工作站的同步任務。`));
      } catch (error) {
        if (!disposed) {
          if (selectedStations.size || selectedSymbols.size) section.setAttribute("data-user-editing", "true");
          FX.fill(feedback, h("p.small.neg", { role: "alert" }, error.message));
        }
      } finally {
        sending = false;
        if (!disposed) {
          updateForm();
          load();
        }
      }
    }

    load();
    return { section, setWorkers(rows) {
      workersConfirmed = Array.isArray(rows);
      if (workersConfirmed) workers = rows;
      if (!sending) {
        updateForm();
        if (workersConfirmed) renderJobs();
      }
    }, destroy() {
      disposed = true;
      clearTimeout(timer);
    } };
  }

  function lifecyclePanel() {
    let data = null, selected = null, request = null;
    const status = h("p.small.muted", { role: "status" });
    const refresh = h("button.btn.ghost", { type: "button", onclick: read }, "更新流程圖");
    const path = h("ol.screen-lifecycle-path", { "aria-label": "策略生命週期關卡" });
    const warnings = h("div"), failure = h("div");
    const detail = h("section.screen-lifecycle-detail#screen-lifecycle-list", {
      hidden: true, "aria-labelledby": "screen-lifecycle-stage-title",
    });
    const section = h("section.panel.screen-lifecycle", { "aria-labelledby": "screen-lifecycle-title" },
      h("div.screen-lifecycle-head", null, h("div", null, h("h3#screen-lifecycle-title", null, "策略生命週期"),
        h("p.small.muted", null, "數字是目前停在各關的策略數。選取關卡可查看名單。")), refresh),
      path, status, warnings, failure, detail);

    function showStage(key) {
      selected = key;
      for (const button of path.querySelectorAll("button")) button.setAttribute("aria-pressed", String(button.dataset.stage === key));
      const stage = data.stages.find((item) => item.key === key);
      detail.hidden = !stage;
      if (!stage) { FX.clear(detail); return; }
      const rule = key === "shadow" ? data.shadow_rule : key === "execution" ? "工作站已回報此版本生效，包含紙上執行。成交紀錄與真倉開關需另外核實。" : "";
      const close = h("button.btn.ghost", { type: "button", onclick: () => {
        showStage(null);
        path.querySelector(`[data-stage="${key}"]`)?.focus();
      } }, "收起名單");
      FX.fill(detail, h("div.screen-lifecycle-head", null,
        h("h4#screen-lifecycle-stage-title", null, stage.label, h("span.small.muted", null, `　${stage.count} 個策略`)), close),
        rule ? h("p.small.muted", null, rule) : null,
        stage.rows.length ? FX.sortableTable([
          { key: "name", label: "策略", sortable: false, fmt: (_, r) => h("a.screen-lifecycle-link", {
            href: "#/strategies/" + encodeURIComponent(r.code),
          }, h("strong", null, r.name || r.code), h("span.small.mono.muted", null,
            [r.name && r.name !== r.code ? r.code : "", r.symbol, r.version == null ? "" : "v" + r.version].filter(Boolean).join(" · "))) },
          { key: "detail", label: "目前狀態", sortable: false, fmt: (value) => value || "—" },
        ], stage.rows, { pageSize: 10, tableClass: "screen-lifecycle-table", rowKey: "code", focusScope: "screen-lifecycle" })
          : h("p.small.muted", null, "目前沒有策略停在這一關。"));
    }

    async function read() {
      if (request) return;
      const controller = new AbortController();
      request = controller;
      refresh.disabled = true;
      if (!data) status.textContent = "正在讀取各關策略數…";
      try {
        const next = await FX.get("/api/screen/_lifecycle", { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (next?.stages?.length !== 7 || !next.stages.every((s) => Array.isArray(s.rows))) throw new Error();
        data = next;
        FX.fill(path, data.stages.map((stage) => h("li", null, h("button.screen-lifecycle-stage", {
          type: "button", "data-stage": stage.key, "aria-controls": detail.id,
          "aria-label": `${stage.label}，${stage.count} 個策略`,
          onclick: () => showStage(selected === stage.key ? null : stage.key),
        }, h("span.screen-lifecycle-dot", { "aria-hidden": "true" }), h("span", null, stage.label), h("strong", null, FX.num(stage.count, 0))))));
        showStage(selected);
        FX.fill(status, `流程內 ${FX.num(data.total, 0)} 個策略　·　未納入 ${FX.num(data.omitted, 0)} 個　·　`,
          FX.timeNode(new Date().toISOString(), "sec", "讀取於 "));
        FX.fill(warnings, (data.warnings || []).map((message) => h("p.small.warn", { role: "status" }, message)));
        FX.clear(failure);
        refresh.textContent = "更新流程圖";
      } catch {
        if (controller.signal.aborted) return;
        if (!data) FX.clear(status);
        FX.fill(failure, h("div.warn", { role: "alert" }, data ? "更新失敗，仍顯示上次讀到的策略名單。" : "流程圖讀取失敗，請重試。"));
        refresh.textContent = "重試讀取流程圖";
      } finally {
        request = null;
        refresh.disabled = false;
      }
    }
    read();
    return { section, destroy() { request?.abort(); } };
  }

  function costReason(baseline) {
    if (baseline?.cost_state !== "verified") return "";
    if (baseline.cost_effect === "offset") return "平均每筆原有獲利，扣除交易成本後已無盈利。";
    if (baseline.cost_effect === "nonpositive") return "未扣除交易成本前，平均每筆已無盈利。";
    return "";
  }

  function rejectionPanel() {
    let data, request;
    const note = h("p.small.muted", { role: "status" });
    const content = h("div");
    const scope = h("select", { "aria-label": "落選記錄版本", onchange: draw },
      h("option", { value: "current" }, "目前版本"), h("option", { value: "stale" }, "舊版本"),
      h("option", { value: "unknown" }, "版本待核"));
    const refresh = h("button.btn.ghost", { type: "button", onclick: read }, "查看落選原因");
    scope.disabled = true;
    const section = h("section.panel", { "aria-labelledby": "screen-rejections-title" },
      h("div.screen-lifecycle-head", null, h("h3#screen-rejections-title", null, "落選原因"),
        h("div.toolbar", null, scope, refresh)), note, content);
    const pips = (v) => typeof v === "number" ? FX.num(v, 4) : "未知";

    function list(rows, near = false) {
      if (!rows.length) return h("p.small.muted", null, "目前沒有符合條件的策略。");
      const cols = [
        { key: "code", label: "策略", fmt: (code, r) => h("a", { href: strategyLink(code) },
          `${r.name && r.name !== code ? r.name + " · " : ""}${code} v${r.version ?? "？"}`) },
        { key: "gate", label: "落選關卡", fmt: (v, r) => v ? h("div", null, `${v} · ${v2GateName(v)}`,
          costReason(r) ? h("div.small.muted", null, costReason(r)) : null) : "待核" },
        { key: "net_pips", label: "首輪淨期望（點／筆）", fmt: pips },
      ];
      if (near) cols.push({ key: "lower_pips", label: "統計下界（點）", fmt: pips },
        { key: "gap_to_zero_pips", label: "距零（點）", fmt: pips });
      else {
        const costValue = (v, r) => r.cost_state === "inconsistent" ? "待核對" : pips(v);
        cols.push({ key: "gross_pips", label: "毛期望（點／筆）", fmt: costValue },
          { key: "cost_pips", label: "成本（點／筆）", fmt: costValue });
      }
      return FX.sortableTable(cols, rows, { pageSize: 10, rowKey: "code" });
    }

    function draw() {
      if (!data) return;
      const cohort = data.cohorts[scope.value];
      const rows = data.records.filter((r) => r.cohort === scope.value);
      const causes = Object.entries(data.reason_labels).map(([key, label]) => {
        const count = cohort.reasons[key] || 0;
        return h("details", null, h("summary", null, `${label}（${count}）`), list(rows.filter((r) => r.reason === key)));
      });
      const netLosses = rows.filter((r) => r.reason === "net" && ["1", "2", "A1"].includes(r.gate));
      const offset = netLosses.filter((r) => r.cost_effect === "offset").length;
      const before = netLosses.filter((r) => r.cost_effect === "nonpositive").length;
      const unknown = netLosses.length - offset - before;
      const split = [offset && `${offset} 份獲利被交易成本抵銷`, before && `${before} 份扣成本前已無盈利`,
        unknown && `${unknown} 份缺少可核對的成本`].filter(Boolean);
      const interrupted = scope.value === "current" && Array.isArray(data.backlog)
        ? data.backlog.filter((r) => ["tune_upload", "tune_memory"].includes(r.category)) : [];
      FX.fill(content, h("p.small.muted", null, `共 ${cohort.count} 份首輪記錄。點選原因可看名單。`),
        split.length ? h("p.small", null, "首輪基準未獲利的策略中，" + split.join("，") + "。") : null, causes,
        interrupted.length ? h("details", null, h("summary", null, `尚無首輪結果，曾中斷調優（${interrupted.length}）`),
          interrupted.map((r) => h("p.small", null, h("a", { href: tuningLink(r.code) }, `${r.code} v${r.version}`),
            "　", r.detail))) : null,
        h("h4", null, "差一點合格"), h("p.small.muted", null,
          `已達筆數要求、淨期望為正，且落選關卡的統計下界距零不超過 ${data.near_zero_pips} 點。通過該關仍須大於零。`),
        list(cohort.near_misses, true));
    }

    async function read() {
      if (request) return;
      request = new AbortController();
      const { signal } = request;
      refresh.disabled = true;
      if (!data) note.textContent = "正在讀取首輪記錄…";
      try {
        const next = await FX.get("/api/screen/_diagnose", { signal, token: true });
        if (signal.aborted) return;
        if (!Array.isArray(next?.records) || !next?.reason_labels || !next?.cohorts?.[scope.value]) throw new Error();
        data = next;
        scope.disabled = false;
        draw();
        note.textContent = next.warnings?.length ? "部分資料尚待核對，名單只列出可辨識的記錄。" : "";
        refresh.textContent = "更新落選原因";
      } catch {
        if (!signal.aborted) {
          note.textContent = data ? "更新失敗，目前顯示上次讀取的記錄。" : "落選原因讀取失敗。";
          refresh.textContent = "重試讀取落選原因";
        }
      } finally {
        refresh.disabled = false;
        request = null;
      }
    }
    note.textContent = "查看首輪落選的主要原因與接近合格的策略。";
    return { section, read, destroy() { request?.abort(); } };
  }

  FX.views.screenList = function (main, query) {
    FX.setTitle("策略篩選");
    const jobsBox = h("div", null, FX.loading("讀取篩選任務…"));
    const queueSummary = h("div.screen-queue-summary", { role: "status" });
    const jobTools = h("div.screen-job-tools");
    const jobsError = h("div");
    const queueReadNotice = h("div.screen-queue-notice");
    const strategyReadNotice = h("div");
    const fromShortcut = query?.get("view") === "tasks";
    const heading = h("h3#screen-tasks-title", { tabIndex: -1, "aria-describedby": fromShortcut ? "screen-task-hint" : null }, "篩選任務");
    const taskFeedback = h("div.screen-batch-feedback");
    const autoSwitch = h("input", { type: "checkbox", role: "switch", "aria-describedby": "auto-screen-status",
      onchange: changeAutoDispatch });
    const autoStatus = h("span.small.muted#auto-screen-status");
    const autoControl = h("div.screen-auto-control", { hidden: true },
      h("label", null, autoSwitch, "空閒時自動篩選"), autoStatus);
    const taskBody = h("div.screen-job-panel", null,
      h("div.screen-list-task-head", null, heading, queueSummary, autoControl),
      fromShortcut ? h("p.sr-only#screen-task-hint", null, "頁首任務捷徑只定位到清單，不會提交任務或執行 CLI 的 --tune-only／--rerun，也不會消耗保留段或正式資料。") : null,
      jobsError, queueReadNotice, taskFeedback, jobsBox);
    const historical = historicalDataPanel();
    const lifecycle = lifecyclePanel();
    const rejections = rejectionPanel();
    const batch = h("div.screen-batch", { hidden: true });
    const box = h("div", null, FX.loading());
    const catalogHeading = h("h3#screen-strategies-title", { tabIndex: -1 }, "策略列表");
    const introduction = h("div.page-head.screen-list-head", null, h("h2", null, "策略篩選"),
      h("button.btn", { type: "button", onclick: () => {
        catalogHeading.focus({ preventScroll: true });
        catalogHeading.scrollIntoView({ block: "start" });
      } }, "選擇策略"));
    const catalog = h("section.screen-list-catalog", { "aria-labelledby": "screen-strategies-title" },
      catalogHeading, strategyReadNotice, batch, box);
    const tool = (label, content, warning) => h("details.screen-list-tool", null,
      h("summary", null, label, warning ? h("span.screen-tool-warning", null, warning) : null), content);
    const lifecycleTool = tool("策略生命週期", lifecycle.section, "資料待確認");
    const rejectionTool = tool("落選原因", rejections.section);
    rejectionTool.addEventListener("toggle", function firstRead() {
      if (!rejectionTool.open) return;
      rejectionTool.removeEventListener("toggle", firstRead);
      rejections.read();
    });
    const cacheTool = tool("歷史資料同步", historical.section, "狀態待確認");
    const projectionTool = tool("進階診斷", null, "部分狀態待確認");
    const center = h("section.panel.screen-list-tasks", { "aria-labelledby": "screen-tasks-title" },
      h("div#screen-tasks", null, taskBody, jobTools), lifecycleTool, rejectionTool, cacheTool, projectionTool);
    main.append(introduction, center, catalog);
    const stopProjection = FX.mountProjection(projectionTool, "screen", null, "#/screen");
    if (fromShortcut) requestAnimationFrame(() => {
      if (!center.isConnected) return;
      heading.focus({ preventScroll: true });
      center.scrollIntoView({ block: "start" });
    });

    const selected = new Map();
    const eligibility = new Map();
    const pausedGrids = new Map();
    const recovering = new Set();
    const checks = new Map();
    const count = h("span.small.muted.screen-selected", { role: "status" });
    const worker = h("select", { "aria-label": "執行工作站" });
    const result = h("div.screen-batch-feedback");
    const removed = h("div.screen-batch-feedback.small.muted", { role: "status" });
    const submit = h("button.btn.primary", { type: "button", onclick: runBatch }, "加入篩選隊列");
    const clear = h("button.btn.ghost", { type: "button", onclick: () => { selected.clear(); capNote = ""; updateSelection(); } }, "清除勾選");
    const batchActions = h("div.toolbar.screen-dispatch", { role: "group", "aria-label": "批次篩選", hidden: true },
      h("label", { title: WORKER_HELP }, "執行工作站", worker), count, submit, clear);
    batch.append(batchActions, removed, result);
    let destroyed = false, queueReady = false, queueSnapshotLoaded = false, submitting = false;
    let autoEnabled = null, autoSaving = false;
    let jobsKey = "", terminalKey = null, tableKey = null, eligibilityKey = "";
    let table = null, data = null, capNote = "";
    const view = loadView();
    let returnCode = query?.get("focus");
    const presets = [["name", "策略名稱", { sortKey: "name", asc: true }], ...SORT_PRESETS];
    let sort = view.sort;
    const filter = { status: view.status, symbol: view.symbol, timeframe: view.timeframe, q: view.q };
    const allBox = h("input", { type: "checkbox", "aria-label": "全選目前列表中可勾選的策略", onchange: toggleAll });
    const allPick = h("label.pick", { title: "全選目前列表中可勾選的策略", onclick: (e) => e.stopPropagation() }, allBox);
    const statusSel = h("select", { "aria-label": "狀態", onchange: () => { filter.status = statusSel.value; changed(); } });
    const symbolSel = h("select", { "aria-label": "品種", onchange: () => { filter.symbol = symbolSel.value; changed(); } });
    const tfSel = h("select", { "aria-label": "週期", onchange: () => { filter.timeframe = tfSel.value; changed(); } });
    const search = h("input", { type: "search", placeholder: "搜尋代號或名稱", "aria-label": "搜尋代號或名稱", value: filter.q,
      oninput: () => { filter.q = search.value; changed(); } });
    const sortSel = h("select", { "aria-label": "排序", onchange: () => {
      const preset = presets.find(([k]) => k === sortSel.value);
      if (!preset) return;
      sort = { ...preset[2] };
      saveView(filter, sort);
      draw();
    } });
    const filterBar = h("div.toolbar.screen-filters", null,
      h("label", null, "狀態", statusSel), h("label", null, "品種", symbolSel), h("label", null, "週期", tfSel),
      h("label", null, "搜尋", search), h("label", null, "排序", sortSel));
    const tableBox = h("div.screen-list-table-box#screen-strategy-rows");
    const notes = h("div.small.muted.screen-table-notes", { hidden: true });
    let detailed = false;
    const detailToggle = h("button.btn.ghost", { type: "button", "aria-expanded": "false", "aria-controls": "screen-strategy-rows",
      onclick: () => {
        detailed = !detailed;
        detailToggle.setAttribute("aria-expanded", String(detailed));
        detailToggle.textContent = detailed ? "收合進階欄位" : "進階欄位";
        notes.hidden = !detailed;
        draw();
      } }, "進階欄位");
    filterBar.appendChild(detailToggle);
    const strategyView = h("div.screen-list-strategies", null, filterBar, notes, tableBox);

    function changed() {
      capNote = "";
      saveView(filter, sort);
      draw();
    }

    // The batch endpoint cannot pin retry_of. A plain resubmission can only
    // return the old receipt, so use the explicit retry control for these rows.
    const batchEligible = (s, version) => s?.eligible && s.version === version &&
      !["retry", "review"].includes(s.recovery?.kind) && !["error", "interrupted", "skipped"].includes(s.state);
    function updateSelection() {
      const size = selected.size;
      batchActions.hidden = size === 0;
      let hidden = 0;
      for (const code of selected.keys()) if (!checks.has(code)) hidden++;
      const label = `已勾選 ${size} 項` + (hidden ? `（其中 ${hidden} 項不在目前篩選中）` : "") + "（每批最多 50 項）" + (capNote ? capNote : "");
      if (count.textContent !== label) count.textContent = label;
      submit.disabled = !queueReady || submitting || size === 0;
      clear.disabled = submitting || size === 0;
      worker.disabled = !queueReady || submitting;
      for (const [code, { input, label: pick, version }] of checks) {
        const s = eligibility.get(code);
        const valid = batchEligible(s, version);
        input.checked = selected.get(code) === version;
        input.disabled = submitting || (!input.checked && (!queueReady || !valid || size >= BATCH_CAP));
        const why = !valid ? s?.reasons?.join("、") || (s?.eligible ? "請點開策略核對上次篩選" : "請先凍結目前版本")
          : size >= BATCH_CAP && !input.checked ? "每批最多 50 項" : "";
        pick.title = why || `勾選 ${code} v${version}`;
        input.setAttribute("aria-label", `勾選 ${code}` + (why ? "，" + why : ""));
      }
      const items = visibleItems();
      const valid = items.filter((i) => i.valid);
      const have = valid.filter((i) => selected.get(i.code) === i.version).length;
      allBox.checked = valid.length > 0 && have === valid.length;
      allBox.indeterminate = have > 0 && have < valid.length;
      allBox.disabled = submitting || !queueReady || (!valid.length) || (!have && size >= BATCH_CAP);
    }

    /** 目前表格裡的行（依顯示順序）及各自能否勾選。 */
    function visibleItems() {
      return Array.from(checks, ([code, { version }]) => {
        const s = eligibility.get(code);
        return { code, version, valid: Boolean(batchEligible(s, version)) };
      });
    }

    function toggleAll() {
      const plan = planSelectAll(visibleItems(), selected, BATCH_CAP);
      capNote = "";
      if (plan.action === "clear") for (const code of plan.codes) selected.delete(code);
      else {
        for (const [code, version] of plan.add) selected.set(code, version);
        if (plan.skipped) capNote = `。已勾選到上限，另有 ${plan.skipped} 項沒有勾選`;
      }
      updateSelection();
    }

    function renderStrategies(d) {
      const key = JSON.stringify(d);
      if (key === tableKey) return;
      tableKey = key;
      data = d;
      if (!d.strategies.length) {
        table = null;
        checks.clear();
        FX.fill(box, FX.empty("還沒有策略", "凍結策略後可啟動篩選。"));
        return;
      }
      if (strategyView.parentNode !== box) FX.fill(box, strategyView);
      draw();
    }

    function setOptions(sel, options, value) {
      const key = JSON.stringify(options);
      if (sel.dataset.optionsKey !== key) {
        sel.dataset.optionsKey = key;
        FX.fill(sel, options.map(([v, text]) => h("option", { value: v }, text)));
      }
      sel.value = value;
    }

    function tableRows() {
      return data.strategies.map((row) => {
        const s = eligibility.get(row.code);
        const paused = pausedGrids.get(row.formal_tuning?.grid_id);
        if (paused && paused.code === row.code && paused.version === row.freeze?.version) {
          row = { ...row, formal_tuning: { ...row.formal_tuning,
            grid_progress: { status: "paused", memory: paused.message?.includes("記憶體不足"),
              ...row.formal_tuning.grid_progress } } };
        }
        return s && s.version === row.freeze?.version
          ? { ...row, eligible: s.eligible, legacy_screen: s.legacy_screen, job_state: s.state,
            legacy_disposition: s.legacy_disposition === undefined ? row.legacy_disposition : s.legacy_disposition } : row;
      });
    }

    function refreshFilterOptions(rows = tableRows()) {
      const uniq = (k) => Array.from(new Set(rows.map((r) => r[k]).filter(Boolean))).sort();
      const symbols = uniq("symbol"), tfs = uniq("timeframe");
      if (filter.symbol && !symbols.includes(filter.symbol)) filter.symbol = "";
      if (filter.timeframe && !tfs.includes(filter.timeframe)) filter.timeframe = "";
      const counts = statusCounts(rows, filter);
      setOptions(statusSel, STATUS_FILTERS.map(([k, label]) => [k, `${label}（${counts[k]}）`]), filter.status);
      setOptions(symbolSel, [["", "全部"], ...symbols.map((v) => [v, v])], filter.symbol);
      setOptions(tfSel, [["", "全部"], ...tfs.map((v) => [v, v])], filter.timeframe);
      const preset = presets.find(([, , p]) => p.sortKey === sort.sortKey && p.asc === sort.asc);
      setOptions(sortSel, [...presets.map(([k, label]) => [k, label]), ["", "按表頭排序"]], preset ? preset[0] : "");
    }

    function verdict(r) {
      const state = (tone, label) => h("div.screen-table-status", null, FX.dot(tone), h("div", null, label));
      if (activeJob({ state: r.job_state })) return state(r.job_state === "running" ? "run" : "idle", JOB_STATE[r.job_state][0]);
      if (needsLegacy(r)) return state("warn", "舊版資格待核對");
      if (r.tune_required) {
        const tune = r.tune_required && !r.tune_excluded && r.formal_tuning;
        return state(tune ? tuningConclusion(tune)[0] : "idle", resultCell(null, r));
      }
      if (r.record_state === "current") {
        if (r.cohort_status === "pending_cohort") return state("run", "等待同批裁定");
        if (r.cohort_status === "redundant") return state("idle", "與同批策略重複");
        if (r.cohort_status === "batch_cancelled") return state("idle", "批次已取消");
        if (r.passed) return state("ok", r.ruleset_id === "two_round_v2" ? "首輪合格" : "篩選通過");
        if (r.stopped_at != null) return state("idle", "未通過 · " + (r.gate_results?.[r.stopped_at]?.name || v2GateName(r.stopped_at)));
        return state("warn", "結果待確認");
      }
      if (r.freeze?.status !== "frozen") return state(r.freeze?.status === "mismatch" ? "warn" : "idle", r.freeze?.label || "凍結狀態待確認");
      if (r.job_state === "error" || r.job_state === "interrupted") return state("warn", "篩選中斷");
      if (r.job_state === "skipped") return state("idle", "預檢已略過");
      if (r.record_state === "stale") return state("warn", "結果屬於舊版本，需重篩");
      if (!queueReady) return state("idle", "送篩資格待確認");
      if (r.eligible === true) return state("ok", "可加入篩選");
      if (r.eligible === false) return state("idle", "暫不能送篩");
      return state("idle", "送篩資格待確認");
    }

    function draw() {
      if (!data) return;
      const allRows = tableRows();
      refreshFilterOptions(allRows);
      const scroll = table?.scrollLeft || 0;
      const focus = document.activeElement?.dataset?.screenCode;
      const legacyFocus = document.activeElement?.dataset?.legacyCode;
      const tuningFocus = document.activeElement?.dataset?.tuningCode;
      const linkFocus = document.activeElement?.dataset?.focusKey;
      checks.clear();
      const rows = filterRows(allRows, filter);
      const notesText = detailed ? h("p", null, "「未查」表示前置條件未通過，「未跑」表示尚未篩選。各策略採用記錄中的規則版本。",
        data.summary_time ? [" 相關性比較於 ", FX.timeNode(data.summary_time), "。"] : " 尚無全部策略的相關性比較。") : null;
      tableBox.classList.toggle("screen-table-detailed", detailed);
      tableBox.classList.toggle("screen-legacy-only", rows.length > 0 && rows.every(needsLegacy));
      if (!rows.length) {
        table = null;
        FX.fill(tableBox, h("p.muted.screen-filter-empty", { role: "status" }, "沒有符合目前篩選的策略。",
          h("button.btn.ghost", { type: "button", onclick: () => {
            Object.assign(filter, { status: "all", symbol: "", timeframe: "", q: "" });
            search.value = "";
            changed();
          } }, "清除篩選")));
        FX.fill(notes, notesText);
        updateSelection();
        return;
      }
      function decision(v, r) {
        const summary = detailed && (v || hasLegacy(r)) ? resultCell(v, r) : verdict(r);
        if (!hasLegacy(r)) return summary;
        const label = needsLegacy(r) ? "處理舊版" : "舊版紀錄";
        return h("div.screen-row-decision", null, summary,
          h("a.btn.ghost", { href: legacyLink(r.code), "data-legacy-code": r.code,
            "aria-label": `${label} ${r.code} v${r.freeze.version}` }, label));
      }
      const cols = [
        { key: "selected", label: allPick, sortable: false, fmt: (_, r) => {
          const version = r.freeze.version;
          const input = h("input", { type: "checkbox", "data-screen-code": r.code, onchange: () => {
            if (input.checked) selected.set(r.code, version); else selected.delete(r.code);
            capNote = "";
            updateSelection();
          } });
          const label = h("label.pick", { onclick: (e) => e.stopPropagation() }, input);
          checks.set(r.code, { input, label, version });
          return label;
        } },
        { key: "name", label: "策略名稱", get: (r) => r.name || r.code,
          fmt: (v, r) => h("div.screen-code-links", null,
            h("a.strategy-table-link", { href: rowLink(r), title: v, "data-focus-key": "screen-name-" + r.code,
              "aria-label": `打開策略 ${r.code}${r.name ? "：" + r.name : ""}` }, v || "—"),
            !detailed && r.freeze?.version ? h("span.screen-version", null, "v" + r.freeze.version) : null) },
        { key: "symbol", label: detailed ? "品種" : "品種／週期", fmt: (v, r) =>
          detailed ? v || "—" : [v, r.timeframe].filter(Boolean).join(" · ") || "—" },
        { key: "stop_reason", label: "篩選結果", get: (r) => r.stop_reason || "",
          fmt: decision },
      ];
      const diagnostics = [
        { key: "code", label: "代號", fmt: (v) => v, cls: () => "mono" },
        { key: "timeframe", label: "週期", fmt: (v) => v || "—" },
        { key: "freeze", label: "凍結", get: (r) => r.freeze.status, fmt: (_, r) => freezeBadge(r.freeze) },
        { key: "criteria", label: "篩選條件", get: (r) => r.gate_statuses,
          fmt: (_, r) => h("span.criteria-statuses", null,
            Object.entries(r.gate_results || {}).map(([id, gate]) => h("span.criteria-status", { title: gate.name || id },
              `${id} `, stCell(gate.status)))) },
        { key: "passed_gates", label: "已過", title: "目前規則版本中已通過的條件數", num: true, get: passedGates, fmt: (_, r) => gateCountText(r) },
        { key: "corr", label: "相關性", get: corrText, fmt: (v) => v },
        { key: "screened_at", label: "最後篩選", get: (r) => FX.toSec(r.screened_at), fmt: (v, r) => h("span", null, v ? FX.timeNode(v) : "未篩選", stale(r)) },
      ];
      if (![...cols, ...diagnostics].some((c) => c.key === sort.sortKey && c.sortable !== false)) sort = { sortKey: "code", asc: true };
      if (detailed) cols.push(...diagnostics);
      else {
        // 保留技術欄位的排序鍵，收合時只建立目前排序用的欄。
        const sortColumn = diagnostics.find((c) => c.key === sort.sortKey);
        if (sortColumn) cols.push({ ...sortColumn, optional: true });
      }
      table = FX.sortableTable(cols, rows, { ...sort, tableClass: "screen-strategy-table", focusScope: "screen-strategy-table",
        onSort: (next) => {
          sort = next;
          checks.clear();                                  // 重畫時依新的顯示順序重新登記
          saveView(filter, sort);
          refreshFilterOptions();
          queueMicrotask(updateSelection);
        },
        onRow: (r) => FX.go(rowLink(r)) });
      FX.fill(tableBox, table);
      FX.fill(notes, notesText);
      table.scrollLeft = scroll;
      updateSelection();
      if (focus) checks.get(focus)?.input.focus({ preventScroll: true });
      if (legacyFocus) table.querySelector(`a[data-legacy-code="${CSS.escape(legacyFocus)}"]`)?.focus({ preventScroll: true });
      if (tuningFocus) table.querySelector(`a[data-tuning-code="${CSS.escape(tuningFocus)}"]`)?.focus({ preventScroll: true });
      if (linkFocus) table.querySelector(`[data-focus-key="${CSS.escape(linkFocus)}"]`)?.focus({ preventScroll: true });
      if (returnCode && rows.some((r) => r.code === returnCode)) {
        const key = "screen-name-" + returnCode;
        returnCode = null;
        requestAnimationFrame(() => {
          const link = table?.querySelector(`[data-focus-key="${CSS.escape(key)}"]`);
          if (!link?.isConnected) return;
          link.focus({ preventScroll: true });
          link.scrollIntoView({ block: "nearest" });
        });
      }
    }

    let strategyReadGeneration = 0, strategyReadAt = null, queueReadAt = null, strategyRequestedAt = 0;
    async function loadStrategies() {
      const generation = ++strategyReadGeneration;
      strategyRequestedAt = Date.now();
      try {
        const data = await FX.get("/api/screen");
        if (!destroyed && generation === strategyReadGeneration) {
          strategyReadAt = new Date().toISOString();
          FX.clear(strategyReadNotice);
          renderStrategies(data);
        }
      } catch (e) {
        if (!destroyed && generation === strategyReadGeneration && data) {
          FX.sourceFailure(strategyReadNotice, strategyReadAt, "策略篩選", e);
        } else if (!destroyed && generation === strategyReadGeneration && !data) {
          tableKey = null;
          FX.fill(box, FX.errorBox(e.message, loadStrategies));
        }
      }
    }

    function showAutoDispatch(auto) {
      if (autoSaving) return;
      autoEnabled = typeof auto?.enabled === "boolean" ? auto.enabled : null;
      autoControl.hidden = autoEnabled === null;
      autoSwitch.disabled = !queueReady || autoEnabled === null;
      autoSwitch.checked = autoEnabled === true;
      if (autoControl.hidden) return;
      const modes = { enabled: "已開啟", maintenance: "維護排空中", starting: "正在檢查算力", disabled: "已關閉", error: auto.message || "派單異常" };
      autoStatus.textContent = modes[auto.state] || "狀態待確認";
      autoStatus.title = auto.last_checked ? "上次檢查 " + FX.fmtTime(auto.last_checked) : "";
    }

    async function changeAutoDispatch() {
      if (destroyed || !queueReady || autoEnabled === null || autoSaving) return;
      const enabled = autoSwitch.checked;
      autoSaving = true;
      autoSwitch.disabled = true;
      FX.clear(taskFeedback);
      try {
        const status = await FX.post("/api/screen/auto-dispatch", { enabled });
        autoSaving = false;
        if (!destroyed) showAutoDispatch(status);
      } catch (e) {
        if (!destroyed) {
          autoSwitch.checked = autoEnabled;
          FX.fill(taskFeedback, h("p.small.neg", { role: "alert" }, "自動派單設定未能確認：" + e.message));
        }
      } finally {
        autoSaving = false;
        if (!destroyed) loadQueue();
      }
    }

    function renderJobs(jobs, summary, workers) {
      const strategies = Array.from(eligibility.values());
      const key = JSON.stringify([jobs, summary, workers, strategies, Array.from(recovering)]);
      if (jobsKey === key) { updateElapsed(jobsBox); return; }
      jobsKey = key;
      const scroll = jobsBox.querySelector(".screen-task-list")?.scrollTop || 0;
      const active = jobs.filter(activeJob);
      const recent = jobs.filter((job) => !activeJob(job));
      const attention = strategies.filter((s) => s.recovery || (s.recovery === undefined &&
        !s.legacy_screen && s.record_state !== "current" && ["error", "interrupted"].includes(s.state)));
      const row = (job) => h("li.screen-task", { "data-job": job.id },
        h("div.screen-task-name", null, h("a", { href: strategyLink(job.code), title: job.code,
          "data-screen-task": job.id, "data-focus-key": `screen-task-${job.id}-link` }, job.name || job.code),
          job.version ? h("span.small.muted", null, `v${job.version}`) : null),
        jobIndicator(job, workers, cancelQueued),
        !activeJob(job) && job.finished ? h("span.small.muted.screen-task-time", null, FX.timeNode(job.finished, "min", "", "time")) : null);
      const running = summary?.running ?? active.filter((j) => j.state === "running").length;
      const queued = summary?.queued ?? active.filter((j) => j.state === "queued").length;
      const counts = [[attention.length, "待處理"], [running, "運行中"], [queued, "排隊中"]]
        .filter(([n]) => n > 0).map(([n, label]) => `${n} 項${label}`);
      FX.fill(queueSummary, FX.dot(attention.length ? "warn" : running ? "run" : "ok"),
        counts.length ? counts.join("，") : "目前沒有待處理的篩選任務");
      const groups = new Map();
      for (const job of recent) {
        const groupKey = job.code + ":" + job.version;
        if (!groups.has(groupKey)) groups.set(groupKey, []);
        groups.get(groupKey).push(job);
      }
      const history = Array.from(groups.values(), (attempts) => {
        const latest = attempts[0];
        const strategy = eligibility.get(latest.code);
        const failed = attempts.some((j) => j.state === "error" || j.state === "interrupted");
        let label = JOB_STATE[latest.state]?.[0] || latest.state;
        if (failed && (latest.state === "done" || (strategy?.record_state === "current" && strategy.record_version === latest.version))) label = "已恢復";
        else if ((strategy?.legacy_screen || strategy?.legacy_disposition) && strategy.version === latest.version)
          label = legacyStatus(strategy.legacy_disposition);
        else if (latest.version < strategy?.version) label = "舊版";
        return h("details.screen-attempt-group", { "data-refresh-key": `screen-history-${latest.code}-v${latest.version}` },
          h("summary", null, `${latest.name || latest.code} · v${latest.version} · ${label}（${attempts.length} 筆）`),
          (strategy?.legacy_screen || strategy?.legacy_disposition) && strategy.version === latest.version
            ? h("a.btn.ghost", { href: legacyLink(strategy.code) }, "處理舊版") : null,
          h("ul.screen-task-rows", null, attempts.map(row)));
      });
      const attentionRow = (s) => {
        const action = s.recovery || { kind: "review", reason: s.reasons?.join("、") };
        const attempts = groups.get(s.code + ":" + s.version) || [];
        const last = action.job_id ? attempts.find((job) => job.id === action.job_id) : attempts[0];
        const cause = last && ["error", "interrupted"].includes(last.state) ? screenFailureText(last, workers) : "";
        const review = action.reason && action.reason !== last?.message && action.reason.length <= 160 && !/[\r\n]/.test(action.reason)
          ? action.reason : "";
        const reason = action.kind === "new_version" ? `前次篩選為 v${action.from_version}，新版已凍結。`
          : [cause, review !== cause && review].filter(Boolean).join(" ") || "上次篩選未完成，原因待確認。";
        return h("li.screen-task.screen-task-attention", null, h("div.screen-task-name", null,
          h("a", { href: strategyLink(s.code), title: s.code, "data-focus-key": "screen-review-" + s.code }, s.name || s.code),
          s.version ? h("span.small.muted", null, `v${s.version}`) : null),
          h("div.small.screen-task-reason", null, reason),
          action.kind === "review" ? h("a.btn.ghost", { href: strategyLink(s.code), "data-focus-key": "screen-reason-" + s.code }, "查看原因") :
            h("button.btn", { type: "button", "data-screen-recovery": s.code, "data-focus-key": "screen-recover-" + s.code,
              disabled: !queueReady || recovering.has(s.code), onclick: (event) => recover(s, event.currentTarget) }, recoveryLabel(s)));
      };
      function taskGroup(key, label, items, render) {
        if (!items.length) return null;
        const preview = 3;
        return h("div.screen-task-group", null, attention.length && active.length ? h("h4", null, label) : null,
          h("ul.screen-task-rows", { "aria-label": label }, items.slice(0, preview).map(render)),
          items.length > preview ? h("details.screen-extra-tasks", { "data-refresh-key": "screen-more-" + key },
            h("summary", null, `其餘 ${items.length - preview} 項${label}`),
            h("ul.screen-task-rows", { "aria-label": "其餘" + label }, items.slice(preview).map(render))) : null);
      }
      const list = h("div.screen-task-list", null, taskGroup("attention", "待處理", attention, attentionRow),
        taskGroup("active", "排隊及執行中的任務", active, row));
      const occupancy = workerOccupancy(workers, jobs);
      const issues = workers.filter((w) => w.id !== "auto" && w.enabled !== false).map((w) => {
        const label = ["offline", "incompatible", "ssh_online"].includes(w.state) ? workerState(w) : lowMemory(w) ? "記憶體不足" : "";
        return label ? `${stationName(w.id, w.label)} ${label}` : null;
      }).filter(Boolean);
      const workerSummary = issues.length > 2 ? `${issues.length} 台需留意` : issues.join("、");
      FX.refreshDetails(jobTools,
        recent.length ? h("details.screen-task-history", { "data-refresh-key": "screen-job-history" },
          h("summary", null, `歷史紀錄（${recent.length} 筆）`), history) : null,
        occupancy ? h("details", { "data-refresh-key": "screen-worker-occupancy" },
          h("summary", null, "工作站狀態", workerSummary ? h("span.screen-worker-warning", null, workerSummary) : null), occupancy) : null);
      FX.refreshDetails(jobsBox, list);
      list.scrollTop = scroll;
    }

    function invalidateQueue() {
      const wasReady = queueReady;
      queueReady = false;
      autoSwitch.disabled = true;
      // 保留選取和上次結果，但不能繼續顯示可送篩。恢復時即使內容相同也要更新結論。
      if (wasReady && data?.strategies.length) {
        eligibilityKey = "";
        draw();
      } else updateSelection();
    }

    async function readQueue(signal) {
      try {
        const d = await FX.get(QUEUE_PATH, { signal });
        if (signal.aborted || submitting) return;
        queueReady = true;
        queueSnapshotLoaded = true;
        queueReadAt = new Date().toISOString();
        FX.clear(queueReadNotice);
        FX.clear(jobsError);
        eligibility.clear();
        for (const s of d.strategies) eligibility.set(s.code,
          s.legacy_screen === undefined ? applyLegacyRefusal(s, d.jobs.find((j) => j.code === s.code)) : s);
        const changed = [];
        for (const [code, version] of selected) {
          const strategy = eligibility.get(code);
          if (!batchEligible(strategy, version)) {
            selected.delete(code);
            changed.push(code);
          }
        }
        if (changed.length) removed.textContent = "可篩選狀態已更新，已取消勾選 " + changed.join("、") + "。";
        batch.hidden = false;
        syncWorkers(worker, d.workers);
        historical.setWorkers(d.workers);
        pausedGrids.clear();
        for (const w of d.workers) {
          for (const b of w.tuning?.batches || []) if (b.id && b.state === "paused") pausedGrids.set(b.id, b);
        }
        const nextEligibility = JSON.stringify([Array.from(eligibility.values(), (s) =>
          [s.code, s.version, s.state, s.eligible, s.legacy_screen, s.legacy_disposition, s.recovery?.kind]), [...pausedGrids]]);
        if (eligibilityKey !== nextEligibility && data?.strategies.length) draw();
        else updateSelection();
        eligibilityKey = nextEligibility;
        showAutoDispatch(d.auto_dispatch);
        renderJobs(d.jobs, d.summary, d.workers);
        const finished = JSON.stringify([
          d.jobs.filter((j) => !activeJob(j)).map((j) => j.id),
          d.strategies.map((s) => [s.code, s.version, s.record_state]),
        ]);
        const tuningDue = Date.now() - strategyRequestedAt >= 30000 && data?.strategies.some(
          (s) => s.formal_tuning && s.tune_required && !s.tune_excluded);
        if ((terminalKey !== null && terminalKey !== finished) || tuningDue) loadStrategies();
        terminalKey = finished;
      } catch (e) {
        if (signal.aborted) return;
        historical.setWorkers(null);
        if (submitting) return;
        invalidateQueue();
        if (e.status === 404) {
          if (queueSnapshotLoaded) {
            FX.sourceFailure(queueReadNotice, queueReadAt, "篩選任務", e);
          } else {
            batch.hidden = true;
            box.classList.add("screen-no-batch");
            FX.clear(jobsBox);
            FX.fill(jobsError, FX.errorBox("篩選任務待確認，暫時無法讀取隊列。", loadQueue));
          }
          return;
        }
        if (!jobsKey) FX.clear(jobsBox);
        if (jobsKey) FX.sourceFailure(queueReadNotice, queueReadAt, "篩選任務", e);
        else FX.fill(jobsError, FX.errorBox("暫時無法讀取篩選任務：" + e.message, loadQueue));
      } finally {
        if (!signal.aborted) {
          jobsBox.querySelectorAll("button[data-screen-recovery]").forEach((button) => {
            button.disabled = !queueReady || recovering.has(button.dataset.screenRecovery);
          });
          jobsBox.querySelectorAll("button[data-screen-cancel]").forEach((button) => { button.inert = !queueReady; });
          if (queueReady && box.classList.contains("screen-no-batch")) box.classList.remove("screen-no-batch");
        }
      }
    }
    const queuePoll = FX.visiblePoll(async (signal) => {
      await readQueue(signal);
      return box.classList.contains("screen-no-batch") ? 15000 : 2500;
    }, () => {
      historical.setWorkers(null);
      invalidateQueue();
      jobsBox.querySelectorAll("button[data-screen-recovery], button[data-screen-cancel]").forEach((button) => {
        if (button.hasAttribute("data-screen-recovery")) button.disabled = true;
        else button.inert = true;
      });
      if (queueSnapshotLoaded) FX.fill(queueReadNotice, h("p.small.muted", { role: "status" }, "正在更新篩選任務…"));
    });
    function loadQueue() { return queuePoll.refresh(true); }

    async function recover(strategy, button) {
      if (destroyed || !queueReady || recovering.has(strategy.code)) return;
      const action = strategy.recovery;
      const destination = action.worker === "local" ? "本機" : "自動選擇工作站";
      if (!window.confirm(`${recoveryLabel(strategy)}？\n${strategy.name || strategy.code} · ${destination}\n若流程進入驗證段，可能使用本版的一次驗證機會。`)) return;
      recovering.add(strategy.code);
      button.disabled = true;
      try {
        const receipt = await submitScreenJob(strategy, action.worker);
        const status = receipt?.deduplicated ? "已有任務，未重複排隊。" : "已排入篩選隊列。";
        if (!destroyed) FX.fill(taskFeedback, h("p.small", { role: "status" }, `${strategy.name || strategy.code} v${strategy.version} ${status}`));
        FX.refreshStatus();
      } catch (e) {
        if (!destroyed) FX.fill(taskFeedback, h("p.small.neg", { role: "alert" }, e.message));
      } finally {
        if (!destroyed) await loadQueue();
        recovering.delete(strategy.code);
        if (!destroyed) jobsBox.querySelectorAll("button[data-screen-recovery]").forEach((b) => {
          if (b.dataset.screenRecovery === strategy.code) b.disabled = !queueReady;
        });
      }
    }

    async function cancelQueued(job, button) {
      if (destroyed || !queueReady || !window.confirm(`取消 ${job.code} v${job.version} 的排隊？取消後可重新加入篩選隊列。`)) return;
      button.disabled = true;
      FX.clear(taskFeedback);
      try {
        await FX.post(jobCancelPath(job), {});
        if (!destroyed) FX.fill(taskFeedback, h("p.small", { role: "status" }, `已取消 ${job.code} v${job.version} 的排隊。`));
        FX.refreshStatus();
      } catch (e) {
        if (!destroyed) FX.fill(taskFeedback, h("p.small.neg", { role: "alert" }, e.message));
        button.disabled = false;
      } finally {
        if (!destroyed) loadQueue();
      }
    }

    async function runBatch() {
      if (!queueReady || submitting || !selected.size || destroyed) return;
      const items = Array.from(selected, ([code, version]) => ({ code, version }));
      const target = worker.value;
      if (!window.confirm(`將 ${items.length} 項策略加入篩選隊列，由「${worker.selectedOptions[0].textContent}」執行？各策略通過前四道門後才會檢查驗證段，符合條件的既有結果可能重用。`)) return;
      submitting = true;
      FX.clear(removed);
      updateSelection();
      FX.fill(result, h("p.small.muted", { role: "status" }, "正在送出篩選任務…"));
      try {
        const d = await FX.post(QUEUE_PATH, { items, worker: target });
        if (destroyed) { FX.refreshStatus(); return; }
        for (const job of d.jobs) selected.delete(job.code);
        const repeats = d.jobs.filter((job) => job.deduplicated).length;
        FX.fill(result, h("p.small", { role: "status" }, `已加入 ${d.jobs.length - repeats} 項` +
          (repeats ? `，${repeats} 項已有任務，未重複排隊` : "") + (d.rejected.length ? `，${d.rejected.length} 項未加入。` : "。")),
          d.rejected.length ? h("ul.screen-gate-reasons", { role: "alert" },
            d.rejected.map((item) => h("li.small", null, `${item.code}${item.version ? " v" + item.version : ""}：${item.reason}`))) : null);
        FX.refreshStatus();
      } catch (e) {
        if (!destroyed) FX.fill(result, h("p.small.neg", { role: "alert" }, e.message));
      } finally {
        submitting = false;
        if (!destroyed) {
          updateSelection();
          loadQueue();
        }
      }
    }

    loadStrategies();
    loadQueue();
    return { destroy() { destroyed = true; strategyReadGeneration++; queuePoll.destroy(); historical.destroy(); lifecycle.destroy(); rejections.destroy(); stopProjection(); } };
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
      body.push(h("p.small.muted", null, "動用於 ", FX.timeNode(g.ran_at), (g.reused ? "（重複篩選時沿用這次的結果，沒有再看驗證段）" : "") +
        (g.prior_uses ? `；這個版本之前已動用過 ${g.prior_uses} 次` : "") + "。驗證段每多看一次，它的參考價值就少一分。"));
    }
    return h("div.group", null, head, body);
  }

  function v2GateBlock(id, g) {
    const status = g.status || "unchecked";
    const title = h("h3", null, `${id === "correlation" ? "" : id + "　"}${v2GateName(id)}　`, stCell(status));
    const body = [];
    if (g.n_trades !== undefined) body.push(h("p.small", null, `${FX.num(g.n_trades, 0)} 筆 · 平均每筆 ${pips(g.expectancy_pips)}`));
    const ci = g.bootstrap || {};
    if (ci.sample_size !== undefined || g.family_n !== undefined) {
      body.push(h("p.small.muted", null, `樣本 ${ci.sample_size ?? g.n_trades ?? "—"} 筆 · 家族 N=${g.family_n ?? ci.family_n ?? "—"} · 信賴水準 ${g.confidence ? FX.pct(g.confidence) : "—"}`));
    }
    if (ci.iid_lower_bound !== undefined || ci.moving_block_lower_bound !== undefined) {
      body.push(h("p.small.muted", null, `逐筆獨立重抽樣下界 ${pips(ci.iid_lower_bound)} · 移動區塊重抽樣下界 ${pips(ci.moving_block_lower_bound)} · 採用較低值 ${pips(ci.lower_bound)}`));
    }
    if (g.positive_years_fraction !== undefined) {
      body.push(h("p.small.muted", null, `正期望年份 ${FX.num(g.positive_years, 0)} / ${FX.num(g.years_with_trades, 0)}（${FX.pct(g.positive_years_fraction)}） · 去最佳年份後 ${pips(g.after_best_profit_year_expectancy_pips)} · 去最佳成交後 ${pips(g.after_best_trade_trim_expectancy_pips)}`));
    }
    if (status === "pending_cohort") body.push(h("p.warn", null, "首輪統計已完成，等待同品種、同類候選裁定；目前不具備影子加入資格。"));
    else if (status === "batch_cancelled") body.push(h("p.small.muted", null, "批次已取消，首輪統計已保留。"));
    else if (status === "not_reached") body.push(h("p.small.muted", null, "前置條件未通過，未執行這項檢查。"));
    const rows = g.cases || g.tiers || [];
    for (const row of rows) body.push(h("p.small.muted", null, `${row.name || row.mode || "成本案例"} · 每筆 ${pips(row.metrics?.expectancy_pips)} · ${row.passed ? "通過" : "不通過"}`));
    if (g.note) body.push(h("p.small.muted", null, g.note));
    return h("section.group", null, title, body);
  }

  function historyNumber(key, value) {
    if (typeof value === "number") {
      if (/_usd$|balance|drawdown/i.test(key)) return FX.usd(value, /pnl|profit|expectancy/i.test(key));
      if (/_pct$|win_rate|ratio|fraction/i.test(key)) return FX.pct(value);
      if (/pips/i.test(key)) return FX.pips(value, true);
      return FX.num(value, Number.isInteger(value) ? 0 : 3);
    }
    if (typeof value === "boolean") return value ? "是" : "否";
    if (value === null || value === undefined) return "—";
    return typeof value === "string" ? value : JSON.stringify(value);
  }
  function historyMetrics(metrics) {
    return Object.entries(metrics || {}).map(([key, value]) =>
      h("div", null, h("dt", null, key), h("dd", null, historyNumber(key, value))));
  }
  function utcDate(iso) { return new Date(iso).toISOString().replace("T", " ").replace(/\.\d{3}Z$/, " UTC"); }
  function historyChartPanel(data, code, error, retry, addCleanup) {
    const panel = h("section.panel.screen-history", null, h("h3", null, "篩選區間圖表與逐筆結果"));
    panel.appendChild(h("p.warn.small", { role: "note" }, SCREEN_INTENT_WARNING));
    if (error) {
      panel.append(h("p.neg.small", { role: "alert" }, `圖表讀取失敗：${error}`),
        h("button.btn", { type: "button", onclick: retry }, "重試讀取圖表"));
      return panel;
    }
    const check = validHistoryChart(data, code);
    if (!check.ok) {
      panel.appendChild(h("p.warn", { role: "alert" }, check.reason));
      return panel;
    }
    for (const warning of check.warnings) panel.appendChild(h("p.warn.small", { role: "note" }, warning));
    if (!check.available) {
      panel.appendChild(h("p.small.muted", null, data.reason || check.reason));
      return panel;
    }
    const p = data.period, s = data.summary;
    const boundary = data.boundary;
    const edge = { time: Math.floor(Date.parse(boundary.time) / 1000),
      internal: Date.parse(boundary.time) < Date.parse(p.end_exclusive) };
    const edgeText = `${boundary.label} ${boundary.time.slice(0, 10)}${edge.internal ? "" : "（不含）"}`;
    panel.appendChild(h("p.small.muted.screen-history-period", null,
      h("span", null, `${p.label}（UTC）：${utcDate(p.start)} 至 ${utcDate(p.end_exclusive)}，終點不含。`),
      h("span.screen-history-edge-label", null, edgeText)));
    panel.appendChild(h("div.cards", null,
      h("div.card", null, h("div.card-label", null, "成交筆數"), h("div.card-value", null, FX.num(s.n_trades, 0))),
      h("div.card", null, h("div.card-label", null, "累計點數"), h("div.card-value", { class: FX.signClass(s.total_pips) }, FX.pips(s.total_pips, true))),
      h("div.card", null, h("div.card-label", null, "每筆期望"), h("div.card-value", { class: FX.signClass(s.expectancy_pips) }, s.expectancy_pips == null ? "—" : FX.pips(s.expectancy_pips, true))),
      h("div.card", null, h("div.card-label", null, "最大點數回撤"), h("div.card-value.neg", null, FX.pips(s.max_drawdown_pips)))));
    if (data.pips.length >= 2) {
      // 僅舊版九年開發段有內部分界。補一個沿用前值的定位點，不在調參段終點加成交。
      const rows = data.pips.map((x) => ({ ...x, time: Math.floor(Date.parse(x.time) / 1000) }));
      if (edge.internal && !rows.some((x) => x.time === edge.time)) {
        const index = rows.findIndex((x) => x.time > edge.time);
        const at = index < 0 ? rows.length : index;
        rows.splice(at, 0, { ...(rows[at - 1] || rows[0]), time: edge.time });
      }
      const curve = (key, title, color, compact = false) => historyPlot({
        points: rows.map((x) => ({ time: x.time, value: x[key] })), title, color, compact, boundary: edge,
      }, addCleanup);
      panel.append(h("h4", null, "累計點數（篩選口徑）"), curve("cum_pips", "點數", "#22c55e"),
        h("h4", null, "距前高回撤（點）"), curve("drawdown_pips", "回撤", "#ef4444", true));
    } else {
      panel.appendChild(h("p.small.muted", null, "此區間尚無足夠的成交資料可繪製曲線。"));
    }

    panel.appendChild(riskSimView(data.risk_sim, addCleanup));
    panel.appendChild(h("p.small", null, h("a", { href: "#/regime", onclick: () => {
      try { sessionStorage.setItem("fx.regime.strategy", code); } catch (_) { /* 忽略 */ } } }, "看這個策略的市況方格（波動 × 時段）"),
      h("span.muted", null, "　只有 M1／M15 策略有市況標籤")));
    // 年 × 月熱力方格（控制台計劃 P2-5）：每格月盈虧點數，顏色深淺按全表最大絕對值；右側為全年合計
    const monthGrid = (monthly, yearly) => {
      if (!monthly.length && !yearly.length) return h("p.small.muted", null, "沒有成交。");
      const byMonth = new Map(monthly.map((r) => [r.period, r]));
      const byYear = new Map(yearly.map((r) => [String(r.period), r]));
      const years = [...new Set([...monthly.map((r) => r.period.slice(0, 4)), ...byYear.keys()])].sort();
      const maxAbs = Math.max(1e-9, ...monthly.map((r) => Math.abs(Number(r.pnl_pips) || 0)));
      const cell = (r, isYear) => {
        if (!r || (!isYear && !Number(r.trades))) return h("td.month-cell.empty", { title: "沒有成交" }, "—");
        const v = Number(r.pnl_pips) || 0;
        const a = isYear ? 0 : Math.round(Math.min(1, Math.abs(v) / maxAbs) * 55);
        const style = a ? { background: `color-mix(in srgb, var(${v >= 0 ? "--ok" : "--fault"}) ${a}%, transparent)` } : {};
        return h(`td.month-cell${isYear ? ".year-total" : ""}`, { style, title: `${r.period}：${FX.pips(v, true)}，${FX.num(r.trades, 0)} 筆` },
          h("div", { class: FX.signClass(v) }, FX.pips(v, true)), h("div.small.muted", null, `${FX.num(r.trades, 0)} 筆`));
      };
      return h("div.table-wrap", null, h("table.grid.month-grid", null,
        h("thead", null, h("tr", null, h("th", null, "年"), ...Array.from({ length: 12 }, (_, i) => h("th.num", null, `${i + 1} 月`)), h("th.num", null, "全年"))),
        h("tbody", null, years.map((y) => h("tr", null, h("th", null, y),
          ...Array.from({ length: 12 }, (_, i) => cell(byMonth.get(`${y}-${String(i + 1).padStart(2, "0")}`), false)),
          cell(byYear.get(y), true))))));
    };
    panel.append(h("div.group", null, h("h4", null, "按年 × 月盈虧（出場時間，UTC）"), monthGrid(data.monthly, data.yearly),
      h("p.small.muted", null, "每格是該月平倉成交的點數與筆數；綠色盈利、紅色虧損，顏色越深金額越大；右欄為全年合計。")));

    panel.appendChild(h("h4", null, "各道篩選門與原因"));
    if (!data.gates.length) panel.appendChild(h("p.small.muted", null, "沒有可顯示的篩選門資料。"));
    for (const gate of data.gates) {
      const id = String(gate.id), metrics = historyMetrics(gate.metrics);
      panel.appendChild(h("section.group.screen-history-gate", null,
        h("h4", null, `${/^[A-D]\d$/.test(id) ? id : `第 ${id} 門`}　${v2GateName(id)}　`, stCell(gate.status)),
        h("p.small.muted", null, `${gate.period.label}（UTC）：${utcDate(gate.period.start)} 至 ${utcDate(gate.period.end_exclusive)}，終點不含。`),
        h("p", null, historyGateReason(gate)),
        metrics.length ? h("dl.kv", null, metrics) : h("p.small.muted", null, "沒有額外門檻數值。")));
    }

    const trades = data.trades || [];
    panel.appendChild(h("details.screen-history-trades", { "data-refresh-key": "screen-history-trades" },
      h("summary", null, `逐筆成交（${FX.num(trades.length, 0)} 筆）`),
      trades.length ? FX.sortableTable([
        { key: "entry_time", label: "入場（UTC）", fmt: (v) => utcDate(v) },
        { key: "exit_time", label: "出場（UTC）", fmt: (v) => utcDate(v) },
        { key: "direction", label: "方向", fmt: (v) => FX.dirText(v) },
        { key: "lots", label: "手數", num: true, fmt: (v) => FX.num(v, 3) },
        { key: "pnl_pips", label: "盈虧（點）", num: true, fmt: (v) => FX.pips(v, true), cls: FX.signClass },
        { key: "pnl_usd", label: "盈虧（美元）", num: true, fmt: (v) => FX.usd(v, true), cls: FX.signClass },
        { key: "n_partials", label: "分批平倉", num: true, fmt: (v) => FX.num(v, 0) },
        { key: "exit_reason", label: "出場原因" },
      ], trades) : h("p.small.muted", null, "此區間沒有成交。")));
    return panel;
  }

  function tuningReviewForm(value, register) {
    const rows = [], plan = value.plan || {};
    const fieldset = h("fieldset.screen-tuning-fields", null, h("legend", null, "複審候選參數"),
      h("p.small.muted", null, "選 1 至 3 個核心參數一起比較，每個至少兩個數值，含基準最多 32 組。其餘可調參數逐一獨立掃描。請核對候選值與參數關係。"));
    for (const p of value.parameters) {
      if (p.adjustable === false) continue;
      const core = plan.core?.[p.name], scan = plan.non_core_scan?.[p.name];
      const use = h("select", { "aria-label": p.name + " 的用途" },
        h("option", { value: "core" }, "核心參數"),
        h("option", { value: "non_core_scan" }, "獨立掃描"));
      use.value = core ? "core" : "non_core_scan";
      let suggested = core || scan || [];
      if (!suggested.length && Number.isFinite(p.min) && Number.isFinite(p.max) && Number.isFinite(p.default)) {
        const bounds = p.is_int ? [Math.ceil(p.min), Math.floor(p.max)] : [p.min, p.max];
        suggested = [...new Set([bounds[0], p.default, bounds[1]])].sort((a, b) => a - b);
      }
      const values = h("input", { type: "text", "aria-label": p.name + " 的候選值",
        value: suggested.join(", "), placeholder: "以逗號分隔數值" });
      fieldset.appendChild(h("div.screen-tuning-parameter", null,
        h("div", null, h("code", null, p.name),
          p.meaning ? h("div.small", null, p.meaning) : null,
          h("div.small.muted", null, `預設 ${p.default ?? "未載明"} · 允許範圍 ${p.range || "未載明"}`,
            p.source ? " · " + p.source : "")), use, values));
      rows.push({ p, use, values });
    }
    const constraints = h("textarea", { rows: 2, placeholder: "例如 fast_period < slow_period" },
      (plan.constraints || []).join("\n"));
    const feedback = h("p.small.neg", { role: "alert" });
    const submit = h("button.btn.primary", { type: "button" }, "確認並登記搜尋方案");
    fieldset.append(h("label.screen-legacy-note", null, "參數關係（每行一條，沒有可留白）", constraints),
      h("div.toolbar", null, submit, h("span.small.muted", null, "登記後由自動派單安排。")), feedback);
    submit.addEventListener("click", () => {
      FX.clear(feedback);
      const coreCount = rows.filter(({ use }) => use.value === "core").length;
      if (coreCount < 1 || coreCount > 3) {
        feedback.textContent = "請選擇 1 至 3 個核心參數，並填入候選值。";
        rows[0]?.use.focus();
        return;
      }
      const core = Object.create(null), nonCore = Object.create(null);
      for (const { p, use, values } of rows) {
        const parts = values.value.trim().split(/[,，、\s]+/);
        const numbers = parts.map(Number);
        if (parts.some((s) => !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(s)) ||
            numbers.some((n) => !Number.isFinite(n)) || new Set(numbers).size !== numbers.length ||
            (use.value === "core" && numbers.length < 2)) {
          feedback.textContent = p.name + (use.value === "core" ? " 需至少兩個互異的數值。" : " 需填入互異的數值。");
          values.focus();
          return;
        }
        if (numbers.some((n) => (p.is_int && !Number.isInteger(n)) ||
            (Number.isFinite(p.min) && n < p.min) || (Number.isFinite(p.max) && n > p.max))) {
          feedback.textContent = `${p.name} 請填入允許範圍「${p.range}」內的${p.is_int ? "整數" : "數值"}。`;
          values.focus();
          return;
        }
        (use.value === "core" ? core : nonCore)[p.name] = numbers;
      }
      register({ version: value.version, sheet_sha256: value.sheet_sha256, code_sha256: value.code_sha256,
        core, non_core_scan: nonCore, constraints: constraints.value.split(/\r?\n/)
          .map((s) => s.trim().replaceAll("≤", "<=").replaceAll("≥", ">=").replaceAll("≠", "!=")).filter(Boolean) });
    });
    return { node: fieldset, lock(locked) { fieldset.disabled = submit.disabled = locked; } };
  }

  function tuningPlanView(plan) {
    const rows = [];
    for (const [label, axes] of [["核心參數", plan.core], ["獨立掃描", plan.non_core_scan]]) {
      for (const [name, values] of Object.entries(axes || {})) {
        rows.push(h("li", null, label + " ", h("code", null, name), " · " + values.join("、")));
      }
    }
    for (const relation of plan.constraints || []) rows.push(h("li", null, "參數關係 ", h("code", null, relation)));
    // 核心為空：凍結版本無可調數值參數，只以凍結預設值回測一次。
    if (plan.core && !Object.keys(plan.core).length && !Object.keys(plan.non_core_scan || {}).length) {
      rows.unshift(h("li", null, "無可調參數，以凍結預設值回測"));
    }
    return rows.length ? h("details", null,
      h("summary", null, plan.version ? `查看 v${plan.version} 登記的搜尋方案` : "查看搜尋方案"), h("ul", null, rows)) : null;
  }

  function tuningConclusion(v) {
    const grid = v.grid_progress;
    if (grid?.retry_blocked_reason) return ["warn", "原調優批次無法接續", grid.retry_blocked_reason];
    const transferTimeout = /connection_timeout|傳檔逾時/.test(v.message);
    if (grid?.status === "paused") return ["warn", "正式調優暫停", grid.memory
      ? grid.id && grid.client_ref ? "工作站記憶體不足，資源恢復後可從原批次接續。" : "工作站記憶體不足，請查看原批次狀態。"
      : "原批次已暫停，請先查看批次狀態。"];
    if (v.state === "error" && grid) {
      if (["running", "queued"].includes(grid.status)) return ["run", "原批次正在重試", "等待工作站回傳結果。"];
      if (v.failed > 0) return ["warn", "正式調優中斷", transferTimeout
        ? "上傳到工作站時連線逾時，請查看原批次的失敗項目。" : "部分候選回測失敗，請查看原批次。"];
    }
    if (v.state === "error" && transferTimeout) return ["warn", "正式調優中斷", "上傳到工作站時連線逾時。"];
    const tone = ["error", "refused", "review", "paused", "held", "auto_off"].includes(v.state) ? "warn"
      : ["done", "screen"].includes(v.state) ? "ok" : ["grid", "scan", "retune", "mark"].includes(v.state) ? "run" : "idle";
    const message = v.message || "";
    return [tone, v.label, /[A-Za-z]+(?:Error|Failure):|\.cache\/|Traceback|\bSCP rc=/.test(message)
      ? "原批次未完成，請查看調優紀錄。" : message];
  }

  function formalTuningPanel(code, refreshJob) {
    const path = "/api/screen/" + encodeURIComponent(code) + "/tuning";
    const title = h("h3.screen-conclusion", { tabIndex: -1, role: "status" });
    const reason = h("span"), body = h("div"), plan = h("div"), result = h("div");
    const settings = h("a", { href: QUEUE_LINK, hidden: true }, "查看自動派單設定");
    const message = h("p.screen-reason", null, reason, " ", settings);
    const errors = h("div"), receipt = h("p.small", { role: "status" });
    const overview = h("div.panel.screen-tuning-overview", null, title, message, body);
    const recordTitle = h("summary", null, "查看正式調優紀錄");
    const record = h("details.panel.catalog-fold.screen-tuning-record", null, recordTitle, result, plan,
      h("a.btn", { href: deepResearchLink(code) }, "手動深度研究"));
    const batch = h("div");
    const section = h("section.screen-tuning", { hidden: true }, errors, overview, receipt, batch, record);
    let available = false, disposed = false, busy = false, fresh = false;
    let current = null, contentKey = "", registeredKey = "", editor = null;
    let batchKey = "", batchPanel = null;
    const identity = (v) => JSON.stringify([v.version, v.sheet_sha256, v.code_sha256]);
    const lock = () => editor?.lock(busy || !fresh);
    function clearBatch() {
      batchPanel?.destroy();
      batchPanel = null;
      batchKey = "";
      FX.clear(batch);
    }
    function showBatch(v) {
      const grid = v.grid_progress;
      if (!researchBatchId(grid?.id) || !grid.client_ref || typeof FX.optimizePanel !== "function") {
        clearBatch();
        return;
      }
      const key = JSON.stringify([identity(v), grid.id, grid.client_ref, grid.retry_blocked_reason]);
      if (batchKey === key) return;
      clearBatch();
      batchKey = key;
      const fold = h("details.panel.catalog-fold.screen-tuning-batch", null, h("summary", null, "查看原調優批次"));
      fold.addEventListener("toggle", () => {
        if (disposed || batchKey !== key || !fold.isConnected) return;
        if (!fold.open) {
          batchPanel?.destroy();
          batchPanel?.remove();
          batchPanel = null;
        } else if (fresh && !batchPanel) {
          batchPanel = FX.optimizePanel(code, [], { formalBatch: { id: grid.id, client_ref: grid.client_ref,
            version: v.version, sheet_sha256: v.sheet_sha256, code_sha256: v.code_sha256 } });
          fold.appendChild(batchPanel);
        }
      });
      batch.appendChild(fold);
    }
    function show(v) {
      if (!v || v.code !== code || !v.label) throw new Error("回應缺少此策略的調優狀態。");
      const handoff = current && (identity(current) !== identity(v) ||
        (current.state !== v.state && ["screen", "done", "first_batch_fail"].includes(v.state)));
      current = v;
      const [tone, label, explain] = tuningConclusion(v);
      const description = (v.version ? "凍結 v" + v.version + " · " : "") + label;
      if (title.textContent !== description || title.dataset.tone !== tone) {
        title.dataset.tone = tone;
        FX.fill(title, FX.dot(tone), description);
      }
      const complete = v.state === "done";
      overview.hidden = complete;
      reason.textContent = explain;
      settings.hidden = v.state !== "auto_off";
      message.hidden = !explain && settings.hidden;
      const selected = Object.entries(v.selected_params || {});
      recordTitle.textContent = complete ? "調優已完成 · 查看選參紀錄" : "查看正式調優紀錄";
      FX.fill(result,
        complete ? h("p", null, description) : null,
        v.message && (complete || v.message !== explain) ? h("p.small.muted", null, v.message) : null,
        v.worker ? h("p.small", null, "調優工作站 · " + stationName(v.worker)) : null,
        selected.length ? h("p.small", null, "選定參數 · ", selected.map(([k, n]) => k + "=" + n).join("、")) : null);
      showBatch(v);
      const key = JSON.stringify([identity(v), v.reviewable, v.plan, v.parameters, registeredKey]);
      if (key !== contentKey) {
        contentKey = key;
        editor = null;
        FX.clear(body);
        FX.clear(plan);
        const issues = (v.parameters || []).filter((p) => p.issue);
        if (issues.length) {
          FX.fill(body, h("ul", null, issues.map((p) => h("li", null, p.issue,
            h("div.small.muted", null, `預設 ${p.raw_default ?? p.default ?? "未載明"} · 範圍 ${p.range || "未載明"} · 出處 ${p.source || "未載明"}`)))),
          h("a", { href: "#/strategies/" + encodeURIComponent(code) }, "查看凍結規則單"));
        } else if (v.reviewable && registeredKey !== identity(v)) {
          if (v.version && v.sheet_sha256 && v.code_sha256 && v.parameters?.some((p) => p.adjustable !== false)) {
            editor = tuningReviewForm(v, register);
            FX.fill(body, editor.node);
          } else FX.fill(body, h("p.small.warn", null, "缺少版本指紋或可複審參數。"),
            h("a", { href: "#/strategies/" + encodeURIComponent(code) }, "查看凍結規則單"));
        } else FX.fill(plan, v.plan ? tuningPlanView(v.plan) : null);
      }
      lock();
      if (handoff) refreshJob();
    }
    async function register(payload) {
      if (!available || busy || !fresh || !current?.reviewable || identity(current) !== identity(payload) ||
          registeredKey === identity(payload)) return;
      busy = true;
      lock();
      receipt.classList.remove("neg");
      receipt.setAttribute("role", "status");
      receipt.textContent = "正在登記搜尋方案…";
      let verify = true;
      try {
        await FX.post(path, payload);
        if (disposed) return;
        registeredKey = identity(payload);
        receipt.textContent = "已登記搜尋方案。";
      } catch (err) {
        if (disposed) return;
        receipt.classList.add("neg");
        receipt.setAttribute("role", "alert");
        receipt.textContent = err.message || "未能確認登記結果。";
        verify = ![400, 413, 422].includes(err.status);
      } finally {
        busy = false;
        if (verify) fresh = false;
        if (!disposed) lock();
      }
      if (verify && !disposed) {
        await poll.refresh(true);
        if (!disposed) refreshJob();
      }
    }
    const poll = FX.visiblePoll(async (signal) => {
      if (!available) return;
      if (busy) return 15000;
      try {
        const v = await FX.get(path, { signal });
        if (signal.aborted || !available) return;
        if (busy) return 15000;
        fresh = true;
        show(v);
        FX.clear(errors);
      } catch (err) {
        if (signal.aborted || !available) return;
        if (busy) return 15000;
        fresh = false;
        lock();
        clearBatch();
        FX.fill(errors, FX.errorBox("正式調優狀態讀取失敗。 " + err.message, () => poll.refresh(true)));
      }
      return 15000;
    }, () => { fresh = false; lock(); clearBatch(); });
    return { section, setAvailable(next, focus = false) {
      if (next === available) return;
      available = next;
      section.hidden = !next;
      if (next) {
        title.textContent = "正在讀取正式調優進度…";
        poll.refresh(true);
        if (focus) title.focus({ preventScroll: true });
      } else { fresh = false; lock(); clearBatch(); }
    }, destroy() { disposed = true; available = false; clearBatch(); poll.destroy(); } };
  }

  function legacyConclusion(value) {
    if (value.category === "invalid") return ["warn", "舊版資格待確認", "暫時無法核實這個版本的資料，請重新讀取。"];
    if (value.category === "native") return ["idle", "本版已有兩輪制來源紀錄", "不需要補辦舊版資格。"];
    const resolved = {
      qualified: ["ok", "已補辦資格", "是否可送篩以本版的篩選條件為準。"],
      preserved: ["idle", "已保留歷史紀錄", "這個版本保留原判，無需再處理。"],
      review: ["warn", "待人工複核", "請核對原規則與來源，確認後記錄結論，或暫緩處理。"],
      closed: ["idle", "人工複核已結案", "已記錄複核結論，無需再處理。"],
      deferred: ["idle", "此版本已暫緩", "需要繼續處理時，可重開人工複核。"],
    };
    const pending = {
      manual: ["warn", "需要核對策略來源", "缺少可核實的生成紀錄，請轉人工複核。"],
      unproven: ["warn", "來源證據不足", "目前無法確認策略分類，請轉人工複核。"],
      historical: ["idle", "舊版紀錄待處理", "這個版本已有篩選或樣本使用紀錄，可保留原判或轉人工複核。"],
      qualifiable: ["ok", "可補辦篩選資格", "原始資料已核實，補辦後再確認送篩條件。"],
      zero_trades: ["warn", "校驗期間沒有成交", "可先暫緩此版本，或轉人工複核。"],
    };
    const options = value.status === "pending" ? pending : resolved;
    const key = value.status === "pending" ? value.category : value.status;
    return Object.hasOwn(options, key) ? options[key] : ["warn", "舊版狀態待確認", "請重新讀取本版資料。"];
  }

  function legacyReviewPanel(code, refreshJob) {
    const path = "/api/screen/" + encodeURIComponent(code) + "/legacy-review";
    const categoryNames = { qualifiable: "可補辦兩輪制資格", unproven: "分類證據不足", manual: "需要人工核對來源",
      zero_trades: "校驗零成交", historical: "歷史篩選紀錄", invalid: "證據無法核對", native: "已有兩輪制資料" };
    let opened = false, busy = false, fresh = false, disposed = false, review = null;
    let version, stale = true;
    const title = h("h3.screen-conclusion", { tabIndex: -1, role: "status" });
    const reason = h("p.screen-reason");
    const hint = h("p.screen-tip");
    const readButton = h("button.btn", { type: "button", onclick: () => read() }, "處理舊版");
    const feedback = h("div.screen-legacy-feedback", { "aria-live": "polite" });
    const evidence = h("div");
    const actions = h("div.toolbar.screen-legacy-actions");
    const note = h("textarea", { rows: 2, maxlength: 500, oninput: controls });
    const noteLabel = h("span");
    const noteField = h("label.screen-legacy-note", null, noteLabel, note);
    const optional = h("details.screen-legacy-optional", null, h("summary", null, "新增備註"));
    const form = h("div.screen-legacy-form");
    const summary = h("div.screen-outcome-text", null, title, reason, hint);
    const overview = h("section.panel.screen-job-panel.screen-outcome", null, summary, actions, form, feedback);
    const evidenceFold = h("details.panel.catalog-fold.screen-legacy-evidence", null,
      h("summary", null, "核對依據與處理紀錄"), evidence);
    const section = h("div.screen-legacy", { hidden: true });
    const record = h("details.panel.catalog-fold.screen-legacy-record", {
      ontoggle: () => { if (record.open && !opened && record.isConnected) read(); },
    }, h("summary", null, "舊版紀錄"));
    const needsNote = (action) => action === "close_review" || action === "reopen" ||
      (action === "defer" && review?.category !== "zero_trades");

    function conclusion(tone, label, text, tip = "") {
      title.dataset.tone = tone;
      FX.fill(title, FX.dot(tone), label);
      reason.textContent = text;
      hint.textContent = tip;
    }
    function controls() {
      readButton.disabled = busy || stale;
      note.disabled = busy || stale || !fresh;
      for (const button of section.querySelectorAll("button[data-legacy-action]")) {
        button.disabled = busy || stale || !fresh || (needsNote(button.dataset.legacyAction) && !note.value.trim());
      }
    }
    function message(text, error = false) {
      FX.fill(feedback, text ? h(error ? "p.neg.small" : "p.small", { role: error ? "alert" : "status" }, text) : null);
    }
    function show(value) {
      const readOnly = value?.category === "invalid" || value?.category === "native";
      if (value?.code !== code || !Array.isArray(value.actions) || !value.revision || typeof value.revision !== "string" ||
          !Object.hasOwn(categoryNames, value.category) || !Object.hasOwn(LEGACY_STATUS, value.status) ||
          (value.category !== "invalid" && (!version || version !== value.version))) {
        throw new Error("舊版資料與目前凍結版本不符，請重新整理。");
      }
      review = value;
      const ev = value.evidence || {}, hist = ev.historical || {};
      const historicalRecord = hist.archived_record || hist.current_record;
      const uses = (rows) => rows?.length ? rows.map((row) => h("div", null,
        `${row.start?.slice(0, 10) || "？"} 至 ${row.end?.slice(0, 10) || "？"}（不含終點）`,
        row.result ? " · " + row.result : "")) : null;
      const listed = readOnly ? [] : value.actions.filter((action) => Object.hasOwn(LEGACY_ACTION, action));
      const field = (label, val) => val == null || val === "" ? null : [h("dt", null, label), h("dd", null, val)];
      const status = LEGACY_STATUS[value.status] || value.status;
      FX.refreshDetails(evidence,
        h("dl.kv", null, field("凍結策略", code + (value.version ? " · v" + value.version : "")),
          field("判定", categoryNames[value.category] || value.category), field("處理狀態", status),
          field("原因", value.reason), field("校驗成交", Number.isInteger(value.trade_count) ? value.trade_count + " 筆" : "缺少紀錄"),
          field("校驗期間", ev.verify_start && ev.verify_end ? FX.rangeText(ev.verify_start, ev.verify_end) + "（UTC）" : null),
          field("兩輪制分類", value.classification), field("策略家族", value.family_id), field("原始來源", ev.source_key),
          field("原篩選結果", historicalRecord ? (historicalRecord.passed ? "通過原篩選" :
            "未通過原篩選" + (historicalRecord.stopped_at ? " · 停在第 " + historicalRecord.stopped_at + " 門" : "")) : null),
          field("原篩選日期", historicalRecord?.screened_at ? FX.timeNode(historicalRecord.screened_at) : null),
          field("驗證段", uses(hist.validation_uses) || (ev.validation_used ? "已有使用紀錄" : null)),
          field("保留段", uses(hist.holdout_uses)),
          field("歷史身分", hist.fixed_anchor ? "固定舊制錨點" : null)),
        h("details", { "data-refresh-key": "legacy-proofs" }, h("summary", null, "核對凍結與來源指紋"),
          h("dl.kv", null, field("規則單 SHA-256", value.sheet_sha256), field("實現 SHA-256", value.code_sha256),
            field("來源指紋", ev.source_fingerprint), field("成交指紋", ev.trades_sha256),
            field("歷史篩選原件", historicalRecord?.source), field("歷史篩選 SHA-256", historicalRecord?.sha256),
            field("錨點原件", hist.anchor_reference?.source))),
        value.history?.length ? h("details", { "data-refresh-key": "legacy-history" }, h("summary", null, "處理紀錄"),
          h("ul", null, value.history.map((item) => h("li", null,
            item.at ? [FX.timeNode(item.at), " · "] : null, LEGACY_STATUS[item.status] || LEGACY_ACTION[item.action],
            item.version ? ` · v${item.version}` : "", item.note ? " · " + item.note : "")))) : null,
        readButton);
      evidenceFold.hidden = false;
      conclusion(...legacyConclusion(value), !readOnly && value.status === "pending" && value.history?.length
        ? "上次處理紀錄僅供參考，本版需重新核對。" : "");
      const buttons = listed.map((action, i) => h(i ? "button.btn" : "button.btn.primary",
        { type: "button", "data-legacy-action": action, onclick: () => apply(action) },
        action === "defer" && value.category === "zero_trades" ? "暫緩零成交策略" : LEGACY_ACTION[action]));
      const reopen = listed.length === 1 && listed[0] === "reopen";
      const requiredFor = listed.filter(needsNote).map((action) => ({ close_review: "結案", defer: "暫緩", reopen: "重開" })[action]);
      const requiresNote = requiredFor.length > 0;
      noteLabel.textContent = (requiresNote ? requiredFor.join("或") + "時必填原因" : "備註（選填）") + " · 最多 500 字";
      optional.open = Boolean(note.value.trim());
      FX.fill(actions, reopen || requiresNote ? null : buttons, value.category === "invalid" ? readButton : null);
      FX.clear(form);
      if (reopen || (listed.length && !requiresNote)) {
        FX.fill(optional, h("summary", null, reopen ? "重開人工複核" : "新增備註"), noteField,
          reopen ? h("div.toolbar", null, buttons) : null);
        form.appendChild(optional);
      } else if (requiresNote) {
        FX.fill(form, noteField, h("div.toolbar", null, buttons));
      }
      fresh = true;
      readButton.textContent = "重新讀取證據";
    }
    async function read(previousError = "") {
      if (disposed || busy || stale) return;
      busy = true; opened = true; fresh = false;
      controls();
      conclusion("run", "正在核對舊版資格", "正在讀取此版本的來源紀錄。");
      message(previousError, Boolean(previousError));
      try {
        const value = await FX.get(path);
        if (disposed || stale) return;
        show(value);
        message(previousError, Boolean(previousError));
      } catch (error) {
        if (disposed || stale) return;
        conclusion("warn", "舊版資格待確認", "目前無法核對來源，請重試。");
        evidenceFold.hidden = false;
        evidenceFold.open = false;
        FX.fill(evidence, h("p.small", null, "舊版證據讀取失敗。" + error.message));
        FX.clear(form);
        FX.fill(actions, readButton);
        readButton.textContent = "重試讀取證據";
        message(previousError, Boolean(previousError));
      } finally {
        busy = false;
        if (!disposed) controls();
      }
    }
    async function apply(action) {
      if (disposed || busy || stale || !fresh || !review?.actions.includes(action)) return;
      const memo = note.value.trim();
      if (needsNote(action) && !memo) return;
      busy = true;
      controls();
      let reread = "";
      try {
        const value = await FX.post(path, { action, revision: review.revision, note: memo });
        if (disposed) return;
        show(value);
        note.value = "";
        optional.open = false;
        message("已儲存處理結果。");
        FX.refreshStatus();
      } catch (error) {
        if (disposed) return;
        if (error.status === 413) {
          message("處理內容過長，請將備註縮短至 500 字後重試。", true);
        } else if (error.status === 400) {
          message(error.message, true);
        } else {
          fresh = false;
          reread = error.message || "未能確認處置，請核對最新證據。";
        }
      } finally {
        busy = false;
        if (!disposed) controls();
      }
      if (disposed) return;
      if (reread) await read(reread);
      if (!disposed) await refreshJob();
    }
    return { section, setAvailable(available, direct, primary, d, uncertain) {
      const recovering = stale;
      stale = uncertain;
      section.hidden = stale || !(available || direct || opened);
      if (section.hidden) {
        fresh = false;
        FX.clear(section);
        return;
      }
      if (version !== d.freeze?.version) {
        version = d.freeze?.version;
        note.value = "";
        opened = fresh = false;
        review = null;
        message("");
        evidenceFold.open = false;
      }
      // Keep historical evidence out of the current result and read it only on request.
      if (primary && section.firstChild !== overview) {
        FX.fill(section, overview, evidenceFold);
      } else if (!primary && section.firstChild !== record) {
        record.open = direct && !opened;
        record.append(overview, evidenceFold);
        FX.fill(section, record);
      }
      if (!opened) {
        evidenceFold.hidden = true;
        FX.clear(form);
        FX.fill(actions, readButton);
        readButton.textContent = primary ? "處理舊版" : "查看舊版紀錄";
        conclusion(primary ? "warn" : "idle", primary ? "舊版資格待核對" : "舊版紀錄",
          primary && d.archived ? archivedVerdict(d.archived) + "，本版新制未開始。" : "請核對此版本的來源紀錄。");
        if (direct || (!primary && record.open)) read();
      } else if (recovering && !fresh && !busy) read();
      controls();
    }, destroy() { disposed = true; } };
  }

  function researchPromotionView(main, code, query) {
    const batchId = query.get("batch"), caseId = query.get("case");
    const validBatch = researchBatchId(batchId) && /^[a-z][a-z0-9_]{0,47}$/.test(code);
    const back = deepResearchLink(code, validBatch ? batchId : null);
    const content = h("section.panel", null, FX.loading("讀取送審紀錄…"));
    const notice = h("div", { "aria-live": "polite" });
    FX.setTitle(code, "研究參數送審");
    main.append(h("div.page-head.screen-detail-head", null, h("h2", null, "研究參數送審"),
      h("div.toolbar", null, h("a.btn", { href: back }, "返回手動深度研究"),
        h("a.btn", { href: strategyLink(code) }, "策略篩選詳情"))), content, notice);
    if (!validBatch) {
      FX.fill(content, h("p.neg", { role: "alert" }, "研究批次編號無效。請從手動深度研究的結果選擇候選。"));
      return;
    }
    const path = "/api/optimize/" + encodeURIComponent(code) + "/" + batchId;
    const endpoint = path + "/promotion";
    const states = { queued: "已排隊", qualifying: "正在核實正式第一批資格", screening: "正式篩選進行中",
      approved: "審核已通過", rejected: "審核未通過", blocked: "審核受阻" };
    const running = new Set(["queued", "qualifying", "screening"]);
    let disposed = false, busy = false, fresh = false, timer = null, record = null, batch = null, candidate = null;
    let submitButton = null;
    const policy = "同一個凍結版本只可提名一組參數。系統會先依正式第一批規則複核這組參數，符合條件後才會使用一次第二批資料。";
    const pair = (name, value) => [h("dt", null, name), h("dd", null, value)];
    const paramsList = (params) => h("dl.kv", null, Object.entries(params || {}).map(([name, value]) =>
      pair(h("code", null, name), String(value))));

    function checked(value) {
      if (!value || (value.state !== "none" && (!Object.hasOwn(states, value.state) ||
          value.code !== code || value.batch_id !== batchId || !researchCaseId(value.case_id)))) {
        throw new Error("送審紀錄與這個研究批次不符，請重新讀取。");
      }
      if (record && record.state !== "none" && (value.state === "none" || value.case_id !== record.case_id)) {
        throw new Error("已取得的提名與最新回應不一致，請重新核對。");
      }
      return value;
    }
    function mayNominate() {
      return record?.state === "none" && record.can_submit === true && candidate &&
        Array.isArray(record.eligible_case_ids) && record.eligible_case_ids.includes(candidate.id);
    }
    function display() {
      submitButton = null;
      const id = record.state === "none" ? null : record.case_id;
      if (id) {
        FX.fill(content, h("h3", null, states[record.state]),
          h("p", { role: "status" }, record.message || ""),
          h("dl.kv", null, pair("策略", code), pair("研究批次", batchId), pair("已提名候選", id),
            pair("來源版本", "v" + record.source_version), pair("判定週期", record.tf),
            record.target_version ? pair("送審版本", "v" + record.target_version) : null,
            record.screen_job_id ? pair("正式篩選任務", record.screen_job_id) : null),
          paramsList(record.params),
          record.state === "approved" ? (record.formal_usable === true ?
            h("p.ok", null, record.target_version ? `正式可用版本 v${record.target_version} · ` : "版本已可正式使用 · ",
              h("a", { href: strategyLink(code) }, "查看正式篩選結果")) :
            h("p", { role: "status" }, "這是歷史審核結果，目前無法確認此版本仍具正式資格。")) : null,
          running.has(record.state) ? null : h("button.btn", { type: "button", onclick: read }, "重新核對進度"));
        return;
      }
      if (!candidate) {
        FX.fill(content, h("h3", null, "尚未提名候選"), h("p", null, record.message || policy),
          record.can_submit === true ? h("p.small.muted", null, caseId ? "此候選尚未完成或與批次不符。" : "請從這批手動深度研究的結果選擇一個已完成的候選。") : null,
          h("a.btn", { href: back }, "查看研究批次結果"));
        return;
      }
      const eligible = mayNominate();
      const reason = record.case_block_reasons?.[candidate.id] ||
        (record.can_submit === true && !eligible ? "此候選目前不符合正式送審條件。" : record.message);
      if (eligible) submitButton = h("button.btn.primary", { type: "button", onclick: nominate }, "確認並送審");
      FX.fill(content, h("h3", null, "核對研究候選"), h("dl.kv", null,
        pair("策略", code), pair("來源版本", "v" + batch.version), pair("研究批次", batch.id),
        pair("候選", candidate.id), pair("判定週期", candidate.tf), pair("研究區間", FX.rangeText(batch.start, batch.end))),
        paramsList(candidate.params),
        h("details", null, h("summary", null, "核對凍結指紋"), h("dl.kv", null,
          pair("規則單", h("code", null, batch.sheet_sha256)), pair("策略", h("code", null, batch.code_sha256)))),
        h("p", null, policy), reason ? h("p.small.muted", null, reason) : null, submitButton);
    }
    async function read() {
      if (disposed || busy) return;
      busy = true; fresh = false; clearTimeout(timer);
      if (submitButton) submitButton.disabled = true;
      try {
        const result = checked(await FX.get(endpoint));
        if (disposed) return;
        if (result.state === "none" && researchCaseId(caseId) && !batch) {
          const detail = await FX.get(path);
          if (disposed) return;
          if (detail.id !== batchId || detail.strategy !== code || detail.mode !== "manual_deep" || detail.basis !== "usd" ||
              !Number.isInteger(detail.version) || detail.version < 1 || !/^[a-f0-9]{64}$/.test(detail.sheet_sha256) ||
              !/^[a-f0-9]{64}$/.test(detail.code_sha256) || !Array.isArray(detail.cases)) {
            throw new Error("研究批次或凍結指紋不符。");
          }
          batch = detail;
          candidate = detail.cases.find((c) => c.id === caseId && c.status === "done" && c.params && c.tf);
        }
        record = result; fresh = true;
        FX.clear(notice); display();
      } catch (e) {
        if (!disposed) {
          if (!record) FX.fill(content, h("h3", null, "未能核對送審紀錄"));
          FX.fill(notice, FX.errorBox(e.message, read));
        }
      } finally {
        busy = false;
        if (!disposed && running.has(record?.state)) timer = setTimeout(read, 5000);
      }
    }
    async function nominate() {
      if (disposed || busy || !fresh || !mayNominate()) return;
      if (!window.confirm(`送審 ${code} v${batch.version} 的候選 ${candidate.id}？\n${policy}`)) return;
      busy = true; fresh = false; submitButton.disabled = true;
      FX.fill(notice, h("p", { role: "status" }, "正在提交所選參數…"));
      let problem = "";
      try {
        const reply = await FX.post(endpoint, { case_id: candidate.id, version: batch.version,
          sheet_sha256: batch.sheet_sha256, code_sha256: batch.code_sha256 });
        if (!disposed && reply?.state && reply.state !== "none") { record = checked(reply); display(); }
      } catch (e) {
        problem = e.message || "未取得送審回覆。";
      } finally {
        busy = false;
        if (!disposed) {
          await read();
          if (!disposed && fresh && record.state === "none" && problem) FX.fill(notice, h("p.neg", { role: "alert" }, problem));
        }
      }
    }
    read();
    return { destroy() { disposed = true; clearTimeout(timer); } };
  }

  function recordConclusion(rec) {
    const v2 = rec.ruleset_id === "two_round_v2";
    const cohort = rec.cohort || rec.correlation || {};
    if (v2 && (cohort.status === "batch_cancelled" || rec.gates?.A4?.status === "batch_cancelled"))
      return ["idle", "篩選批次已取消", "首輪統計已保留。"];
    if (v2 && (cohort.status === "pending_cohort" || rec.gates?.A4?.status === "pending_cohort"))
      return ["warn", "等待同批評選", "首輪統計已完成，還要比較同品種、同類別的候選策略。"];
    if (v2 && cohort.status === "redundant")
      return ["idle", "未入選", "與已保留的候選策略過於相似。既有影子運行不受影響。"];
    if (v2 && rec.candidate_passed === true && cohort.candidate === true)
      return ["ok", "已入選首輪候選", "請到策略庫查看後續驗證進度。"];
    if (rec.passed === true)
      return ["ok", v2 ? "首輪檢查通過" : "舊制篩選通過", "後續資格請以策略庫的本版結論為準。"];
    const id = rec.stopped_at || Object.keys(rec.gates || {}).find((k) => rec.gates[k]?.status === "fail");
    if (!id && rec.passed !== false) return ["warn", "篩選結論待確認", "請核對此版本的篩選紀錄。"];
    const gate = rec.gates?.[id] || {};
    let reason = v2 ? v2GateName(String(id)) : GATES[Number(id) - 1]?.name;
    if (gate.balance_depletion) reason = "模擬帳戶餘額耗盡，已停止回測。";
    else if (v2 && costReason(rec.baseline_costs)) reason = costReason(rec.baseline_costs);
    else if (["1", "A1"].includes(String(id))) {
      if (Number.isFinite(gate.n_trades) && Number.isFinite(gate.threshold_trades) && gate.n_trades < gate.threshold_trades)
        reason = "成交樣本不足，無法確認策略表現。";
      else if (Number.isFinite(gate.bootstrap?.lower_bound) && Number.isFinite(gate.threshold_lower_bound)
          && gate.bootstrap.lower_bound <= gate.threshold_lower_bound)
        reason = "考慮樣本波動後，平均每筆收益的下限未達要求。";
    }
    return ["idle", v2 ? "首輪未通過" : "舊制篩選未通過",
      reason ? (reason.endsWith("。") ? reason : "未通過「" + reason + "」檢查。") : "詳情請查看篩選紀錄。"];
  }

  function taskConclusion(d, job, workers, canRun) {
    if (d.record_state === "current" && d.record) return recordConclusion(d.record);
    if (job?.recovery?.kind === "review")
      return ["warn", "暫不能重試", job.recovery.reason || "需要先核對上次的篩選紀錄。"];
    if (job?.recovery?.kind === "new_version")
      return ["idle", "新版待篩選", "上次送篩的是 v" + job.recovery.from_version + "，可以開始篩選新版。"];
    if (job?.auto_retry_pending)
      return ["run", "等待自動重試", screenFailureText(job, workers) + "系統會在有空位時再試。"];
    if (job?.state === "error" || job?.state === "interrupted")
      return ["warn", canRun ? "篩選中斷，可重試" : "篩選中斷", screenFailureText(job, workers)];
    if (job?.state === "skipped") return ["idle", "已略過篩選", "觸發頻率預檢未通過，尚未進入正式篩選。"];
    if (job?.state === "cancelled") return ["idle", "已取消排隊", "上次排隊已取消，沒有執行篩選。"];
    if (d.record_state === "stale") return ["warn", "本版尚未篩選", "既有結果屬於其他版本。"];
    if (job?.state === "done") return ["warn", "篩選結果待確認", "任務已完成，尚未核對到本版結果。"];
    if (canRun) return ["ok", "可以開始篩選", "將使用目前的凍結版本。"];
    return ["warn", "暫不能篩選", job?.reasons?.[0] || "請先在策略庫核對凍結狀態。"];
  }

  // The chart endpoint may replay an older record. Read it only on explicit expansion.
  function screenChartFold(code) {
    const host = h("div");
    let key = "", request, cleanups = [];
    function clear() {
      request?.abort();
      for (const remove of cleanups.splice(0)) { try { remove(); } catch (_) { /* chart disposed */ } }
      FX.clear(host);
    }
    function update(d) {
      const rec = d.record;
      const next = rec ? JSON.stringify([rec.version, rec.screened_at, rec.rules_hash, d.record_state]) : "";
      if (key === next) return;
      key = next;
      clear();
      if (!rec) return;
      const label = d.record_state === "current" ? "查看篩選區間圖表與逐筆結果" : "查看舊版篩選圖表與逐筆結果";
      const content = h("div");
      const fold = h("details.panel.catalog-fold.screen-chart-fold", null, h("summary", null, label), content);
      async function read() {
        request?.abort();
        request = new AbortController();
        const { signal } = request;
        FX.fill(content, FX.loading("讀取篩選圖表…"));
        let data, error;
        try { data = await FX.get("/api/screen/" + encodeURIComponent(code) + "/chart", { signal }); }
        catch (err) { error = err.message; }
        if (signal.aborted || !fold.isConnected) return;
        if (data?.version != null && rec.version != null && data.version !== rec.version)
          error = "篩選版本已變動，請重新整理。";
        FX.fill(content, historyChartPanel(data, code, error, read, (dispose) => cleanups.push(dispose)));
      }
      fold.addEventListener("toggle", () => {
        if (fold.open && !content.firstChild && fold.isConnected) read();
      });
      host.appendChild(fold);
    }
    return { host, update, destroy: clear };
  }

  FX.views.screen = function (main, code, query) {
    if (query?.get("view") === "research") return researchPromotionView(main, code, query);
    FX.setTitle("策略篩選");
    const title = h("h2", null, "策略篩選"), meta = h("div.sub.screen-instrument");
    const box = h("div.screen-detail-body", null, FX.loading());
    const detailNotice = h("div"), jobNotice = h("div"), diagnostics = h("div");
    const legacy = legacyReviewPanel(code, load);
    const directReview = query?.get("view") === "legacy";
    const tuning = formalTuningPanel(code, load);
    const directTuning = query?.get("view") === "tuning";
    const chart = screenChartFold(code);
    main.append(h("div.screen-detail-page", null,
      h("div.page-head.screen-detail-head", null, h("div", null, title, meta),
        h("div.toolbar", null, h("a.btn", { href: "#/strategies/" + encodeURIComponent(code) }, "在策略庫打開"),
          h("a.btn", { href: "#/screen?focus=" + encodeURIComponent(code) }, "返回列表"))),
      detailNotice, jobNotice, box, legacy.section, tuning.section, chart.host, diagnostics));
    tuning.setAvailable(directTuning, directTuning);
    const jobPath = jobPathFor(code);
    let timer = null, destroyed = false, submitting = false, detailReadGeneration = 0;
    let flash = "", flashError = "";
    let lastDetail = null, lastJob = null, detailReadAt = null, jobReadAt = null, workers = [], workerChoice = "", detailKey = "";
    async function load() {
      if (destroyed || submitting) return;
      clearTimeout(timer);
      const generation = ++detailReadGeneration;
      let job = null, jobError = "", detailError = "";
      try {
        const [jobResult, detailResult] = await Promise.allSettled([
          FX.get(jobPath), FX.get("/api/screen/" + encodeURIComponent(code)),
        ]);
        if (destroyed || generation !== detailReadGeneration || submitting) return;
        if (jobResult.status === "fulfilled") {
          job = applyLegacyRefusal(jobResult.value, jobResult.value);
          workers = job.workers || [];
          lastJob = job; jobReadAt = new Date().toISOString();
        } else { jobError = jobResult.reason.message; job = lastJob; }
        let detail = lastDetail;
        if (detailResult.status === "fulfilled") {
          detail = lastDetail = detailResult.value; detailReadAt = new Date().toISOString();
        } else detailError = detailResult.reason.message;
        if (detail) {
          if (!jobError && !detailError && job && (
            (job.code && job.code !== code) || detail.code !== code ||
            (job.version != null && detail.freeze?.version != null && job.version !== detail.freeze.version) ||
            (job.record_state && job.record_state !== detail.record_state) ||
            (job.record_version != null && detail.record?.version != null && job.record_version !== detail.record.version))) {
            jobError = "版本或篩選紀錄正在更新，請稍候。";
          }
          render(detail, job, jobError, detailError);
        } else FX.fill(box, FX.errorBox(detailError, load));
      } finally {
        if (!destroyed && generation === detailReadGeneration && !submitting) {
          if (activeJob(job) || job?.auto_retry_pending || jobError || detailError) timer = setTimeout(load, 2500);
          else if (job?.eligible || job?.recovery) timer = setTimeout(load, 15000);
        }
      }
    }

    function render(d, job, jobError, detailError) {
      const key = JSON.stringify([d, job, jobError, detailError, flash, flashError]);
      if (key === detailKey) { updateElapsed(box); return; }
      detailKey = key;
      title.textContent = d.name || code;
      title.title = code;
      FX.setTitle(title.textContent, "策略篩選");
      FX.fill(meta, h("span", null, [d.symbol, d.timeframe].filter(Boolean).join(" · ") || "品種待確認"),
        d.freeze ? freezeBadge(d.freeze) : null);
      tuning.setAvailable(Boolean(directTuning || d.formal_tuning || job?.formal_tuning || job?.screen_classification === "B" ||
        (d.record_state === "current" && d.record?.lineage?.classification === "B")));
      FX.clear(detailNotice); FX.clear(jobNotice);
      if (detailError) FX.sourceFailure(detailNotice, detailReadAt, "篩選詳情", new Error(detailError));
      if (jobError) FX.sourceFailure(jobNotice, lastJob ? jobReadAt : null, "篩選任務", new Error(jobError));
      const stale = Boolean(jobError || detailError);
      const legacyOwnsStep = !stale && job?.legacy_screen && !activeJob(job) && d.record_state !== "current";
      legacy.setAvailable(Boolean(legacyOwnsStep || hasLegacy(d) || job?.legacy_disposition), directReview,
        legacyOwnsStep, d, stale);
      const tuningOwnsStep = !stale && job?.state === "idle" && !job.eligible && !job.recovery &&
        !job.legacy_screen && !d.archived && d.record_state !== "current" &&
        job.formal_tuning && job.formal_tuning.state !== "done" &&
        (job.reasons || []).every((line) => line.includes("調優") || line.includes("高原"));
      FX.refreshDetails(box, tuningOwnsStep || legacyOwnsStep ? null : jobPanel(d, job, stale));
      chart.update(d);
      FX.refreshDetails(diagnostics, diagnosticPanel(d, job));
    }

    function diagnosticPanel(d, job) {
      const rendered = h("details.panel.catalog-fold.screen-diagnostics", { "data-refresh-key": "screen-evidence-" + code },
        h("summary", null, d.record ? "篩選條件與進階診斷" : "進階診斷"),
        h("div.small.muted", null, "策略代號 ", h("code", null, code), " · ",
          h("a", { href: QUEUE_LINK, title: "只定位至清單，不會提交或重跑任務" }, "篩選任務")));
      if (job?.finished) rendered.appendChild(h("p.small.muted", null, "上次執行 ", FX.timeNode(job.finished, "sec")));
      if (job?.worker) rendered.appendChild(h("p.small", null, "篩選工作站 · ", stationName(job.worker, job.worker_label)));
      if (job?.message && !activeJob(job)) rendered.appendChild(jobMessage(job));
      if (job?.reasons?.length) rendered.appendChild(h("ul.screen-gate-reasons", null, job.reasons.map((r) => h("li", null, r))));
      const timing = timingBlock(job);
      if (timing) rendered.appendChild(timing);
      if (d.archived) rendered.appendChild(h("p.small.muted", null, archivedVerdict(d.archived),
        d.archived.screened_at ? [" · ", FX.timeNode(d.archived.screened_at)] : null));
      rendered.appendChild(h("p.small.muted", null, WORKER_HELP));
      const rec = d.record;
      if (!rec) return rendered;
      const ruleLabel = rec.ruleset_id === "two_round_v2" ? `兩輪制 v2 · ${rec.family_id || "家族未標記"} · N=${rec.family_n ?? "—"}` : "五道門（legacy）";
      rendered.appendChild(h("p.small.muted", null, `規則版本：${ruleLabel} · ${rec.rules_hash ? "配置 " + rec.rules_hash.slice(0, 12) : "舊記錄沒有規則快照"}`));
      if (d.record_state === "stale") rendered.appendChild(h("div.warn", null, `下面是 v${rec.version} 的篩選結果，策略已經改過，需要重新篩選。`));
      const isV2 = rec.ruleset_id === "two_round_v2";
      const costs = rec.baseline_costs;
      if (isV2 && costs) {
        rendered.appendChild(h("p.small", null, costs.cost_state === "verified"
          ? `首輪每筆平均（點）　毛期望 ${FX.num(costs.gross_pips, 4)}　交易成本 ${FX.num(costs.cost_pips, 4)}　淨期望 ${FX.num(costs.net_pips, 4)}`
          : costs.cost_state === "inconsistent" ? "首輪成本與淨期望不一致，待核對。"
            : "缺少完整的首輪成交成本，無法判定成本影響。"));
      }
      const cohort = rec.cohort || rec.correlation || {};
      if (cohort.status) rendered.appendChild(h("p.small", null, "同批評選 · ", cohort.reason || stText(cohort.status)));
      rendered.appendChild(h("p.small.muted", null, "篩選於 ", FX.timeNode(rec.screened_at),
        Number.isFinite(rec.run_seconds) ? " · 回測 " + secondsText(rec.run_seconds) : "",
        Number.isFinite(rec.elapsed_seconds) ? " · 整批 " + secondsText(rec.elapsed_seconds) : ""));
      const cfg = rec.config || {};
      const rangeText = screenRecordedRangeText(rec, isV2);
      rendered.appendChild(h("p.small.muted", null, isV2 ? `口徑：${rec.weighting || "按固定手數折算期望點數"}。${rangeText}`
        : `口徑：固定 ${cfg.lots} 手，成績以點計；策略自己縮小倉位的筆按比例少算點數，分批平倉的筆按整筆算。${rangeText}`));
      for (const [id, gate] of Object.entries(rec.gates || {})) {
        if (rec.ruleset_id === "two_round_v2") rendered.appendChild(v2GateBlock(id, { ...gate, id }));
        else if (["1", "2", "3", "4", "5"].includes(id)) rendered.appendChild(gateBlock(gate, rec));
      }
      return rendered;
    }

    function jobPanel(d, job, stale) {
      const current = Boolean(d.record && d.record_state === "current");
      const active = activeJob(job);
      const recovery = job?.recovery;
      const retry = ["error", "interrupted"].includes(job?.state);
      const validRetry = recovery?.kind === "retry" && recovery.job_id && recovery.job_id === job.id;
      const canRun = !stale && job?.eligible && !current && !active && !job.auto_retry_pending && !job.legacy_screen &&
        !["done", "skipped"].includes(job.state) && recovery?.kind !== "review" && (!retry || validRetry) &&
        Number.isInteger(job.version) && job.version > 0;
      if (active || current || ["done", "skipped", "error", "cancelled"].includes(job?.state)) flash = "";
      if (job?.state === "done" || current) flashError = "";
      const panel = h("section.panel.screen-job-panel.screen-outcome", { id: current ? "screen-results" : null });
      if (stale) {
        panel.append(h("h3.screen-conclusion", { "data-tone": "warn" }, FX.dot("warn"), "篩選狀態待確認"),
          h("button.btn", { type: "button", onclick: load }, "重試讀取狀態"));
      }
      if (active) panel.appendChild(jobIndicator(job, workers, stale ? null : cancel));
      else if (!stale) {
        const [tone, label, reason] = taskConclusion(d, job, workers, canRun);
        const summary = h("div.screen-outcome-text", null,
          h("h3.screen-conclusion", { "data-tone": tone, role: "status" }, FX.dot(tone), label),
          h("p.screen-reason", null, reason));
        if (canRun && job.failure_kind === "worker_timeout") {
          const previous = workers.find((w) => w.id === job.worker);
          const local = workers.find((w) => w.id === "local" && w.enabled && w.available);
          const now = previous?.state === "ready" && previous.available && previous.enabled && !lowMemory(previous)
            ? "目前已可接單。" : "";
          if (now || local) summary.appendChild(h("p.screen-tip", null, now, local ? "可選「本機」避開遠端連線。" : ""));
        }
        panel.appendChild(summary);
        if (canRun) {
          const worker = h("select", { "aria-label": "執行工作站", "data-focus-key": "screen-detail-worker",
            onchange: () => { workerChoice = worker.value; } });
          const choices = job.local_screen ? workers.filter((w) => w.id === "local") : workers;
          syncWorkers(worker, choices);
          const preferred = job.local_screen ? "local" : workerChoice || recovery?.worker || "auto";
          if (choices.some((w) => w.id === preferred && w.enabled !== false)) worker.value = preferred;
          const button = h("button.btn.primary", { type: "button", "data-focus-key": "screen-detail-run",
            onclick: () => run(job, worker, button) }, recovery ? recoveryLabel(job) : "開始篩選");
          panel.appendChild(h("div.toolbar.screen-dispatch", null,
            choices.length ? h("label", null, "執行工作站", worker) : null, button));
        }
      }
      if (flash) panel.appendChild(h("p.small", { role: "status" }, flash));
      if (flashError) panel.appendChild(h("p.neg.small", { role: "alert" }, flashError));
      return panel;
    }
    async function cancel(job, button) {
      if (submitting || destroyed) return;
      if (!window.confirm(`取消 ${code} v${job.version} 的排隊？取消後可再次執行篩選。`)) return;
      submitting = true; button.disabled = true;
      flash = ""; flashError = "";
      try {
        await FX.post(jobCancelPath(job), {});
        flash = "已取消排隊。";
        FX.refreshStatus();
      } catch (e) {
        flashError = e.message;
      } finally {
        submitting = false;
        button.disabled = false;
        await load();
      }
    }
    async function run(job, worker, button) {
      if (submitting || destroyed) return;
      if (!button.isConnected || job !== lastJob && job.id !== lastJob?.id) return;
      const target = job.local_screen ? "local" : worker.value || "auto";
      const destination = worker.selectedOptions?.[0]?.textContent || "自動選擇";
      const action = job.recovery?.kind === "retry" ? "重試篩選" : "開始篩選";
      if (!window.confirm(`${action}「${title.textContent}」v${job.version}？\n執行工作站 · ${destination}\n若流程進入驗證段，可能使用本版的一次驗證機會。`)) return;
      submitting = true; button.disabled = true; worker.disabled = true; button.setAttribute("aria-busy", "true");
      flash = "已送出篩選請求；正在確認隊列狀態。"; flashError = "";
      try {
        const receipt = await submitScreenJob({ ...job, code }, target);
        flash = receipt?.deduplicated ? "此版本已有任務，未重複排隊。" : "已排入篩選隊列。結果完成後會自動更新。";
        FX.refreshStatus();
      } catch (e) {
        flash = ""; flashError = e.message;
      } finally {
        submitting = false;
        await load();
        button.disabled = false; worker.disabled = false; button.removeAttribute("aria-busy");
      }
    }
    load();
    return { destroy() { destroyed = true; legacy.destroy(); tuning.destroy(); detailReadGeneration++; if (timer) clearTimeout(timer); chart.destroy(); } };
  };
})();
