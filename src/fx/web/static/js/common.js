/* 共用：取數、格式化、時區切換、路由、小部件。全部掛在 window.FX 上。 */
(function () {
  "use strict";
  const FX = (window.FX = window.FX || {});

  const WORKSTATION_LABELS = { "windows-office": "辦公室工作站", "windows-mt4": "家用工作站" };
  // 工作程式探測只反映派工通道，不能用來判斷設備或 MT4 是否在線。
  FX.dispatchLabels = Object.freeze({
    ready: "就緒", checking: "檢查中", offline: "派工未連上", ssh_online: "等待工作程式",
    incompatible: "待更新", disabled: "停用", paused: "暫停接收",
  });
  FX.workstationLabel = function (id) {
    if (!id) return null;
    const key = String(id);
    if (Object.hasOwn(WORKSTATION_LABELS, key)) return WORKSTATION_LABELS[key];
    for (const [ws, label] of Object.entries(WORKSTATION_LABELS)) {
      if (key.startsWith(ws + "-i-")) return label;
    }
    return null;
  };
  FX.sourceLabel = function (srcOrId, withServer = false) {
    if (!srcOrId) return "";
    if (typeof srcOrId === "string") return FX.workstationLabel(srcOrId) || srcOrId;
    const ws = srcOrId.workstation || srcOrId.display_workstation;
    const wsLabel = FX.workstationLabel(ws || srcOrId.id) || ws;
    if (wsLabel) {
      const device = srcOrId.instance ? `${wsLabel} · ${srcOrId.instance}` : wsLabel;
      return withServer && srcOrId.server ? `${device}（${srcOrId.server}）` : device;
    }
    return srcOrId.server || srcOrId.id || "";
  };

  FX.isBatchControlAction = (action) => ["pause", "resume", "cancel"].includes(action);
  const batchSteps = { control_marker: "批次旗標", native_pause: "暫停原生計劃",
    native_resume: "續跑原生計劃", native_cancel: "取消原生計劃", save_generation: "保存控制世代" };
  FX.batchStepLabel = (step) => Object.hasOwn(batchSteps, step) ? batchSteps[step] : String(step || "其他步驟");
  FX.batchReceiptMatches = (requestId, item, batchId) => {
    const receipt = item?.receipt;
    return !!requestId && receipt?.request_id === requestId &&
      FX.isBatchControlAction(item.action) && !!item.version && (batchId == null || String(item.batchId) === String(batchId)) &&
      (receipt.batch_id == null || String(receipt.batch_id) === String(item.batchId)) &&
      (receipt.action == null || receipt.action === item.action) &&
      (receipt.requested_version == null || receipt.requested_version === item.version);
  };
  FX.validPendingBatchReceipt = (requestId, item, batchId) =>
    FX.batchReceiptMatches(requestId, item, batchId) && item.receipt.retry_eligible === true &&
    Array.isArray(item.receipt.pending_steps) && item.receipt.pending_steps.length > 0;

  const stateLabels = {
    ok: "正常", healthy: "健康", normal: "正常", active: "執行中", running: "執行中",
    ready: "就緒", monitoring: "正常監控", degraded: "部分功能異常", allow: "允許", open: "開放", fresh: "資料新鮮",
    current: "目前有效", pass: "通過", passed: "通過", checked: "已檢查", recovered: "已恢復",
    stopped: "已停止", standby_path: "備用", drill_paused: "斷網演練中", clean: "已正常停機", not_started: "未啟動", disabled: "未啟用", missing: "尚無資料",
    closed: "已關閉", idle: "閒置", standby: "待命", not_applicable: "不適用",
    empty: "沒有資料", source_empty: "來源無資料", cancelled: "已取消", released: "已釋放",
    completed: "已完成", complete: "已完成", done: "已完成", success: "成功", succeeded: "成功",
    consumed: "已使用", acknowledged: "已確認", reserved: "已預約",
    armed: "已就緒", not_overdue: "未逾期", not_due: "未到期",
    starting: "啟動中", busy: "忙碌", paused: "已暫停", pending: "待處理", queued: "排隊中",
    partial: "部分完成", waiting: "等待中", action_required: "待你處理", cancelling: "取消中",
    stopping: "停止中", halted: "已停入場", daily_locked: "當日已停入場", reduce_only: "只減倉",
    waiting_for_admission: "等待恢復受理", owned_elsewhere: "已由其他作業接手",
    awaiting_human: "等待裁定", awaiting_ruling: "等待裁定", in_progress: "進行中", interrupted: "已中斷",
    stale: "資料過舊", expired: "已過期", overdue: "已逾期", fault: "故障", fail: "未通過", failed: "失敗", error: "故障",
    unmanaged: "未受管", unmanaged_process: "未受管", unavailable: "無法取得",
    blocked: "已阻擋", block: "禁止", gap: "資料有缺口", unknown: "未知",
    primary: "主要來源", backup: "備援來源", first: "第一輪", first_round: "第一輪",
    not_reached: "未到此門", unchecked: "尚未檢查", deferred: "延後驗證", pending_cohort: "等待同批比較",
    second: "第二輪", second_round: "第二輪", native: "收件計畫", inbox: "收件計畫",
    tracking: "追蹤中", second_round_tracking: "第二輪追蹤中", generation: "策略生成",
    screen: "策略篩選", batch: "批次作業", native_inbox: "收件計畫",
    frozen: "已凍結", mismatch: "版本不符", unfrozen: "未凍結", builtin: "內建",
    imported: "已導入", sheet_failed: "規則單未通過", engine_gap: "引擎做不到", redundant: "已去重淘汰",
    candidate: "已入選", statistical_fail: "統計檢查未通過",
    impl_blocked: "實現受阻", impl_failed: "實現未通過", zero_trades: "校驗區間無成交",
    review_mismatch: "抽查不符", review_unclear: "抽查發現規則含糊", review_failed: "抽查沒有結論", freezable: "可凍結",
    quota: "額度用盡，可稍後重試", skipped: "跳過（引擎做不到）", eliminated: "已淘汰", ai_pending: "AI 自動處理中", superseded: "已被新版取代",
    sheet: "寫規則單", impl: "寫實現", review: "抽查", freeze: "凍結",
    current_results: "當前結果", historical: "歷史結果", estimate: "估算", estimated: "估算",
    off: "關閉", report: "僅報告", enforce: "強制檢查", fixed: "統一點差", data: "數據點差",
    live_avg: "實時均值", reachable: "可連通", online: "在線", offline: "離線", unconfigured: "未配置",
  };
  const toneStates = {
    ok: "ok healthy normal active running ready monitoring allow open fresh current pass passed recovered primary reachable online",
    idle: "stopped standby_path drill_paused clean not_started disabled missing closed idle standby not_applicable not_reached empty source_empty cancelled released completed complete done success succeeded checked consumed armed not_overdue not_due frozen unfrozen builtin unconfigured",
    warn: "starting busy paused pending queued partial waiting action_required cancelling stopping halted daily_locked reduce_only waiting_for_admission owned_elsewhere awaiting_human awaiting_ruling in_progress interrupted tracking second_round_tracking gap backup deferred pending_cohort degraded",
    fault: "stale expired overdue fault fail failed error unmanaged unmanaged_process unavailable blocked block mismatch offline",
  };
  const stateTones = Object.fromEntries(Object.entries(toneStates).flatMap(([tone, states]) =>
    states.split(" ").map((state) => [state, tone])));
  const projectionTitles = {
    overview: "總覽狀態", gen: "生成作業狀態", screen: "篩選作業狀態", pregate: "頻率預檢",
    scheduler: "排程狀態", work: "受控作業", batches: "批次作業", admission: "入場狀態",
    screen_jobs: "篩選任務", shadow: "影子作業狀態", shadow_routes: "影子行情路由",
    risk: "帳戶風控", real: "真倉", system: "系統", offnetwork: "家中網路狀態",
    generation: "生成作業狀態",
  };
  // These values are identifiers in their own domains, not generic operation states.
  const genflowStepLabels = {
    sheet: "寫規則單", ruling: "併入裁定", impl: "寫實現", verify: "重新校驗",
    review: "抽查", freeze: "凍結",
    verify_lint: "檢查規則單", verify_prepare: "準備校驗", verify_parameters: "檢查參數",
    verify_full_run_1: "首次完整回測", verify_cut_points: "準備截斷點", verify_full_run_2: "第二次完整回測",
    verify_truncation: "截斷驗證", verify_write_record: "寫入校驗記錄", sample: "平台抽樣",
    review_prepare: "準備核算腳本", review_calc: "平台核算", review_conclusion: "生成抽查結論",
  };
  const secondRoundStateLabels = {
    awaiting_native_shadow_registration: "等待原生影子註冊",
    audit_without_reservation: "有核對記錄但無預約", complete: "已完成", cancelled_by_operator: "操作員已取消",
    eligible_entry_rejected_without_reservation: "合格入場未預約而遭拒",
    eligible_waiting_native_entry: "等待原生入場",
    deferred_batch_coordinator_active: "等待批次協調器空閒",
    deferred_development_work: "等待開發作業完成",
    deferred_generation_plan_active: "等待生成計畫完成",
    failed: "失敗", failed_closed: "安全關閉失敗", family_not_registered: "家族未註冊",
    identity_incomplete: "身分資料不完整", identity_error: "身分資料錯誤",
    shadow_identity_ambiguous: "影子身分不唯一", shadow_mature_for_full_qualification: "影子觀測已成熟，可完整評估",
    shadow_registration_time_unverified: "影子註冊時間未確認",
    first_round_passed: "第一輪通過", first_round_reservation_missing: "缺少第一輪預約",
    ledger_audit_mismatch: "賬本核對不符", native_attempt_uncertain: "原生嘗試結果待確認",
    not_yet_qualified: "尚未合格", paused_by_operator: "操作員已暫停", paused_manual: "手動暫停",
    registered: "已註冊", registered_family: "家族已註冊", registered_version_mismatch: "註冊版本不符",
    report_identity_mismatch: "報告身分不符", reserved_no_terminal_audit: "已預約，尚無終態核對",
    native_entry_started: "原生入場已開始", second_round_tracking: "第二輪追蹤中", skipped: "已跳過", waiting_qualification_refresh: "等待資格更新",
    waiting_shadow_as_of_maturity: "等待影子觀測成熟", waiting_shadow_minimum_months: "等待影子滿最低月數",
  };
  const secondRoundTerminalLabels = {
    complete: "已完成", failed_closed: "失敗，已封鎖", ledger_audit_mismatch: "賬本核對不符",
    reserved_no_terminal_audit: "已預約，尚無終態核對", audit_without_reservation: "有核對記錄但無預約",
  };
  const namedValueLabels = {
    mode: { estimate: "估算", off: "關閉", report: "僅報告", enforce: "強制檢查" },
    round: { first: "第一輪", first_round: "第一輪", second: "第二輪", second_round: "第二輪" },
    spread: { fixed: "統一點差", data: "數據點差", live_avg: "實時均值" },
    costMode: { fixed: "統一點差", data: "數據點差" },
  };
  const namedValue = (domain, value) => Object.hasOwn(namedValueLabels[domain], value)
    ? namedValueLabels[domain][value] : (value || "未知");
  const batchKindLabels = { main: "主批次", cot: "COT 批次", native: "原生作業", generation: "策略生成", gen: "策略生成", screen: "策略篩選" };
  const batchKindLabel = (value) => Object.hasOwn(batchKindLabels, value) ? batchKindLabels[value] : (value || "未知");
  const workStateLabel = (value, fallback) => FX.stateLabel(value || fallback);
  const routeSourceLabels = { primary: "主要來源", backup: "備援來源", waiting: "等待中", unknown: "未知", disabled: "未啟用" };
  FX.shadowRouteLabel = (value) => Object.hasOwn(routeSourceLabels, value) ? routeSourceLabels[value] : (value || "未知");
  const batchPhaseLabel = (value) => value === "generation" ? "策略生成"
    : Object.hasOwn(namedValueLabels.round, value) ? namedValue("round", value) : FX.genflowStepLabel(value);
  const rulesetLabels = { two_round_v2: "兩輪制 v2", legacy_five_gate_v1: "舊版規則 v1" };
  const reasonLabels = {
    ADMISSION_CLOSED: "已關閉作業受理", ADMISSION_MISSING: "未找到受理狀態",
    ADMISSION_OPEN: "作業受理中", ADMISSION_OPEN_TIME_MISSING: "受理時間未知", ADMISSION_READ_ERROR: "無法讀取受理狀態",
    BATCH_MANAGER_UNAVAILABLE: "批次管理不可用", BATCH_SOURCE_ERROR: "無法讀取批次資料",
    BATCH_HALTED: "已停止待處理",
    BATCH_RUNNING: "批次執行中", BATCH_ACTIVE: "批次執行中", BATCH_QUEUED: "批次排隊中",
    BATCH_PAUSED: "批次已暫停", BATCH_CANCELLING: "批次取消中", BATCH_SECOND_ROUND_TRACKING: "第二輪追蹤中",
    BATCH_COMPLETED: "批次已完成", BATCH_CANCELLED: "批次已取消", BATCH_UNKNOWN: "批次狀態未知",
    BATCH_RUNNING_STALE: "批次資料過舊", BATCH_ACTIVE_STALE: "批次資料過舊", BATCH_QUEUED_STALE: "批次排隊資料過舊",
    BATCH_PAUSED_STALE: "批次資料過舊", BATCH_CANCELLING_STALE: "批次資料過舊", BATCH_SECOND_ROUND_TRACKING_STALE: "第二輪資料過舊",
    BATCH_COMPLETED_STALE: "批次資料過舊", BATCH_CANCELLED_STALE: "批次資料過舊",
    BATCH_RUNNING_MISSING: "缺少批次時間", BATCH_ACTIVE_MISSING: "缺少批次時間", BATCH_QUEUED_MISSING: "缺少批次時間",
    BATCH_PAUSED_MISSING: "缺少批次時間", BATCH_CANCELLING_MISSING: "缺少批次時間", BATCH_SECOND_ROUND_TRACKING_MISSING: "缺少第二輪時間",
    BATCH_COMPLETED_MISSING: "缺少批次時間", BATCH_CANCELLED_MISSING: "缺少批次時間",
    GEN_AWAITING_HUMAN: "生成等待裁定", GEN_QUEUED: "生成排隊中", GEN_RUNNING: "生成執行中",
    GEN_STATE_MISSING: "缺少生成狀態", GEN_STATE_UNKNOWN: "生成狀態未知",
    GEN_IMPORTED: "已導入", GEN_SHEET_FAILED: "規則單未通過", GEN_ENGINE_GAP: "引擎做不到",
    GEN_IMPL_BLOCKED: "實現受阻", GEN_IMPL_FAILED: "實現未通過", GEN_ZERO_TRADES: "校驗區間無成交",
    GEN_REVIEW_MISMATCH: "抽查不符", GEN_REVIEW_FAILED: "抽查沒有結論", GEN_FREEZABLE: "可凍結",
    GEN_FROZEN: "已凍結", GEN_INTERRUPTED: "中斷", GEN_CANCELLED: "已取消", GEN_QUOTA: "額度用盡，可稍後重試",
    GEN_ERROR: "出錯", GEN_SKIPPED: "跳過（引擎做不到）", GEN_ELIMINATED: "已淘汰", GEN_AI_PENDING: "AI 自動處理中",
    GEN_REVIEW_UNCLEAR: "抽查發現規則含糊",
    PREGATE_FREQUENCY_BELOW_THRESHOLD: "預估頻率低於門檻", PREGATE_FREQUENCY_ESTIMATED: "已估算頻率",
    PREGATE_HISTORICAL_IDENTITY: "預檢屬歷史版本", PREGATE_INSUFFICIENT_DATA: "預檢資料不足",
    PROJECTION_PANEL_ERROR: "狀態面板讀取失敗", PROJECTION_SOURCE_ERROR: "來源讀取失敗",
    RISK_ACCOUNT_CURRENT: "已讀取帳戶觀測", RISK_ACCOUNT_DISABLED: "尚未啟用風控",
    RISK_ACCOUNT_NO_EVENTS: "尚無帳戶觀測", RISK_ACCOUNT_STALE: "帳戶觀測已過舊", RISK_LEDGER_BUSY: "風控賬本忙碌",
    SCHEDULER_HEARTBEAT_ALIVE: "排程心跳正常", SCHEDULER_HEARTBEAT_MISSING: "未收到排程心跳",
    SCHEDULER_HEARTBEAT_STALE: "排程心跳過舊", SCHEDULER_STOPPED: "排程已停止",
    SCHEDULER_TICK_FAILED: "排程執行失敗", SCHEDULER_UNAVAILABLE: "無法取得排程狀態",
    SCREEN_CURRENT_RESULTS: "已有當前版本結果", SCREEN_NO_CURRENT_RESULTS: "沒有當前版本結果",
    SCREEN_ARCHIVED_RESULTS: "已有舊制封存判定",
    SCREEN_RESULTS_STALE: "篩選結果過舊", SCREEN_JOBS_UNAVAILABLE: "無法取得篩選任務",
    SCREEN_JOB_TIMESTAMP_UNKNOWN: "篩選任務時間未知",
    SCREEN_JOB_RUNNING: "篩選任務執行中", SCREEN_JOB_QUEUED: "篩選任務排隊中",
    SCREEN_JOB_COMPLETED: "篩選任務已完成", SCREEN_JOB_FAILED: "篩選任務失敗",
    SCREEN_JOB_CANCELLED: "篩選任務已取消", SCREEN_JOB_UNKNOWN: "篩選任務狀態未知",
    SHADOW_ADMISSION_CLOSED: "作業受理已關閉", SHADOW_EVIDENCE_MISSING: "缺少管道處理證據",
    SHADOW_HISTORY_READ_ERROR: "無法讀取切換記錄", SHADOW_JOURNAL_DISCOVERY_ERROR: "無法列出管道日誌",
    SHADOW_LEDGER_BUSY: "管道賬本忙碌", SHADOW_LEDGER_READ_ERROR: "無法讀取管道賬本",
    SHADOW_PIPELINES: "管道數量", SHADOW_ROUTE_CONFIG_ERROR: "無法讀取行情路由",
    SHADOW_UNKNOWN: "影子狀態未知", SHADOW_NORMAL: "影子正常", SHADOW_WAITING: "影子等待中",
    SHADOW_STALE: "影子資料過舊", SHADOW_FAULT: "影子故障", SHADOW_DISABLED: "影子未啟用",
    SHADOW_CURRENT: "目前有效", SHADOW_CLOSED: "已關閉", SHADOW_GAP: "資料有缺口",
    SHADOW_ERROR: "故障", SHADOW_FAILED: "失敗",
    TIMESTAMP_IN_FUTURE: "來源時間晚於目前時間",
    WORK_ACTIVE: "有作業執行中", WORK_HEARTBEAT_STALE: "作業心跳過舊", WORK_IDLE: "沒有執行中的作業",
    WORK_QUEUED: "有作業排隊", WORK_QUEUE_STALE: "排隊資料過舊",
    primary_stale: "主要來源資料過舊", primary_unavailable: "主要來源無法取得", primary_recovered: "主要來源已恢復",
    source_rejected: "來源策略已拒絕", position_unavailable: "沒有可減倉或平倉的持倉",
    source_order_unreserved: "來源成交缺少帳戶預約", order_already_terminal: "訂單已終結",
  };
  const lookup = (labels, value) => Object.hasOwn(labels, value) ? labels[value] : "未知";
  FX.joinText = (values, separator = " · ") => values.flat(Infinity)
    .filter((value) => value !== null && value !== undefined && value !== false)
    .map((value) => String(value).trim()).filter(Boolean).join(separator);
  FX.stateLabel = (value) => lookup(stateLabels, value);
  FX.stateTone = (value) => Object.hasOwn(stateTones, value) ? stateTones[value] : "unknown";
  FX.stateBadge = (value, { label, tone, title } = {}) =>
    FX.h("span.badge." + (tone || FX.stateTone(value)), { title: title || value }, label || FX.stateLabel(value));
  FX.pageLabel = (value) => Object.hasOwn(projectionTitles, value) ? projectionTitles[value] : (value || "未知");
  FX.genflowStepLabel = (value) => Object.hasOwn(genflowStepLabels, value) ? genflowStepLabels[value] : (value || "未知");
  FX.secondRoundStateLabel = (value) => {
    if (Object.hasOwn(secondRoundStateLabels, value)) return secondRoundStateLabels[value];
    for (const [prefix, label] of [["deferred_guard_read_error: ", "等待守衛狀態讀取："], ["deferred_rules_read_error: ", "等待規則讀取："]]) {
      if (value?.startsWith(prefix)) return label + value.slice(prefix.length);
    }
    return value || "未知";
  };
  FX.rulesetLabel = (value, fallback = "未知") => Object.hasOwn(rulesetLabels, value) ? rulesetLabels[value] : fallback;
  FX.reasonLabel = (value, fallback = "未知") => {
    if (!value) return "";
    if (Object.hasOwn(reasonLabels, value)) return reasonLabels[value];
    return value || fallback;
  };

  // ── 取數 ────────────────────────────────────────────
  // 同一頁顯示的研究進度與提交一起核對。其他頁面的讀取不能更新此頁的版本。
  let researchVersion = "";
  function rememberResearch(body) {
    const next = body?.research_version;
    if (typeof next !== "string") return;
    const [owner, revision] = next.split(".");
    const [lastOwner, lastRevision] = researchVersion.split(".");
    if (owner !== lastOwner || Number(revision) >= Number(lastRevision)) researchVersion = next;
  }
  FX.get = async function (path, { signal, token = false } = {}) {
    const headers = token ? { Accept: "application/json", "X-FX-Token": FX.token() } : { Accept: "application/json" };
    const r = await fetch(path, { headers, signal });
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) {
      const error = new Error((body && body.error) || "讀取失敗（" + r.status + "）");
      error.status = r.status;
      throw error;
    }
    if (!signal?.aborted) rememberResearch(body);
    return body;
  };
  // read(signal) 回傳到下次輪詢的毫秒數。離開頁面或切到背景時撤回讀取。
  FX.visiblePoll = function (read, onHidden) {
    let timer, controller, pending, destroyed = false;
    function pause() {
      clearTimeout(timer);
      controller?.abort();
      controller = pending = null;
    }
    function refresh(replace = false) {
      if (destroyed || document.hidden || document.visibilityState === "hidden") return Promise.resolve();
      if (replace === true) pause();
      if (pending) return pending;
      clearTimeout(timer);
      controller = new AbortController();
      const { signal } = controller;
      pending = read(signal).then((delay) => {
        if (delay > 0 && !signal.aborted) timer = setTimeout(refresh, delay);
      }).finally(() => { if (!signal.aborted) controller = pending = null; });
      return pending;
    }
    function visibilityChanged() {
      if (document.hidden || document.visibilityState === "hidden") {
        pause();
        onHidden?.();
      }
      else refresh();
    }
    document.addEventListener("visibilitychange", visibilityChanged);
    return { refresh, destroy() {
      destroyed = true;
      pause();
      document.removeEventListener("visibilitychange", visibilityChanged);
    } };
  };

  // 只有這三個純展示頁的上次成功結果可供回訪顯示。詳情、資格及操作一律另行取數。
  const listSnapshots = new Map([["/api/strategies", null], ["/api/strategies?view=focus", null],
    ["/api/runs", null], ["/api/overview", null]]);
  FX.mountReadView = function (path, notice, render, { interval = 0, preview } = {}) {
    if (!listSnapshots.has(path)) throw new Error("此頁面不支援保留資料");
    let saved = listSnapshots.get(path), partial = null, phase = "loading", failure = "";
    const message = FX.h("span", { tabindex: "-1" });
    const retry = FX.h("button.btn", { type: "button", hidden: true, onclick: () => poll.refresh() }, "重試");
    notice.append(message, retry);
    function showStatus() {
      const failed = phase === "failed", loading = phase === "loading";
      const hadFocus = document.activeElement === retry;
      const shown = saved || partial;
      message.classList.toggle("loading", loading && !shown);
      message.classList.toggle("neg", failed);
      const stamp = shown ? [partial ? "清單預覽讀取於 " : failed || loading ? "上次成功更新 " : "更新於 ",
        FX.timeNode(shown.at, "sec"), `（${FX.tzLabel()}）`] : [];
      const status = failed ? (partial ? preview.label : "") + "更新失敗：" + failure
        : loading ? (partial ? preview.label + "更新中…" : saved ? "更新中…" : "讀取中…")
        : interval ? `每 ${interval / 1000} 秒自動刷新` : "";
      FX.fill(message, ...stamp, shown && status ? " · " : "", status);
      retry.hidden = !failed;
      if (hadFocus && retry.hidden) message.focus?.({ preventScroll: true });
    }
    const poll = FX.visiblePoll(async (signal) => {
      if (interval && FX.isEditing()) return 3000;
      phase = "loading";
      showStatus();
      try {
        const firstPreview = preview && !saved && !partial;
        let data = await FX.get(firstPreview ? path + "?view=preview" : path, { signal });
        if (signal.aborted) return;
        if (firstPreview && preview.pending(data)) {
          render(data);
          partial = { data, at: new Date().toISOString() };
          showStatus();
          data = await FX.get(path, { signal });
        }
        if (signal.aborted) return;
        if (preview?.pending(data)) {
          // 個別行讀取中變動：照樣顯示已讀到的內容，該行標「待更新」，稍後自動重取。
          render(data);
          partial = { data, at: new Date().toISOString() };
          phase = "failed";
          failure = "部分項目正在更新，稍後自動重試";
          showStatus();
          return interval || 5000;
        }
        render(data);
        partial = null;
        saved = { data, at: (path === "/api/overview" && data.now) || new Date().toISOString() };
        listSnapshots.set(path, saved);
        phase = "ready";
      } catch (error) {
        if (signal.aborted) return;
        phase = "failed";
        failure = error.message;
      }
      showStatus();
      return interval;
    });
    const onTz = () => {
      const shown = saved || partial;
      if (shown) render(shown.data);
      showStatus();
    };
    if (saved) render(saved.data);
    poll.refresh();
    document.addEventListener("fx-tz", onTz);
    return () => { poll.destroy(); document.removeEventListener("fx-tz", onTz); };
  };
  // Consistent operational status cards for the Gen/Screen/Shadow/System projections.
  FX.projectionPanel = function (title, panel, href, opts) {
    const collapsible = opts?.collapsible === true && panel && !panel.error;
    const reportsCount = Array.isArray(panel?.reports) ? panel.reports.filter((r) => r.code).length : 0;
    const box = collapsible
      ? FX.h("details.panel.projection-panel", { "data-projection-key": "pregate" },
        FX.h("summary.projection-panel-summary", null,
          FX.h("h3", null, `${title}${reportsCount ? ` · ${reportsCount} 筆` : ""}`)))
      : FX.h("section.panel.projection-panel", null, FX.h("h3", null, title));
    if (!panel) { box.appendChild(FX.h("p.small.muted", null, "尚無狀態資料")); return box; }
    if (panel.error) {
      const err = typeof panel.error === "object" ? panel.error : { message: String(panel.error) };
      box.appendChild(FX.h("p.projection-fault", { role: "status" }, "此面板讀取失敗：" + (err.message || err.error || "資料格式不符"),
        FX.h("span", { style: { display: "block" }, title: err.reason_code }, FX.reasonLabel(err.reason_code || "PROJECTION_PANEL_ERROR")),
        err.next_action ? FX.h("span", { style: { display: "block" } }, err.next_action) : null));
      return box;
    }
    const cards = Array.isArray(panel.cards) ? panel.cards : [];
    if (!cards.length) { box.appendChild(FX.h("p.small.muted", null, "目前沒有狀態項目")); return box; }
    const batchRows = cards.filter((r) => r.batch_id);
    const projectionDetail = (c) => FX.joinText([
      ["ADMISSION_CLOSED", "SHADOW_ADMISSION_CLOSED"].includes(c.reason_code) ? "系統停機中" : c.display_message,
      FX.reasonLabel(c.reason_code), c.owner && "負責：" + c.owner,
    ]);
    const stateOf = (c) => {
      if (c.stale || c.state === "stale") return "stale";
      if (c.state === "fault" || c.state === "unknown") return c.state;
      if (c.closed === true) return "closed";
      if (c.reason_code === "SCHEDULER_STOPPED") return "stopped";
      if (c.reason_code === "WORK_IDLE") return "idle";
      return (c.batch_id && c.state_label) || c.state;
    };
    const renderCard = (c) => {
      try {
        const state = stateOf(c), id = c.entity_id || c.id;
        const detail = projectionDetail(c);
        const label = c.title || c.code || (Object.hasOwn(projectionTitles, id) ? FX.pageLabel(id) : id) || "狀態";
        const value = c.pipeline_count !== undefined ? `${c.pipeline_count} 條管道 · 只作數量` : c.count ?? c.value;
        const stateLabel = typeof c.state_label === "string" && c.state_label.trim() && c.state_label !== FX.stateLabel(state)
          ? c.state_label : null;
        const content = [FX.h("div.projection-card-top", null, FX.h("span.projection-label", null, label), FX.stateBadge(state)),
          value != null ? FX.h("b.projection-value", null, String(value)) : null,
          stateLabel ? FX.h("span.projection-value", null, stateLabel) : null,
          detail ? FX.h("span.projection-detail", { title: c.reason_code }, detail) : null,
          c.next_action || c.direction_prompt ? FX.h("span.projection-next", null, c.direction_prompt || c.next_action) : null,
          c.as_of || c.freshness_age_seconds !== undefined ? FX.h("span.projection-time", null,
            c.as_of ? FX.timeNode(c.as_of, "sec", id === "scheduler" ? "最後心跳 " : "更新 ") : "資料時間未知",
            c.freshness_age_seconds != null ? " · " + FX.ago(Date.now() / 1000 - Number(c.freshness_age_seconds)) : null) : null];
        const link = c.href || (c.code && href ? (href.endsWith("/") ? href : href + "/") + encodeURIComponent(c.code) : null);
        return link ? FX.h("a.projection-card", { href: link, title: label, "data-focus-key": `projection:${title}:${id || link}` }, ...content) : FX.h("article.projection-card", null, ...content);
      } catch (e) { return FX.h("article.projection-card.projection-fault", null, "狀態卡格式錯誤：" + e.message); }
    };
    const visibleCards = cards.slice(0, opts?.compact ? 3 : 8);
    if (!batchRows.length) {
      box.appendChild(FX.h("div.projection-cards", null, visibleCards.map(renderCard)));
    }
    if (!batchRows.length && cards.length > visibleCards.length) {
      const more = FX.h("div.projection-cards", null, cards.slice(visibleCards.length).map(renderCard));
      box.appendChild(FX.h("details.projection-more", { "data-projection-key": "more:" + title },
        FX.h("summary", null, `其餘 ${cards.length - visibleCards.length} 項狀態`), more));
    }
    if (panel.counts && typeof panel.counts === "object") {
      const counts = FX.h("div.projection-counts", { "aria-label": "影子管道狀態數量" });
      Object.entries(panel.counts).forEach(([state, x]) => {
        const ids = Array.isArray(x?.ids) ? x.ids : [];
        const label = FX.stateLabel(state) + " " + (x?.count ?? ids.length);
        const items = ids.length ? ids.map((pipelineId) => FX.h("a.projection-id", { href: "#/shadow/" + encodeURIComponent(pipelineId) }, pipelineId)) : [FX.h("span.projection-id.muted", null, "無管道")];
        counts.appendChild(FX.h("details.projection-count", { "data-projection-key": "count:" + state }, FX.h("summary", null, FX.h("b", null, label)), FX.h("span.projection-id-list", null, items)));
      });
      box.appendChild(counts);
    }
    if (panel.summary && typeof panel.summary === "object") {
      const metricLabels = { total: "任務總數", running: "執行中", queued: "排隊中", awaiting_human: "待你處理", needs_you: "需要你決定", freezable: "可凍結", failed: "失敗／中斷", frozen: "已凍結", current: "當前結果", passed: "通過", historical: "歷史結果", not_screened: "未篩選" };
      const metricHints = { running: "查看目前執行步驟與開始時間。", queued: "查看隊列並確認受理狀態。", awaiting_human: "打開待你裁定的任務。", needs_you: "檢查阻塞項並決定下一步。", failed: "查看錯誤後決定是否重跑。", passed: "通過當前凍結版本的篩選。", historical: "歷史結果不代表目前版本狀態。", current: "只統計當前凍結版本結果。" };
      if (cards.some((card) => card.entity_id === "screen")) {
        metricLabels.failed = "未通過篩選條件";
        metricHints.failed = "打開策略可查看未通過的條件與數值。";
      }
      const metrics = Object.entries(panel.summary).filter(([, v]) => typeof v === "number").map(([key, value]) =>
        FX.h("div.projection-metric", { title: metricHints[key] || "此數字來自目前投影快照" },
          FX.h("b", null, String(value)), FX.h("span", { title: key }, Object.hasOwn(metricLabels, key) ? metricLabels[key] : key)));
      if (metrics.length) box.appendChild(FX.h("div.projection-metrics", null, metrics,
        FX.h("span.projection-next", null, panel.summary.needs_you ? metricHints.needs_you : panel.summary.failed ? metricHints.failed : panel.summary.passed ? metricHints.passed : "數字反映目前狀態快照。"),
        FX.h("span.projection-time", null, "合計只作數量參考；請查看狀態與時間。")));
    }
    if (Array.isArray(panel.reports) && panel.reports.length) {
      const rows = panel.reports.map((r) => {
        const card = r.card || cards.find((item) => item.code === r.code) || {}, isEstimate = r.current === true && card.state !== "stale" && card.state !== "unknown";
        const number = isEstimate && r.projected_tune_trades !== null && r.projected_tune_trades !== undefined
          ? `預估 ${FX.num(r.projected_tune_trades, 1)} 筆／調參段 · 門檻 ${FX.num(r.threshold, 1)}` : "無法估算";
        return FX.h("article.projection-report", null,
          FX.h("div.projection-card-top", null, FX.h("b", null, r.code || "頻率預檢"), FX.stateBadge(card.state, { label: r.display_message || "無法估算" })),
          FX.h("span.projection-value", { title: "以通過門檻的預估成交數衡量時，越高越好；此數字只作數量參考。" }, number),
          FX.h("span.projection-detail", { title: FX.joinText([r.mode, card.reason_code]) }, FX.joinText([r.mode && namedValue("mode", r.mode), FX.reasonLabel(card.reason_code)])),
          FX.h("span.projection-time", null, r.at ? FX.timeNode(r.at, "sec", "預檢時間 ") : "尚無預檢時間"),
          FX.h("span.projection-next", null, card.next_action || "完成凍結版本篩選後重新估算。"),
          FX.h("span.projection-time", null, "達到門檻的預估筆數越高越好；只作數量參考。"));
      });
      box.appendChild(FX.h("div.projection-reports", null, rows));
    }
    if (!batchRows.length && (panel.current || panel.pending || panel.last_completed || panel.awaiting_human)) {
      const columns = [
        ["執行中", panel.current || [], (r) => r.started_at, "started_at"],
        ["排隊中", panel.pending || [], (r) => r.updated_at, "updated_at"],
        ["最近完成", panel.last_completed || [], (r) => r.finished_at, "finished_at"],
        ["待你處理", panel.awaiting_human || [], (r) => r.updated_at, "updated_at", "awaiting_ruling"],
        ["歷史作業（狀態過舊）", panel.stale_work || [], (r) => r.started_at || r.updated_at, "stale"],
      ];
      if (panel.fault_work?.length) columns.push(["故障作業", panel.fault_work, (r) => r.updated_at, "fault"]);
      const groups = columns.map(([label, rows, timeOf, timeKind, fallbackState]) => FX.h("section.projection-work-group", null,
        FX.h("h4", null, label + " · " + rows.length),
        rows.length ? rows.slice(0, 6).map((r) => FX.h("div.projection-work-row", null,
          FX.h("b", null, r.title || r.code || r.id || "作業"),
          FX.h("span", null, FX.joinText([r.kind && batchKindLabel(r.kind), r.status === "stale" ? "歷史記錄" : workStateLabel(r.status || r.state || (r.terminal === true ? "completed" : r.terminal === false ? "tracking" : null), fallbackState),
            (r.running_step || r.current_phase || r.queued_step) && FX.genflowStepLabel(r.running_step || r.current_phase || r.queued_step),
            r.questions ? `${r.required || 0}/${r.questions} 題必答` : ""])),
          timeOf(r) ? FX.timeNode(timeOf(r), "sec", timeKind === "started_at" ? "開始於 " : timeKind === "finished_at" ? "完成於 " : "更新於 ") : FX.h("time", null, "時間未知"))) : FX.h("p.small.muted", null, "目前沒有項目")));
      const sourceErrors = panel.source_errors && !Array.isArray(panel.source_errors) && Object.entries(panel.source_errors);
      box.appendChild(FX.h("div.projection-work", null, groups,
        sourceErrors?.length ? FX.h("div.projection-source-errors", null, sourceErrors.map(([source, error]) => FX.h("p.projection-fault",
            { title: FX.joinText([source, typeof error === "string" ? error : error?.reason_code]) }, `${FX.pageLabel(source)}：${error?.message || FX.reasonLabel(typeof error === "string" ? error : error?.reason_code) || "來源讀取失敗"}`))) : null));
    }
    if (batchRows.length) {
      const batches = batchRows.map((r) => FX.h("article.projection-report", null,
        FX.h("div.projection-card-top", null, FX.h("b", null, r.batch_id), FX.stateBadge(stateOf(r))),
        FX.h("span.projection-detail", null, FX.joinText([namedValue("round", r.round) !== "未知" ? namedValue("round", r.round) : batchKindLabel(r.kind), r.phase && batchPhaseLabel(r.phase), `${r.completed ?? 0}/${r.total ?? "—"}`])),
        r.second_round?.tracked != null ? FX.h("span.projection-detail", null, FX.joinText([
          "第二輪", `符合 ${r.second_round.eligible ?? 0}`, `追蹤 ${r.second_round.tracked}`,
          r.second_round.terminal != null ? "終態 " + (r.second_round.terminal === true ? "已完成" : r.second_round.terminal === false ? "追蹤中" : (Object.hasOwn(secondRoundTerminalLabels, r.second_round.terminal) ? secondRoundTerminalLabels[r.second_round.terminal] : r.second_round.terminal)) : null,
          FX.joinText(Object.entries(r.second_round.state_counts || {}).map(([k, v]) => `${FX.secondRoundStateLabel(k)} ${v}`), "／")])) : null,
        r.reason_code ? FX.h("span.projection-detail", { title: r.reason_code }, FX.reasonLabel(r.reason_code)) : null,
        r.next_action ? FX.h("span.projection-next", null, r.next_action) : null,
        FX.h("span.projection-time", null, r.as_of ? FX.timeNode(r.as_of, "sec", "資料時間 ") : "時間未知",
          r.freshness_age_seconds != null ? ` · ${FX.ago(Date.now()/1000-r.freshness_age_seconds)}` : "")));
      box.appendChild(FX.h("details.projection-more", { "data-projection-key": "batches" },
        FX.h("summary", null, `批次投影摘要（${batches.length}）`), FX.h("div.projection-reports", null, batches)));
    }
    if (Array.isArray(panel.pipelines) && panel.pipelines.length) {
      const rows = panel.pipelines.map((p) => {
        const card = p.card || p, state = stateOf(card);
        const route = p.failover;
        const currentSource = state === "normal" ? p.current_source || route?.current_source : null;
        const lastSource = p.last_qualified_m1_at ? p.last_source : null;
        const strategy = p.strategy_title || p.strategy;
        const shell = FX.h("article.projection-pipeline", null,
          FX.h("div.projection-pipeline-head", null,
            p.id ? FX.h("a.mono", { href: "#/shadow/" + encodeURIComponent(p.id), title: p.id }, p.id) : FX.h("span", null, "影子管道"),
            FX.h("span", { title: strategy }, FX.joinText([strategy, p.symbol, p.timeframe])),
            FX.stateBadge(state)),
          FX.h("div.projection-pipeline-evidence", null,
            FX.h("span", null, p.last_qualified_m1_at ? FX.timeNode(p.last_qualified_m1_at, "sec", "最後處理 M1 ") : "最後處理 M1 未知"),
            FX.h("span", null, p.cursor ? FX.timeNode(p.cursor, "sec", "賬本游標 ") : "賬本游標未知"),
            FX.h("span", null, "目前來源：" + (currentSource || "未知")),
            FX.h("span", null, "最後合格來源：" + (lastSource || "未知")),
            state === "waiting" && card.reason_code === "SHADOW_ADMISSION_CLOSED" && p.last_qualified_m1_at ? FX.h("span", null, FX.timeNode(p.last_qualified_m1_at, "sec", "停機期間最後行情 "), `（${FX.ago(p.last_qualified_m1_at)}）`) : null,
            card.display_message || card.reason_code ? FX.h("span.projection-detail", { title: card.reason_code }, projectionDetail(card)) : null,
            card.next_action ? FX.h("span.projection-next", null, card.next_action) : null));
        if (route) {
          const transitions = route.source_transitions || [];
          const switchRows = transitions.map((event) => FX.h("div.projection-work-row", null,
            FX.h("b", null, `${event.from || "—"} → ${event.to || "—"}`),
            FX.h("span", { title: event.reason }, event.reason ? FX.reasonLabel(event.reason) : "來源切換"),
            FX.timeNode(event.recorded_at || event.time, "sec")));
          shell.appendChild(FX.h("details.projection-route", { "data-projection-key": "route:" + p.id },
            FX.h("summary", { title: route.state }, FX.joinText([
              "故障切換：" + FX.shadowRouteLabel(route.state), route.primary && "主 " + route.primary, route.backup && "備 " + route.backup])),
            route.last_switch ? FX.h("p.projection-time", null, FX.timeNode(route.last_switch.recorded_at || route.last_switch.time || route.last_switch, "sec", "最近切換 ")) : null,
            route.history_error ? FX.h("p.projection-fault", { title: route.history_source }, FX.joinText([route.history_source && `來源：${route.history_source}`, FX.reasonLabel(route.history_error)])) : null,
            switchRows.length ? switchRows : route.history_error ? null : FX.h("p.small.muted", null, "沒有來源切換記錄")));
        }
        const cost = p.cost || {};
        const costRows = [
          (cost.measured || cost.measured_quote) && ["M1 點差實測", cost.measured || cost.measured_quote],
          (cost.estimated || cost.configured_estimate) && ["成本設定估算", cost.estimated || cost.configured_estimate],
          cost.estimated_quote && ["M1 報價估算", cost.estimated_quote],
        ].filter(Boolean);
        if (costRows.length) {
          const costNames = { spread_pips: "點差 pip", spread_floor_enabled: "點差下限", spread_floor_pips: "下限 pip", slippage_pips: "滑點 pip", commission_usd_per_lot: "手續費 USD／手", trade_through_pips: "穿價 pip", provenance: "來源", ask_rule: "報價規則", backfill: "回補資料", mode: "成本模式", spread_mode: "點差模式" };
          const quoteValueLabels = {
            provenance: { frozen_gap_profile_estimated_cost: "凍結缺口設定估算成本" },
            ask_rule: { frozen_gap_profile: "凍結缺口報價規則", live_avg: "實時均值" },
          };
          const fields = (obj) => FX.joinText(Object.entries(obj).filter(([, v]) => v != null && v !== "" && typeof v !== "object")
            .map(([k, v]) => {
              const labels = quoteValueLabels[k];
              const value = labels && Object.hasOwn(labels, v) ? labels[v]
                : k === "spread_mode" ? namedValue("spread", v)
                  : k === "mode" ? namedValue("costMode", v) : String(v);
              const name = Object.hasOwn(costNames, k) ? costNames[k] : k.replaceAll("_", " ");
              return `${name} ${typeof v === "number" ? FX.num(v, 2) : v === true ? "開" : v === false ? "關" : value}`;
            }));
          shell.appendChild(FX.h("div.projection-cost", null,
            ...costRows.map(([label, obj]) => FX.h("div", null, FX.h("b", null, label), FX.h("span", null, fields(obj) || "暫無成本數值"))),
            FX.h("span.projection-cost-hint", null, "成本越低越好；實測與估算分開顯示。")));
        }
        return shell;
      });
      box.appendChild(FX.h("div.projection-pipelines", null, rows));
    }
    const globalSourceErrors = Array.isArray(panel.source_errors) ? panel.source_errors.filter((e) => !e.pipeline_id) : [];
    if (globalSourceErrors.length) {
      box.appendChild(FX.h("div.projection-source-errors", null, globalSourceErrors.map((e) =>
        FX.h("p.projection-fault", { title: FX.joinText([e.reason_code, e.source]) }, FX.joinText([e.source && `來源：${e.source}`, FX.reasonLabel(e.reason_code)])))));
    }
    const rounds = panel.rounds || panel.screen_rounds;
    if (Array.isArray(rounds) && rounds.length) {
      box.appendChild(FX.h("div.projection-rounds", null, rounds.slice(0, 6).map((r) => FX.h("div.projection-round", null,
        FX.h("span", { title: r.round_id }, r.label || r.name || (r.round_id ? namedValue("round", r.round_id) : "篩選輪次")),
        FX.stateBadge(r.state, { label: r.state_label }),
        FX.timeNode(r.as_of || r.ended_at || r.started_at || r.time, "sec")))));
    }
    if (panel.as_of) box.appendChild(FX.h("p.projection-asof", null, FX.timeNode(panel.as_of, "sec", "面板資料時間 ")));
    return box;
  };
  FX.mountProjection = function (main, page, title, href) {
    const notice = FX.h("div"), content = FX.h("div");
    const host = FX.h("div.projection-slot", null, notice, content);
    const heading = main.firstElementChild;
    if (heading && heading.nextSibling) main.insertBefore(host, heading.nextSibling); else main.appendChild(host);
    const snapshots = new Map();
    let lastOk = null;
    const poll = FX.visiblePoll(async (signal) => {
      try {
        const payload = await FX.get("/api/projection/" + encodeURIComponent(page), { signal });
        if (signal.aborted) return;
        const panels = payload.panels || {};
        const names = title ? [page] : [...new Set([...Object.keys(panels), ...snapshots.keys()])];
        const stamp = Date.now() / 1000;
        const rows = names.map((name) => {
          const label = title || FX.pageLabel(name);
          const link = name === "screen_jobs" ? "#/screen" : href;
          const options = { collapsible: page === "screen" && name === "pregate" };
          const prev = snapshots.get(name);
          const panel = panels[name];
          let error = panel?.error || (!panel && { message: "未收到對應狀態面板" });
          if (!error) {
            try {
              const node = FX.projectionPanel(label, panel, link, options);
              snapshots.set(name, { panel, stamp });
              lastOk = stamp;
              return node;
            } catch (e) { error = e; }
          }
          if (!prev) return FX.projectionPanel(label, { error });
          const fault = FX.h("div");
          FX.sourceFailure(fault, prev.stamp, label, error);
          return [fault, FX.projectionPanel(label, prev.panel, link, options)];
        });
        FX.clear(notice);
        FX.refreshDetails(content, rows.length ? rows : FX.projectionPanel("標準化狀態", { error: { message: "沒有可顯示的狀態面板" } }));
      } catch (e) {
        if (!signal.aborted) FX.sourceFailure(notice, lastOk, title || "標準化狀態", e);
      }
      return 15000;
    });
    poll.refresh();
    return poll.destroy;
  };
  // Stop background refresh while a user is filling in or uploading a form.
  FX.isEditing = function () {
    const main = document && document.getElementById ? document.getElementById("main") : null;
    if (!main || !main.querySelectorAll) return false;
    const visible = (el) => !!(el && !el.hidden && (typeof el.getClientRects !== "function" || el.getClientRects().length));
    const controls = [];
    ["form", 'input[type="file"]', "[data-user-editing=true]"].forEach((selector) => { try { controls.push(...main.querySelectorAll(selector)); } catch (_) { /* DOM shim may not support this selector */ } });
    return controls.some((el) => visible(el) &&
      (el.hasAttribute?.("data-user-editing") || el.tagName === "FORM" || el.closest?.("details")?.open !== false));
  };
  FX.token = function () {
    const m = document.querySelector('meta[name="fx-token"]');
    return m ? m.getAttribute("content") || "" : "";
  };
  // 管理表單沿用原有提交入口，確認視窗直接顯示本次送出的目標和參數。
  FX.confirmCoreAction = function (label, path, obj) {
    return new Promise((resolve) => {
      const dlg = FX.h("dialog.core-review", { "aria-label": "確認內部管理操作" });
      const owner = document.querySelector(".core-hud");
      const dismiss = () => finish(false);
      const finish = (allowed) => {
        owner?.removeEventListener("fx-core-dispose", dismiss);
        dlg.close();
        dlg.remove();
        resolve(allowed);
      };
      owner?.addEventListener("fx-core-dispose", dismiss, { once: true });
      dlg.addEventListener("cancel", (event) => { event.preventDefault(); dismiss(); });
      const cancel = FX.h("button.btn", { type: "button", onclick: () => finish(false) }, "取消");
      const lines = Object.entries(obj || {}).filter(([k, v]) => k !== "expected" && v !== null && v !== undefined && v !== "")
        .map(([k, v]) => FX.h("li", null, k + "：" + (typeof v === "object" ? JSON.stringify(v) : String(v))));
      FX.fill(dlg, FX.h("h2", null, label), FX.h("p", null, "請核對這次操作的目標與參數。"),
        lines.length ? FX.h("ul", null, ...lines) : FX.h("p", null, "（沒有額外參數）"),
        FX.h("details", null, FX.h("summary", null, "詳情"), FX.h("code", null, path),
          FX.h("pre", null, JSON.stringify(obj, null, 2))),
        FX.h("div.core-mod-actions", null, cancel,
          FX.h("button.btn.primary", { type: "button", onclick: () => finish(true) }, "確認送出")));
      document.body.appendChild(dlg);
      dlg.showModal();
      cancel.focus();
    });
  };
  // 內嵌在系統核心的管理表單（core-workbench）：只讀／預覽請求不彈確認；頁面自己已確認過的操作不再確認第二次。
  FX.inWorkbench = function () {
    try {
      return !!(window.parent && window.parent !== window &&
        new URLSearchParams(window.location.search).get("core-workbench") === "1");
    } catch (_) { return false; }
  };
  const READ_ONLY_POSTS = [/\/preview$/, /^\/api\/operations\/connectivity$/, /^\/api\/operations\/assistant$/];
  let pageConfirmedAt = 0;
  if (FX.inWorkbench() && typeof window.confirm === "function") {
    const nativeConfirm = window.confirm.bind(window);
    window.confirm = function (message) {
      const ok = nativeConfirm(message);
      pageConfirmedAt = ok ? Date.now() : 0;
      return ok;
    };
  }
  FX.post = async function (path, obj, { readOnly = false } = {}) {
    if (FX.inWorkbench()) {
      const confirmedByPage = pageConfirmedAt && Date.now() - pageConfirmedAt < 10000;
      pageConfirmedAt = 0;
      const skip = readOnly || confirmedByPage || READ_ONLY_POSTS.some((re) => re.test(path));
      if (!skip && !await window.parent.FX.confirmCoreAction("送出管理表單", path, obj)) throw new Error("已取消送出");
    }
    const headers = { "Content-Type": "application/json", Accept: "application/json", "X-FX-Token": FX.token() };
    if (/^\/api\/(jobs|screen|optimize|shadow)(\/|$)/.test(path)) {
      if (researchVersion) headers["X-Research-Version"] = researchVersion;
      if (globalThis.crypto?.randomUUID) headers["X-Research-Request"] = crypto.randomUUID().replaceAll("-", "");
    }
    const r = await fetch(path, {
      method: "POST", headers,
      body: JSON.stringify(obj),
    });
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) {
      const error = new Error((body && body.error) || "提交失敗（" + r.status + "）");
      error.status = r.status;
      error.body = body;
      throw error;
    }
    rememberResearch(body);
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
  /** Keep keyed details and summaries alive while replacing their refreshed content. */
  FX.refreshDetails = function (host, ...children) {
    const selector = "details[data-refresh-key], details[data-projection-key]";
    const key = (node) => node.getAttribute("data-refresh-key") || node.getAttribute("data-projection-key");
    const active = document.activeElement;
    const focused = host.contains?.(active) ? active : null;
    const focusKey = focused?.getAttribute("data-focus-key");
    const saved = new Map(Array.from(host.querySelectorAll?.(selector) || [], (node) => [key(node), node]));
    const next = FX.h("div", null, children);
    for (const detail of Array.from(next.querySelectorAll?.(selector) || []).reverse()) {
      const previous = saved.get(key(detail));
      if (!previous || previous === detail) continue;
      const summary = previous.firstElementChild;
      const nextSummary = detail.firstElementChild;
      if (summary?.tagName.toLowerCase() === "summary" && nextSummary?.tagName.toLowerCase() === "summary") {
        FX.fill(summary, Array.from(nextSummary.childNodes));
        const title = nextSummary.getAttribute("title");
        if (title === null) summary.removeAttribute("title"); else summary.setAttribute("title", title);
        detail.replaceChild(summary, nextSummary);
      }
      FX.fill(previous, Array.from(detail.childNodes));
      detail.parentNode.replaceChild(previous, detail);
    }
    FX.fill(host, Array.from(next.childNodes));
    if (focused && document.activeElement !== focused) {
      const target = host.contains(focused) ? focused : focusKey && Array.from(host.querySelectorAll("[data-focus-key]"))
        .find((node) => node.getAttribute("data-focus-key") === focusKey);
      target?.focus?.({ preventScroll: true });
    }
    return host;
  };
  // 生成／收件頁沿用畫面讀到的狀態。舊版控制台兩個欄位皆無時，仍使用其原有提交方式。
  FX.generationProblem = function (view) {
    if (view && !Object.hasOwn(view, "generation_service") && !Object.hasOwn(view, "expected")) return "";
    const service = view?.generation_service;
    if (service?.state === "running" && service.available === true) {
      return view.expected ? "" : "尚未取得可操作的生成狀態，請重新整理。";
    }
    const reason = { missing: "生成服務尚未啟動。", stopped: "生成服務已停止。",
      stale: "生成服務的狀態已過期。", starting: "生成服務正在啟動。" }[service?.state];
    return service?.detail || reason || "暫時無法確認生成服務狀態，請稍後再試。";
  };
  FX.postGeneration = async function (view, path, body, codes = []) {
    const problem = FX.generationProblem(view);
    if (problem) throw new Error(problem);
    if (!view.expected) return FX.post(path, body);
    const expected = { ...view.expected };
    if (expected.tasks) {
      if (codes.some((code) => !Object.hasOwn(expected.tasks, code))) throw new Error("所選任務已更新，請重新核對。");
      expected.tasks = Object.fromEntries(codes.map((code) => [code, expected.tasks[code]]));
    }
    return FX.post(path, { ...body, expected });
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
          const detail = FX.joinText([a.provider, a.model, a.available === false ? "不可用" : ""], " · ");
          choices.push(FX.h("option", { value: id, disabled: a.available === false },
            (a.name || id) + (detail ? `（${detail}）` : "")));
        }
      });
      if (chosen && !list[chosen]) choices.push(FX.h("option", { value: chosen, disabled: true }, `${chosen}（不可用）`));
      return choices;
    },
    /** 當前生效工具的簡短文字：沒設角色 Agent 就只寫全域工具，否則逐角色列出。 */
    summary(st) {
      const G = FX.genTool;
      if (!st) return "";
      const base = Object.hasOwn(G.PROVIDER, st.provider) ? G.PROVIDER[st.provider] : (st.provider || "—");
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
    close: "M5 5l14 14M19 5L5 19",
    mark: "M3 17l5-6 4 3 6-8M15 6h3v3",
    brand: "M12 3a9 9 0 100 18 9 9 0 000-18zM6.5 14.5l3-3 2.2 1.8 5.8-6M12 3v2M21 12h-2",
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
  FX.timeNode = function (value, mode = "min", prefix = "", tag = "time") {
    return FX.h(tag, { "data-fx-time": value == null ? "" : FX.toSec(value) ?? "", "data-fx-time-mode": mode,
      "data-fx-time-prefix": prefix }, prefix + FX.fmtTime(value, mode));
  };
  document.addEventListener("fx-tz", () => {
    const main = document.getElementById?.("main");
    for (const node of main?.querySelectorAll?.("[data-fx-time]") || []) {
      const stamp = node.getAttribute("data-fx-time");
      FX.fill(node, node.getAttribute("data-fx-time-prefix") + FX.fmtTime(stamp === "" ? null : Number(stamp), node.getAttribute("data-fx-time-mode")));
    }
  });
  FX.sourceFailure = function (host, lastOk, label = "來源", error = null) {
    const retained = Number.isFinite(FX.toSec(lastOk));
    FX.fill(host, FX.h("p.small.neg", { role: "status", title: error?.message || null },
      `${label}讀取失敗`, retained ? ["，以下為保留內容（最後成功載入 ", FX.timeNode(lastOk, "sec"), "）"] : "，目前無可保留的內容。"));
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
    signal_close: "信號平倉", end_of_data: "區間結束強平", balance_depleted: "模擬餘額耗盡，結清餘倉",
  };
  FX.reasonText = (r) => FX.REASON[r] || r || "—";
  FX.DIR = { long: "做多", short: "做空" };
  FX.dirText = (d) => FX.DIR[d] || d || "—";
  FX.KIND = { open: "開倉", modify: "改單", close: "平倉", order: "掛單", cancel: "撤單" };
  FX.ORDER_KIND = { stop: "突破單", limit: "回撤單" };
  FX.ORDER_STATUS = { filled: "成交", cancelled: "策略撤單", replaced: "被新指令替換", expired: "過期", rejected: "觸發但被拒", end_of_data: "區間結束仍掛著" };
  FX.COST = { data: "用數據自帶點差", fixed: "統一指定點差" };
  FX.SIZING = { risk: "按風險比例", fixed: "固定手數" };
  // 兩個送出入口共用策略可用週期。若原週期失效，禁止瀏覽器自行送出第一項。
  FX.rerunTimeframe = function (detail, meta, preferred) {
    const choices = detail.rerun_timeframes || meta.rerun_timeframes || [];
    const missing = !choices.includes(preferred);
    return FX.h("select", { required: true, disabled: !missing && choices.length === 1 },
      missing ? FX.h("option", { value: "", selected: true, disabled: true }, "請選擇判定週期") : null,
      choices.map((tf) => FX.h("option", { value: tf, selected: tf === preferred }, tf)));
  };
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
    return FX.h(cls, { title: tip || fz.status }, fz.label || FX.stateLabel(fz.status));
  };
  FX.paramText = function (params, labels) {
    return FX.joinText(Object.entries(params || {}).map(([k, v]) => {
      const value = Array.isArray(v) ? FX.joinText(v, "、") : v;
      return value != null && value !== "" ? `${(labels && labels[k]) || k} ${value}` : null;
    }), "，");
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

  // ── 排序表格 ────────────────────────────────────────
  FX.replaceListTable = function (host, ...children) {
    const scroll = host.querySelector(".table-wrap")?.scrollLeft;
    const hadFocus = host.contains(document.activeElement);
    FX.refreshDetails(host, ...children);
    const wrap = host.querySelector(".table-wrap");
    if (wrap && scroll) wrap.scrollLeft = scroll;
    if (hadFocus && !host.contains(document.activeElement)) {
      (host.querySelector(".table-pager select") || host.querySelector(".grid-sort") || host).focus({ preventScroll: true });
    }
  };
  /** cols: [{key, label, get?(row), fmt?(v,row)→Node|string, cls?(v,row), num?:bool}] */
  FX.sortableTable = function (cols, rows, opts) {
    opts = opts || {};
    const state = opts.state || {};
    let sortKey = state.sortKey || opts.sortKey || null;
    let asc = state.asc !== undefined ? state.asc : (opts.asc !== undefined ? opts.asc : true);
    const pageSize = opts.pageSize || 0;
    const pageCount = pageSize ? Math.max(1, Math.ceil(rows.length / pageSize)) : 1;
    let page = Math.min(state.page || 0, pageCount - 1);
    const activeRow = pageSize && document.activeElement?.closest?.("tr[data-list-row]");
    let restoreRow = activeRow && activeRow.closest("table").classList.contains(opts.tableClass)
      ? activeRow.getAttribute("data-list-row") : null;
    const wrap = FX.h("div.table-wrap");
    let pager, previous, next, pageSelect;
    if (pageCount > 1) {
      const key = (part) => opts.focusScope + ":page:" + part;
      previous = FX.h("button.btn", { type: "button", "data-focus-key": key("previous"),
        onclick: () => { page--; render(); } }, "上一頁");
      next = FX.h("button.btn", { type: "button", "data-focus-key": key("next"),
        onclick: () => { page++; render(); } }, "下一頁");
      pageSelect = FX.h("select", { "aria-label": "選擇頁碼", "data-focus-key": key("select"),
        onchange: () => { page = Number(pageSelect.value); render(); } },
        Array.from({ length: pageCount }, (_, i) => FX.h("option", { value: String(i) }, String(i + 1))));
      pager = FX.h("div.table-pager", { role: "group", "aria-label": "表格分頁" }, previous,
        FX.h("label", null, "第 ", pageSelect, ` / ${pageCount} 頁`), next);
    }
    function val(c, r) { return c.get ? c.get(r) : r[c.key]; }
    function render(focusKey) {
      const data = rows.slice();
      const c = sortKey && cols.find((x) => x.key === sortKey);
      if (c && !c.sortPending) {
        data.sort((a, b) => {
          const x = val(c, a), y = val(c, b);
          if (x === y) return 0;
          if (x === null || x === undefined) return 1;
          if (y === null || y === undefined) return -1;
          return (x < y ? -1 : 1) * (asc ? 1 : -1);
        });
      }
      if (restoreRow !== null) {
        const index = data.findIndex((r) => r[opts.rowKey] === restoreRow);
        if (index >= 0) page = Math.floor(index / pageSize);
        restoreRow = null;
      }
      state.sortKey = sortKey; state.asc = asc; state.page = page;
      let focusButton = null;
      const thead = FX.h("thead", null, FX.h("tr", null, cols.map((c) => {
        const selected = c.sortable !== false && sortKey === c.key;
        const active = selected && !c.sortPending;
        const sortButton = c.sortable === false ? null : FX.h("button.grid-sort", {
          type: "button",
          "data-focus-key": opts.focusScope ? `${opts.focusScope}:sort:${c.key}` : null,
          onclick: () => {
            if (sortKey === c.key) asc = !asc; else { sortKey = c.key; asc = !c.num; }
            page = 0;
            if (opts.onSort) opts.onSort({ sortKey, asc });
            render(c.key);
          },
        }, c.label, selected && c.sortPending ? "（排序待更新）" : null);
        if (c.key === focusKey) focusButton = sortButton;
        return FX.h("th", {
          class: (c.num ? "num " : "") + (c.optional ? "hide-narrow " : "") + (c.sortable === false ? "" : "sortable") + (sortKey === c.key && !c.sortPending ? (asc ? " asc" : " desc") : ""),
          scope: "col", title: c.title || null,
          "aria-sort": active ? (asc ? "ascending" : "descending") : null,
        }, sortButton || c.label);
      })));
      const visibleData = pageSize ? data.slice(page * pageSize, (page + 1) * pageSize) : data;
      const tbody = FX.h("tbody", null, visibleData.map((r) => {
        const tr = FX.h("tr", { class: opts.rowClass ? opts.rowClass(r) : "", "data-list-row": opts.rowKey ? r[opts.rowKey] : null }, cols.map((c) => {
          const v = val(c, r);
          return FX.h("td", { class: (c.num ? "num " : "") + (c.optional ? "hide-narrow " : "") + (c.cls ? c.cls(v, r) : "") }, c.fmt ? c.fmt(v, r) : (v === null || v === undefined ? "—" : String(v)));
        }));
        if (opts.onRow) {
          tr.classList.add("clickable");
          tr.addEventListener("click", (event) => {
            if (!event.target.closest?.("a, button, input, select, textarea, label, summary")) opts.onRow(r);
          });
        }
        return tr;
      }));
      const table = FX.h("table.grid" + (opts.tableClass ? "." + opts.tableClass : ""), null, thead, tbody);
      if (pager && wrap.firstChild) wrap.replaceChild(table, wrap.firstChild);
      else FX.clear(wrap).appendChild(table);
      if (pager) {
        if (!pager.parentNode) wrap.appendChild(pager);
        const active = document.activeElement;
        previous.disabled = page === 0;
        next.disabled = page === pageCount - 1;
        pageSelect.value = String(page);
        if ((active === previous && previous.disabled) || (active === next && next.disabled)) pageSelect.focus({ preventScroll: true });
      }
      focusButton?.focus({ preventScroll: true });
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
  // 窄螢幕初次定位時，留出足以看清邊框和燭身的寬度。仍可手動縮放整段。
  const CANDLE_SPACING = 8;
  FX.candleCapacity = function (chart) {
    const width = chart.timeScale().width?.();
    return width ? Math.max(1, Math.floor(width / CANDLE_SPACING)) : Infinity;
  };
  /** 黑白 K 線共用同一套圖例，深色背景以淺色邊線保留陰線和影線的輪廓。 */
  FX.candleChart = function (host, { height, ...seriesOptions } = {}) {
    const light = FX.theme() === "light";
    const edge = light ? "#000000" : "#d9dadd";
    const grid = light ? "#d9dce1" : "#404147";
    const options = FX.chartTheme();
    if (height) options.height = height;
    options.timeScale.barSpacing = CANDLE_SPACING;
    options.grid = { vertLines: { color: grid, style: 1 }, horzLines: { color: grid, style: 1 } };
    const chart = LightweightCharts.createChart(host, options);
    const candles = chart.addCandlestickSeries({
      upColor: "#ffffff", downColor: "#000000", borderVisible: true,
      borderUpColor: edge, borderDownColor: edge, wickUpColor: edge, wickDownColor: edge,
      priceLineColor: light ? "#65686e" : "#a5a7af", ...seriesOptions,
    });
    return { chart, candles };
  };
  /** 來源標記固定在底部，獨立於價格和點差的比例尺。 */
  FX.barFlags = function (chart, color) {
    const flags = chart.addHistogramSeries({
      priceScaleId: "source-flags", color, lastValueVisible: false, priceLineVisible: false,
    });
    chart.priceScale("source-flags").applyOptions({ scaleMargins: { top: 0.98, bottom: 0 } });
    return (bars) => flags.setData(bars.map(({ time }) => ({ time, value: 1 })));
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
      { key: "regime", href: "#/regime", label: "市況標記", icon: "data" },
      { key: "selector", href: "#/selector", label: "策略排序", icon: "screen" }] },
    { group: "執行", items: [{ key: "runs", href: "#/runs", label: "回測列表", icon: "runs" },
      { key: "shadow", href: "#/shadow", label: "影子運行", icon: "mark" },
      { key: "real", href: "#/real", label: "真倉", icon: "live" }] },
    { group: "系統", items: [{ key: "core", href: "#/core", label: "系統核心", icon: "core" },
      { key: "risk", href: "#/risk", label: "帳戶風控", icon: "system" },
      { key: "system", href: "#/system", label: "系統", icon: "system" }] },
  ];
  const navEls = {};
  function buildSide() {
    const side = document.getElementById("side");
    if (!side) return;
    FX.clear(side);
    side.appendChild(FX.h("a.side-brand", { href: "#/", title: "後台控制台", onclick: () => closeSide(true) },
      FX.h("span.brand-mark", null, FX.icon("brand", 17)),
      FX.h("span.brand-text", null, FX.h("b", null, "外匯交易系統"), FX.h("span", null, "後台控制台"))));
    side.appendChild(FX.h("button.icon-btn.side-drawer-close", { type: "button", title: "收起側欄", "aria-label": "收起側欄", onclick: () => closeSide(true) }, FX.icon("close")));
    const nav = FX.h("nav");
    nav.setAttribute("aria-label", "主導航");
    for (const g of NAV) {
      if (g.group) nav.appendChild(FX.h("div.nav-group", null, g.group));
      for (const it of g.items) {
        const count = FX.h("span.nav-count", { hidden: true });
        const a = FX.h("a.nav-item", { href: it.href, title: it.label, "data-nav": it.key,
          onclick: () => closeSide(true) },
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
    // The generation list has no theme-bound charts. Keep its mounted form and
    // import rows intact so a theme change cannot discard in-progress input.
    if (current?.preserveOnThemeChange) return;
    FX.route();                                 // 圖表的配色在創建時定，重畫當前頁
  };
  function syncSideState() {
    const d = document.documentElement;
    const side = document.getElementById("side");
    const button = document.getElementById("side-toggle");
    const mobile = window.matchMedia("(max-width: 640px)").matches;
    const compact = window.matchMedia("(max-width: 1000px)").matches;
    const open = compact ? d.hasAttribute("data-side-open") : d.getAttribute("data-side") !== "rail";
    if (side) {
      side.inert = mobile && !open;
      side.setAttribute("aria-hidden", String(mobile && !open));
    }
    if (button) {
      button.setAttribute("aria-controls", "side");
      button.setAttribute("aria-expanded", String(open));
      button.setAttribute("aria-label", open ? "收起側欄" : "展開側欄");
      button.title = open ? "收起側欄" : "展開側欄";
    }
  }
  function closeSide(restoreFocus = false) {
    const d = document.documentElement;
    const wasOpen = d.hasAttribute("data-side-open");
    if (!wasOpen) return;
    d.removeAttribute("data-side-open");
    syncSideState();
    if (restoreFocus) document.getElementById("side-toggle")?.focus({ preventScroll: true });
  }
  function toggleSide() {
    const d = document.documentElement;
    if (window.matchMedia("(max-width: 1000px)").matches) {
      if (d.hasAttribute("data-side-open")) d.removeAttribute("data-side-open"); else d.setAttribute("data-side-open", "");
      syncSideState();
      if (d.hasAttribute("data-side-open")) setTimeout(() => {
        if (d.hasAttribute("data-side-open")) document.querySelector("#side .nav-item")?.focus({ preventScroll: true });
      }, 220);
      return;
    }
    const rail = d.getAttribute("data-side") !== "rail";
    if (rail) d.setAttribute("data-side", "rail"); else d.removeAttribute("data-side");
    try { localStorage.setItem(SIDE_KEY, rail ? "rail" : "full"); } catch (e) { /* 無痕模式 */ }
    syncSideState();
  }
  function closeSideOnEscape(e) {
    const d = document.documentElement;
    if (e.defaultPrevented || !window.matchMedia("(max-width: 1000px)").matches || !d.hasAttribute("data-side-open")) return;
    if (e.key === "Escape") {
      if (document.querySelector("dialog[open]") || document.fullscreenElement || document.webkitFullscreenElement ||
          document.querySelector(".core-hud.pseudo-fs")) return;
      closeSide(true);
      return;
    }
    if (e.key !== "Tab") return;
    const side = document.getElementById("side");
    const focusable = Array.from(side?.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])') || [])
      .filter((el) => !el.hidden && el.getClientRects().length);
    if (!focusable.length) return;
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (!side.contains(document.activeElement)) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus({ preventScroll: true });
    } else if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus({ preventScroll: true });
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus({ preventScroll: true });
    }
  }

  /** 頁面標題：頂欄與瀏覽器分頁一起改。crumb 是上一級（可空）。 */
  FX.setTitle = function (title, crumb) {
    const el = document.getElementById("top-title");
    if (el) FX.clear(el).append(...(crumb ? [FX.h("span.crumb", null, crumb)] : []), FX.h("b", { title }, title));
    document.title = title + (crumb ? " · " + crumb : "") + " · 後台控制台";
  };

  // 頂欄狀態燈：生成與篩選隊列、質量統計。輪詢 /api/status。
  let statusPoll = null;
  FX.status = null;
  function lamp(level, label, n, href, title) {
    const short = label.startsWith("MT4") ? "MT4" : label.startsWith("生成") ? "生成" :
      label.startsWith("篩選") ? "篩選" : label === "統計中" ? "數據" : label === "連不上平台" ? "平台" : label.slice(0, 2);
    return FX.h("a.lamp-chip", { href, title, "aria-label": title || label },
      FX.dot(level), n !== null && n !== undefined ? FX.h("span.n", null, String(n)) : null,
      FX.h("span.lbl", { "data-short": short }, label));
  }
  async function readStatus(signal) {
    if (FX.isEditing()) return 3000;
    try {
      const s = await FX.get("/api/status", { signal });
      if (signal.aborted) return;
      // A page refreshed during an active batch can still be served by the previous backend.
      const bridge = s.bridge;
      if (bridge && bridge.running && bridge.sources?.some((source) => !source.session_status)) {
        try {
          const live = await FX.get("/api/live", { signal });
          if (live.sources.length && live.sources.every((source) =>
            source.symbols.length && source.symbols.every((symbol) => symbol.market_open === false))) {
            bridge.level = "closed";
          }
        } catch (_) { /* Keep the connection status if live details are unavailable. */ }
      }
      if (signal.aborted) return;
      FX.status = s;
      const box = document.getElementById("lamps");
      const g = s.gen || {};
      const kids = [];
      if (g.enabled) {
        if (g.generation_service?.available === false) {
          kids.push(lamp("warn", "生成待連線", null, "#/gen", FX.generationProblem(g)));
        } else {
          if (g.paused) kids.push(lamp("fault", "生成暫停", null, "#/gen", "生成隊列已暫停：" + (g.pause_reason || "額度用盡")));
          if (g.running) kids.push(lamp("run", "生成中", g.running, "#/gen", `${g.running} 條生成任務在運行` + (g.queued ? `，${g.queued} 條排隊` : "")));
          else if (g.queued) kids.push(lamp("idle", "生成排隊", g.queued, "#/gen", `${g.queued} 條生成任務排隊`));
          if (g.awaiting) kids.push(lamp("warn", "等裁定", g.awaiting, "#/gen", `${g.awaiting} 個策略等你裁定（${g.awaiting_questions} 題）`));
          if (!g.paused && !g.running && !g.queued && !g.awaiting) kids.push(lamp("ok", "生成空閒", null, "#/gen", "沒有生成任務在跑"));
        }
        FX.navCount("gen", (g.awaiting || 0) + (g.needs_you || 0), g.paused ? "fault" : "warn",
          "需要你處理的策略數，包含等裁定、需核對中斷產物、抽查不符、實現受阻、引擎做不到及可凍結的項目");
      }
      if (s.research_service?.available === false) {
        kids.push(lamp("warn", "研究待連線", null, "#/system", s.research_service.detail));
        FX.navCount("screen", 0, "warn");
      }
      const sc = s.screen;
      const screenActive = (sc?.running || 0) + (sc?.queued || 0);
      if (sc) {
        const chip = lamp(sc.running ? "run" : sc.queued ? "warn" : "idle",
          sc.running ? "篩選中" : sc.queued ? "篩選排隊" : "篩選任務",
          screenActive || null, "#/screen?view=tasks",
          `篩選任務：${sc.running || 0} 項執行中，${sc.queued || 0} 項排隊。此捷徑只定位到清單，不會提交任務或執行 CLI 的 --tune-only／--rerun，也不會消耗保留段或正式資料。`);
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
        const off = (b.sources || []).filter((x) => x.state !== "online").map((x) => `${FX.sourceLabel(x)}：${x.state_label}`);
        const L = {
          off: ["idle", "接收端未啟動", "MT4 接收端沒在運行（python -m fx bridge 啟動）；沒有實時數據流時這是正常狀態"],
          wait: ["idle", "等 EA", "接收端運行中，還沒有 EA 連上"],
          closed: ["idle", "市場休市", off.join("\n") || "已登記品種均在休市時段"],
          ok: ["ok", "MT4 已連上", (b.sources || []).map((x) => FX.sourceLabel(x)).join("、") + " 的行情連線正常"],
          warn: ["warn", "MT4 行情異常", off.join("\n") || "交易時段未收到預期行情"],
        }[b.level] || ["idle", "接收端", ""];
        kids.unshift(lamp(L[0], L[1], null, "#/live", L[2]));
        FX.navCount("live", b.level === "warn" ? 1 : 0, "fault");
      }
      if (box) FX.clear(box).append(...kids);
      document.dispatchEvent(new CustomEvent("fx-status", { detail: s }));
      return screenActive || g.running || g.queued || (s.quality && s.quality.state === "running") ? 5000 : 20000;
    } catch (_) {
      if (signal.aborted) return;
      const box = document.getElementById("lamps");
      if (box) FX.clear(box).appendChild(lamp("fault", "連不上平台", null, location.hash || "#/", "讀不到平台狀態：平台可能已停止"));
      return 10000;
    }
  }
  FX.refreshStatus = function () {
    if (FX.inWorkbench()) return Promise.resolve();   // 內嵌表單不重複輪詢頂欄狀態（外層系統核心已在輪詢）
    if (!statusPoll) statusPoll = FX.visiblePoll(readStatus);
    return statusPoll.refresh();
  };

  // ── 路由 ────────────────────────────────────────────
  // 網址：#/ 總覽；#/runs 回測列表；#/run/<編號>；#/compare/<編號,…>；#/strategies[/<代號>]；
  // #/screen[/<代號>]；#/gen[/<代號>]；#/data；#/system。舊的 #/list 重定向到 #/runs。
  FX.views = {};
  let current = null;
  const NAV_OF = { "": "overview", runs: "runs", run: "runs", compare: "runs", list: "runs", strategies: "strategies",
    screen: "screen", regime: "regime", selector: "selector", gen: "gen", inbox: "inbox", shadow: "shadow", data: "data", live: "live", system: "system", core: "core", risk: "risk", real: "real" };
  FX.route = function () {
    const hash = location.hash.replace(/^#/, "") || "/";
    const [path, qs] = hash.split("?");
    const q = new URLSearchParams(qs || "");
    const seg = path.split("/").filter(Boolean).map((x) => { try { return decodeURIComponent(x); } catch (e) { return x; } });
    if (seg[0] === "list") { location.replace("#/runs"); return; }
    const main = document.getElementById("main");
    if (current) { try { if (typeof current === "function") current(); else if (current.destroy) current.destroy(); } catch (e) { /* 忽略 */ } }
    current = null;
    FX.clear(main);
    const key = NAV_OF[seg[0] || ""];
    for (const [k, e] of Object.entries(navEls)) {
      const active = k === key;
      e.a.classList.toggle("active", active);
      if (active) e.a.setAttribute("aria-current", "page"); else e.a.removeAttribute("aria-current");
    }
    let v;
    try {
      if (!seg.length) v = FX.views.overview(main);
      else if (seg[0] === "runs") v = FX.views.list(main, q);
      else if (seg[0] === "run" && seg[1]) v = FX.views.run(main, seg[1], q);
      else if (seg[0] === "screen") v = seg[1] ? FX.views.screen(main, seg[1], q) : FX.views.screenList(main, q);
      else if (seg[0] === "regime") v = FX.views.regime(main);
      else if (seg[0] === "selector") v = FX.views.selector(main);
      else if (seg[0] === "gen") v = seg[1] ? FX.views.gen(main, seg[1]) : FX.views.genList(main);
      else if (seg[0] === "inbox") v = FX.views.inbox(main);
      else if (seg[0] === "shadow") v = FX.views.shadow(main, seg[1]);
      else if (seg[0] === "compare") v = FX.views.compare(main, (seg[1] || "").split(",").filter(Boolean));
      else if (seg[0] === "strategies") v = seg[1] ? FX.views.strategy(main, seg[1]) : FX.views.strategies(main, q);
      else if (seg[0] === "data") v = FX.views.data(main);
      else if (seg[0] === "live") v = FX.views.live(main);
      else if (seg[0] === "core") v = FX.views.core(main);
      else if (seg[0] === "system") v = FX.views.system(main);
      else if (seg[0] === "risk") v = FX.views.risk(main, q);
      else if (seg[0] === "real") v = FX.views.real(main, q);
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
    document.addEventListener("keydown", closeSideOnEscape);
    syncSideState();
    window.matchMedia("(max-width: 1000px)").addEventListener?.("change", () => {
      document.documentElement.removeAttribute("data-side-open");
      syncSideState();
    });
    window.matchMedia("(max-width: 640px)").addEventListener?.("change", syncSideState);
    const tt = document.getElementById("theme-toggle");
    if (tt) tt.addEventListener("click", () => FX.setTheme(FX.theme() === "light" ? "dark" : "light"));
    themeIcon();
    const sel = document.getElementById("tz");
    sel.value = FX.tz;
    sel.addEventListener("change", () => FX.setTz(sel.value));
    const content = document.querySelector(".content");
    content?.addEventListener("click", (e) => {
      if (e.target === content) closeSide(true);
    });
    document.getElementById("main")?.addEventListener("click", () => closeSide(true));
    window.addEventListener("hashchange", FX.route);
    FX.route();
    FX.refreshStatus();
  });
})();
