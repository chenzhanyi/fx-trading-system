/* 系統頁：版本與代碼（只讀本地 git）、服務信息、設置一覽（隱去像憑據的值）、保留段與驗證段使用記錄、引擎統一行為。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const section = (title, ...kids) => h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, title), ...kids);
  // 一鍵連線測試：本機 Tailscale、MT4 接收端、兩台工作站 SSH、OANDA／CFTC／GitHub；結果留在頁面直到下次測試
  let lastConnectivity = null;
  const batchActionsInFlight = new Set();
  const batchControlNotices = new Map();
  const pendingBatchReceipts = new Map();
  const dismissedBatchReceipts = new Set();
  const batchRefreshRequired = new Set();
  let batchControlGeneration = 0;
  async function submitBatchControl({ batchId, action, version, requestId, reload, confirmCancel = false, buttons = [] }) {
    const key = String(batchId);
    if (batchActionsInFlight.has(key) || batchRefreshRequired.has(key)) return;
    if (confirmCancel && !confirm(`取消 ${batchId}？目前正在執行的項目會先安全完成。`)) return;
    batchActionsInFlight.add(key);
    batchControlGeneration += 1;
    buttons.forEach((button) => { button.disabled = true; });
    try {
      const result = await FX.post(`/api/batches/${encodeURIComponent(batchId)}/${action}`, { version, request_id: requestId });
      const rec = result.receipt;
      if (rec?.retry_eligible && rec.pending_steps?.length) {
        if (!dismissedBatchReceipts.has(rec.request_id)) pendingBatchReceipts.set(rec.request_id,
          { batchId, action, version, message: result.message || "批次控制仍有步驟待完成。", receipt: rec });
      } else {
        if (requestId && pendingBatchReceipts.delete(requestId)) dismissedBatchReceipts.add(requestId);
        batchControlNotices.set(key, { batchId, message: result.message || "控制請求已完成。", receipt: null });
      }
    } catch (e) {
      const rec = e.body?.receipt;
      if (rec?.retry_eligible && rec.pending_steps?.length) {
        if (!dismissedBatchReceipts.has(rec.request_id)) pendingBatchReceipts.set(rec.request_id,
          { batchId, action, version, message: e.body?.message || e.message, receipt: rec });
      } else {
        const pending = pendingBatchReceipts.get(requestId);
        if (pending && !dismissedBatchReceipts.has(requestId)) pending.message = e.body?.message || e.message;
        batchControlNotices.set(key, { batchId, action, version, message: e.body?.message || e.message, receipt: null });
      }
    } finally {
      batchActionsInFlight.delete(key); batchControlGeneration += 1; batchRefreshRequired.add(key); await reload();
    }
  }
  const connectivitySection = () => {
    const out = h("div");
    const render = (r) => {
      if (!r) { FX.fill(out, h("p.small.muted", null, "還沒測試。按「測試全部連線」約需 5–20 秒。")); return; }
      FX.fill(out,
        h("p.small", { class: r.ok ? "pos" : "neg" }, `${r.ok ? "全部連得上" : "有連不上的項目"} · 測於 ${FX.fmtTime(r.checked_at)} · 共 ${FX.num(r.elapsed_ms / 1000, 1)} 秒`),
        h("div.table-wrap", null, h("table.grid", null,
          h("thead", null, h("tr", null, ["類別", "項目", "結果", "耗時", "說明"].map((x) => h("th", null, x)))),
          h("tbody", null, r.results.map((x) => h("tr", null, h("td.muted", null, x.group), h("td", null, x.name),
            h("td", null, h(`span.badge.${x.ok === null ? "idle" : x.ok ? "ok" : "fault"}`, null, x.ok === null ? "未啟用" : x.ok ? "連得上" : "連不上")),
            h("td.num.mono", null, x.ms === null ? "—" : `${FX.num(x.ms, 0)} 毫秒`), h("td.small", null, x.detail)))))));
    };
    const btn = h("button.btn", { type: "button", onclick: async () => {
      btn.disabled = true; btn.textContent = "測試中…";
      try { lastConnectivity = await FX.post("/api/operations/connectivity", {}); render(lastConnectivity); }
      catch (e) { FX.fill(out, FX.errorBox("連線測試失敗：" + e.message)); }
      finally { btn.disabled = false; btn.textContent = "測試全部連線"; }
    } }, "測試全部連線");
    render(lastConnectivity);
    // 其他頁的「測試連線」入口：帶旗標跳過來時自動開跑並捲到這裡
    let auto = false;
    try { auto = sessionStorage.getItem("fx.system.connectivity") === "run"; sessionStorage.removeItem("fx.system.connectivity"); } catch (_) { /* 忽略 */ }
    if (auto) setTimeout(() => { btn.scrollIntoView({ block: "center" }); btn.click(); }, 0);
    return section("連線測試", h("p.small.muted", { style: { marginTop: 0 } },
      "逐項檢查本機 Tailscale、MT4 接收端、家裡與辦公室工作站（SSH＋工作程式）、OANDA、CFTC 與 GitHub。只做連線握手，不送任何密鑰。"),
      h("div.operation-actions", null, btn), out);
  };
  const kv = (pairs) => h("dl.kv", null, pairs.filter(Boolean).flatMap(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
  // 目前生效的篩選規則（控制台計劃 P0-5）：數值由後端從 config/screen_v2.yaml 讀出，前端不寫死
  const rulesView = (r) => {
    if (!r) return h("p.small.muted", null, "讀不到篩選規則。");
    if (r.error) return h("p.small.neg", null, "篩選規則讀取失敗：" + r.error);
    return h("div", null,
      h("p.small", null, h("span.badge" + (r.active ? ".ok" : ".warn"), null, r.active ? "兩輪制生效中" : "兩輪制未啟用（走舊版）"),
        " ", h("span.muted", { title: "規則指紋 " + r.config_sha256 }, "版本 " + r.ruleset_id),
        r.activated_at_utc ? h("span.muted", null, "，" + FX.fmtTime(r.activated_at_utc) + " 起") : null),
      kv(r.items.map(([k, v]) => [k, h("span", null, v)])));
  };
  const SEG = { tune: "調參段", validate: "驗證段", holdout: "保留段" };

  function valueText(v) {
    if (v === null || v === undefined) return h("span.muted", null, "（空）");
    if (typeof v === "boolean") return h("span.mono", null, v ? "是" : "否");
    if (typeof v === "number") return h("span.mono", null, String(v));
    if (Array.isArray(v) && v.every((x) => x === null || typeof x !== "object")) return h("span.mono", null, "[" + v.map((x) => (x === null ? "空" : String(x))).join(", ") + "]");
    if (typeof v === "string") return h("span.mono", null, v);
    return null;
  }
  function tree(obj, depth) {
    return h("dl.kv", { style: depth ? { marginLeft: "4px", paddingLeft: "10px", borderLeft: "1px solid var(--line)" } : null },
      Object.entries(obj).flatMap(([k, v]) => {
        const simple = valueText(v);
        if (simple) return [h("dt.mono", null, k), h("dd", null, simple)];
        if (Array.isArray(v)) return [h("dt.mono", null, k), h("dd", null, v.map((x, i) => typeof x === "object" && x ? tree(x, depth + 1) : h("div", null, valueText(x))))];
        return [h("dt.mono", null, k), h("dd", null, tree(v, depth + 1))];
      }));
  }

  function usageTable(u, cols) {
    if (!u.exists) return h("p.muted", null, `${u.file} 不存在。`);
    if (!u.rows.length) return h("p.muted", null, `${u.file}：從未動用。`);
    return FX.sortableTable(cols, u.rows.map((r, i) => ({ i: i + 1, ...r })), { sortKey: "i", asc: false, tableClass: "small" });
  }

  // 時間一律顯示新加坡（介面所選時區）時間＋多久以前，UTC 原值放 tooltip（控制台計劃 P2-2）
  function when(v, prefix = "") {
    if (!v) return null;
    const ms = Date.parse(v);
    if (!Number.isFinite(ms)) return h("span", null, prefix + String(v));
    return h("span", { title: "UTC " + String(v) }, `${prefix}${FX.fmtTime(v)}（${FX.ago(v)}）`);
  }
  function textOr(v, empty = "—") {
    if (v === null || v === undefined || v === "") return empty;
    if (typeof v === "boolean") return v ? "是" : "否";
    if (typeof v === "object") return JSON.stringify(v);
    return String(v);
  }

  function stateLabel(value) {
    const labels = {
      ok: "正常", ready: "正常", healthy: "正常", fresh: "正常", current: "正常", idle: "閒置", disabled: "未啟用",
      not_overdue: "未逾期", not_due: "尚未到期", running: "執行中",
      active: "執行中", queued: "排隊中", waiting: "等待中", paused: "已暫停",
      completed: "已完成", done: "已完成", success: "成功", succeeded: "成功",
      partial: "部分完成", overdue: "已逾期", closed: "已關閉", failed: "失敗",
      error: "錯誤", cancelled: "已取消", cancelling: "取消中",
      halted: "已停止待處理", unknown: "未知", recovered: "已恢復",
      armed: "上次作業未正常停止", clean: "正常停止", not_started: "未執行",
      checked: "已檢查", owned_elsewhere: "由其他工作持有",
      second_round_tracking: "第二輪追蹤中", not_applicable: "不適用",
      complete: "已完成", tracking: "追蹤中", waiting_for_admission: "等待作業恢復",
      source_empty: "來源暫無報價", empty: "來源暫無報價", unmanaged_process: "未受管程序"
    };
    return labels[String(value || "unknown")] || textOr(value, "未知");
  }

  function operationCard(title, state, detail, stamp) {
    const tone = /error|fault|failed|unmanaged|blocked|overdue|stale|錯|失敗|逾期/i.test(String(state || "")) ? "fault" :
      /partial|running|active|busy|warning|paused|waiting|quiesced|等待|執行|暫停|部分/i.test(String(state || "")) ? "warn" : "ok";
    return h("div.operation-card", null,
      h("div.operation-card-head", null, h("b", null, title), h(`span.badge.${tone}`, null, stateLabel(state))),
      detail ? h("div.small.muted", null, detail) : null,
      stamp ? h("div.small.mono.muted", null, stamp) : null);
  }

  function serviceRows(operations) {
    const rows = operations.services || operations.service_status || [];
    return Array.isArray(rows) ? rows : Object.entries(rows).map(([id, row]) => ({ id, ...(row || {}) }));
  }

  function batchRows(operations) {
    const b = operations.batches || {};
    return Array.isArray(b) ? b : (b.batches || []);
  }

  function batchStepLabel(step) {
    return ({ control_marker: "批次旗標", native_pause: "暫停原生計劃",
      native_resume: "續跑原生計劃", native_cancel: "取消原生計劃", save_generation: "保存控制世代" })[String(step)] || String(step);
  }

  function batchReceiptArea(reload) {
    const pending = [...pendingBatchReceipts.entries()];
    if (!pending.length) return null;
    return section("批次控制回報", ...pending.map(([requestId, item]) => {
      const receipt = item.receipt || {};
      const retryButton = h("button.btn.ghost", { type: "button", onclick: async () => {
        const current = pendingBatchReceipts.get(requestId);
        if (current !== item || current.receipt?.retry_eligible !== true ||
            !current.receipt.pending_steps?.length || batchRefreshRequired.has(String(current.batchId))) return;
        await submitBatchControl({ batchId: item.batchId, action: item.action, version: item.version,
          requestId, reload, buttons: [retryButton] });
      } }, "續做未完成步驟");
      return h("div.operation-card", { "data-request-id": requestId, role: "alert" },
        h("div.operation-card-head", null, h("b", null, item.batchId || "批次控制"),
          h("button.btn.ghost", { type: "button", onclick: () => { pendingBatchReceipts.delete(requestId); dismissedBatchReceipts.add(requestId); reload(); } }, "關閉")),
        h("div.small.warn", null, `${item.message}；已完成：${(receipt.completed_steps || []).map(batchStepLabel).join("、") || "無"}；失敗步驟：${receipt.failed_step ? batchStepLabel(receipt.failed_step) : "—"}；待處理：${(receipt.pending_steps || []).map(batchStepLabel).join("、") || "無"}`),
        retryButton);
    }));
  }

  function renderOperations(box, operations, reload, authoritativeRefresh) {
    FX.clear(box);
    const services = serviceRows(operations);
    const pull = operations.pull || {};
    const cot = operations.cot_report || operations.cot || {};
    const recovery = operations.recovery || {};
    const release = cot.latest_verified_release || {};
    const poll = cot.poll || {};
    const scheduleAlert = cot.schedule?.alert || {};
    const stepRows = Array.isArray(pull.steps) ? pull.steps : Object.entries(pull.steps || {}).map(([id, row]) => ({ id, ...(row || {}) }));
    const steps = Object.fromEntries(stepRows.map((row) => [row.id, row]));
    const warnings = [...(operations.warnings || []), ...(cot.warnings || []), ...(pull.warnings || [])];
    for (const row of services) {
      if (row.unmanaged_process) {
        const process = row.unmanaged_process;
        warnings.unshift(`${row.name || row.label || row.id}：發現未受管程序${process.pid ? ` PID ${process.pid}` : ""}${process.command ? `（${process.command}）` : ""}`);
      }
    }
    if (scheduleAlert.state && !["ok", "current", "idle", "disabled", "not_overdue", "not_due"].includes(scheduleAlert.state)) {
      warnings.push(`48 小時排程${scheduleAlert.state === "overdue" ? "已逾期" : "需確認"}：${stateLabel(scheduleAlert.state)}${scheduleAlert.action ? ` — ${scheduleAlert.action}` : scheduleAlert.message ? ` — ${scheduleAlert.message}` : ""}`);
    }
    const batchList = batchRows(operations);
    const pullButton = h("button.btn", { type: "button", onclick: async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try { await FX.post("/api/operations/pull", {}); await reload(); }
      catch (e) { alert(e.message); }
      finally { button.disabled = false; }
    } }, pull.state === "running" ? "補齊進行中" : "執行補齊");
    const pullPanel = section("資料補齊", h("p.small.muted", { style: { marginTop: 0 } },
      "依序處理 FXCM Demo02、Real03、COT 更新、COT 回家同步與 OANDA 歷史庫；每步顯示實際結果。"), pullButton,
      h("div.operation-grid", null, ["fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync", "oanda_history"].map((key) => {
        const step = steps[key] || {};
        const judged = (operations.pull_judged || {})[key];   // 與菜單欄同一判讀
        return operationCard(({ fxcm_demo02: "FXCM Demo02", fxcm_real03: "FXCM Real03", cot_poll: "COT 更新", home_sync: "COT 回家同步", oanda_history: "OANDA 歷史庫" })[key],
          judged ? judged.outcome : (step.state || "not_started"),
          judged ? (judged.detail || "") : (step.error_summary || step.error || step.message || step.result_summary || ""),
          when(step.finished_at_utc || step.finished_at || step.updated_at, "完成於 "));
      })));

    const servicePanel = section("七項受控服務", services.length ? h("div.operation-grid", null, services.map((row) =>
      operationCard(row.name || row.label || row.id, row.unmanaged_process ? "unmanaged_process" : (row.state || row.health),
        [row.error_summary || row.detail || row.last_error,
         row.unmanaged_process ? `未受管程序 PID ${row.unmanaged_process.pid || "未知"}` : null].filter(Boolean).join("；"),
          row.last_success_utc ? when(row.last_success_utc, "最近成功 ") : (row.pid ? `PID ${row.pid}` : when(row.updated_at))))) :
      h("p.muted", null, "服務狀態尚未提供。"));

    const warningNode = warnings.length
      ? h("div", null, h("b", null, "需要留意"),
          h("ul.small", null, warnings.map((w) => h("li", null,
            typeof w === "string" ? w : textOr(w.message || w.detail || w)))))
      : h("p.muted", null, "沒有已回報的 COT 警示。");
    const releasePrecision = String(release.release_time_status || "");
    const releaseTiming = /date.only|date_only|estimated|unknown|unverified/i.test(releasePrecision)
      ? `日內時刻未核實${release.estimated_session_open_utc ? `；保守可用邊界 ${release.estimated_session_open_utc}` : ""}`
      : textOr(release.release_time_status);
    const cotPanel = section("COT 持倉資料", h("div.grid-2", null,
      kv([["持倉日", textOr(release.report_date)], ["官方發布日期／時刻（紐約時間）", textOr(release.updated_local_date)],
          ["發布時間精度", releaseTiming], ["實際收件時間", when(release.receipt_time_utc) || "—"],
          ["48 小時排程", stateLabel(scheduleAlert.state)], ["最近輪詢狀態", stateLabel(poll.state)],
          ["最近輪詢嘗試", when(poll.last_attempt_utc || cot.updated_at_utc || cot.updated_at || cot.checked_at) || "—"],
          ["最近成功輪詢", when(poll.last_success_utc) || "—"]]),
      warningNode));

    const batchPanel = section("批次計畫", batchList.length ? h("div.operation-grid", null, batchList.map((batch) => {
      const actions = [];
      const key = String(batch.id);
      const available = Array.isArray(batch.available_actions) ? batch.available_actions : [];
      const refreshRequired = batchRefreshRequired.has(key);
      const controlsAvailable = !!batch.version && batch.control?.available !== false && batch.stale !== true && !refreshRequired;
      const latestReceipt = batch.control_receipt || null;
      const actionNotice = batchControlNotices.get(key);
      if (batch.stale === true || (authoritativeRefresh && latestReceipt?.request_id)) {
        for (const [requestId, item] of pendingBatchReceipts) {
          if (String(item.batchId) === key &&
              (batch.stale === true || requestId !== latestReceipt.request_id)) {
            pendingBatchReceipts.delete(requestId);
          }
        }
      }
      if (batch.stale !== true && latestReceipt?.request_id && pendingBatchReceipts.has(latestReceipt.request_id) &&
          (latestReceipt.state === "complete" || latestReceipt.retry_eligible !== true || !latestReceipt.pending_steps?.length)) {
        pendingBatchReceipts.delete(latestReceipt.request_id);
        if (latestReceipt.state === "complete") dismissedBatchReceipts.add(latestReceipt.request_id);
      }
      const receiptMatches = latestReceipt?.batch_id === batch.id && latestReceipt?.round === batch.round;
      const hasPendingSteps = latestReceipt?.retry_eligible === true && latestReceipt.pending_steps?.length > 0;
      const canRestoreReceipt = batch.stale !== true && latestReceipt?.state !== "complete" && receiptMatches && hasPendingSteps && latestReceipt.request_id &&
        latestReceipt.requested_version && latestReceipt.action &&
        !pendingBatchReceipts.has(latestReceipt.request_id) &&
        !dismissedBatchReceipts.has(latestReceipt.request_id);
      if (canRestoreReceipt) {
        pendingBatchReceipts.set(latestReceipt.request_id, {
          batchId: batch.id, action: latestReceipt.action, version: latestReceipt.requested_version,
          message: latestReceipt.error || "批次控制仍有步驟待完成。", receipt: latestReceipt
        });
      }
      const independentReceipt = latestReceipt?.request_id &&
        (pendingBatchReceipts.has(latestReceipt.request_id) || dismissedBatchReceipts.has(latestReceipt.request_id));
      const notice = batch.stale
        ? (actionNotice ? { message: actionNotice.message, receipt: null } : null)
        : latestReceipt?.state === "complete"
          ? { message: `此收條已完成，無需續做。${actionNotice?.message ? `；${actionNotice.message}` : ""}`, receipt: latestReceipt }
          : latestReceipt?.retry_eligible === false
            ? { message: `此收條目前不可續做，請刷新狀態後重新選擇操作。${actionNotice?.message ? `；${actionNotice.message}` : ""}`, receipt: latestReceipt }
          : actionNotice || (!independentReceipt && latestReceipt
            ? { message: latestReceipt.error || (["pending", "partial"].includes(latestReceipt.state) ? "批次控制仍有步驟待完成。" : "最近一次批次控制收條"), receipt: latestReceipt }
            : null);
      function act(action) {
        if (batchActionsInFlight.has(key) || batchRefreshRequired.has(key)) return;
        batchControlNotices.delete(key);
        return submitBatchControl({ batchId: batch.id, action, version: batch.version,
          requestId: crypto.randomUUID(), reload, confirmCancel: action === "cancel", buttons: actions });
      }
      if (controlsAvailable) for (const action of available) {
        const title = { pause: "暫停", resume: "續跑", cancel: "取消" }[action] || action;
        actions.push(h(`button.btn.${action === "cancel" ? "danger" : "ghost"}`, { type: "button", disabled: batchActionsInFlight.has(key), onclick: () => act(action) }, title));
      }
      const progress = `${batch.completed ?? batch.counts?.completed ?? 0} / ${batch.total ?? batch.counts?.total ?? 0}`;
      const secondRound = batch.second_round || {};
      const progressText = secondRound.eligible
        ? `首輪 ${progress} · 第二輪已追蹤 ${secondRound.tracked || 0}/${secondRound.eligible}`
        : `${batch.phase_label || batch.phase || batch.round || "批次"} · ${progress}`;
      return h("article.operation-batch", null,
        h("div.operation-card-head", null, h("b", null, batch.short_name || batch.id), h("span.badge", null, stateLabel(batch.state))),
        h("div.small.muted", null, `${progressText} · 更新 ${batch.updated_at ? FX.fmtTime(batch.updated_at) : "—"}`),
        batch.state === "paused" ? h("div.small.warn", null, "暫停原因：" + (batch.pause_reason_label || "原因未記錄")) : null,
        batch.stale ? h("div.small.badge.fault", null, batch.control_reason || "批次資料已過期，請刷新後重新選擇操作。") : null,
        refreshRequired ? h("div.small.badge.fault", null, "操作後尚未取得新狀態；重新整理成功前已停用控制。") : null,
        batch.control_reason && !available.length && !batch.stale && !refreshRequired ? h("div.small.muted", null, batch.control_reason) : null,
        notice ? h("div.small.warn", { role: "status" }, `${notice.message}${notice.receipt ? `；已完成：${(notice.receipt.completed_steps || []).map(batchStepLabel).join("、") || "無"}；失敗步驟：${notice.receipt.failed_step ? batchStepLabel(notice.receipt.failed_step) : "—"}；待處理：${(notice.receipt.pending_steps || []).map(batchStepLabel).join("、") || "無"}` : ""}`) : null,
        batch.error_summary ? h("div.small.badge.fault", null, batch.error_summary) : null,
        h("div.operation-actions", null, actions));
    })) : h("p.muted", null, "目前沒有已登記批次。"));

    const recoveryPanel = recovery.notice_needed
      ? section("上次工作階段需要確認", h("p.small", null, recovery.message || "上次登入後未確認完成全部停止。"),
          h("div.small.muted", { title: recovery.log_path ? `記錄檔：${recovery.log_path}` : "" },
            `發現於 ${recovery.recovered_at_utc ? FX.fmtTime(recovery.recovered_at_utc) : "—"}；上一次工作階段開始於 ${recovery.armed_at_utc ? FX.fmtTime(recovery.armed_at_utc) : "—"}。看過行情與服務都已恢復後，按「我已確認」關閉提示。`),
          h("div.operation-actions", null, h("button.btn", { type: "button", onclick: async (e) => {
            e.currentTarget.disabled = true;
            try { await FX.post("/api/operations/recovery/ack", {}); await reload(); } catch (err) { alert(err.message); e.currentTarget.disabled = false; }
          } }, "我已確認")))
      : null;
    const connectivityPanel = connectivitySection();
    box.append(...[recoveryPanel, connectivityPanel, servicePanel, cotPanel, pullPanel, batchReceiptArea(reload), batchPanel].filter(Boolean));
  }

  FX.views.system = function (main) {
    FX.setTitle("系統");
    const box = h("div"), operationsBox = h("div");
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "系統"),
      h("div.sub", null, "查看受控作業、批次與本機代碼版本；可手動要求行情補齊、控制批次或清除恢復提醒，設置值僅供檢視。"))), operationsBox, box);
    const stopProjection = FX.mountProjection(main, "system", null, "#/system");
    let opTimer = null, opDead = false;
    let lastOperations = null;
    let opRequestGeneration = 0;
    const loadOperations = async () => {
      if (opDead) return false;
      const actionGeneration = batchControlGeneration;
      const requestGeneration = ++opRequestGeneration;
      try {
        const operations = await FX.get("/api/operations");
        if (opDead || requestGeneration !== opRequestGeneration || actionGeneration !== batchControlGeneration) return false;
        lastOperations = operations;
        batchRefreshRequired.clear();
        renderOperations(operationsBox, operations, loadOperations, true);
        return true;
      } catch (e) {
        if (opDead || requestGeneration !== opRequestGeneration || actionGeneration !== batchControlGeneration) return false;
        if (lastOperations) renderOperations(operationsBox, lastOperations, loadOperations, false);
        else if (!operationsBox.firstChild) operationsBox.append(FX.errorBox(e.message, loadOperations));
        return false;
      }
      finally { clearTimeout(opTimer); if (!opDead) opTimer = setTimeout(loadOperations, 20000); }
    };
    loadOperations();
    FX.load(box, "/api/system", (s) => {
      const g = s.git, sv = s.service, st = s.settings || {};
      const gitBody = !g.available ? h("p.muted", null, "讀不到 git 信息（不是 git 倉庫或找不到 git）。") : h("div", null, kv([
        ["當前提交", h("span", null, h("b.mono", null, g.short), "　", g.subject)],
        ["提交時間", h("span.mono", null, FX.fmtTime(g.time, "sec"))],
        ["分支", h("span.mono", null, g.branch || "—")],
        ["與遠端", g.upstream ? (g.ahead || g.behind ? h("span", null, h("span.badge.warn", null, `領先 ${g.ahead}、落後 ${g.behind}`), h("span.muted.small", null, `　對比本地記錄的 ${g.upstream}（上次 fetch 時的狀態，沒有聯網查）`))
          : h("span", null, h("span.badge.ok", null, "一致"), h("span.muted.small", null, `　${g.upstream}（上次 fetch 時的狀態）`))) : h("span.muted", null, "沒有設上游")],
        ["未提交改動", g.dirty ? h("span", null, h("span.badge.warn", null, `${g.n_changed} 個文件`)) : h("span.badge.ok", null, "沒有")],
      ]), g.dirty ? h("details", { style: { marginTop: "8px" } }, h("summary.small.muted", { style: { cursor: "pointer" } }, "改動的文件"),
        h("ul.small.mono", { style: { margin: "6px 0 0", paddingLeft: "18px" } }, g.changed.map((c) => h("li", null, `${c.code} ${c.path}`))),
        g.n_changed > g.changed.length ? h("p.small.muted", null, `……只列前 ${g.changed.length} 個`) : null,
        h("p.small.muted", null, "策略生成流程每一步會自己提交 strategies/<代號>/；運行中的任務的文件出現在這裡是正常的。")) : null);

      const cl = sv.claude || {};
      const svc = kv([
        ["啟動時間", h("span.mono", null, FX.fmtTime(sv.started_at, "sec") + "（" + FX.ago(sv.started_at) + "）")],
        ["監聽地址", h("span.mono", null, sv.address || "—")],
        ["Python", h("span.mono", { title: sv.python_path }, sv.python)],
        ["系統", h("span.mono", null, sv.platform)],
        ["Claude Code", cl.found ? h("span.mono", { title: cl.path }, cl.version) : h("span", null, h("span.badge.fault", null, "找不到"), h("span.muted.small", null, `　設置裡是 ${cl.configured || "claude"}`))],
        ["沙盒", sv.sandbox ? h("span.badge.ok", null, "可用（macOS sandbox-exec）") : h("span", null, h("span.badge.fault", null, "不可用"), h("span.muted.small", null, "　策略生成會拒絕運行"))],
        ["進程號", h("span.mono", null, String(sv.pid))],
      ]);

      const segs = st.segments || {}, sc = st.screen || {}, gen = s.gen_effective || st.gen || {};
      const key = h("div.grid-2", null,
        h("div", null, h("h4", { style: { marginTop: 0 } }, "數據三段"), kv(Object.entries(segs).map(([k, [a, b]]) => [SEG[k] || k, h("span.mono", null, `${a} 至 ${b || "今"}`)]))),
        h("div", null, h("h4", { style: { marginTop: 0 } }, "篩選門檻"), rulesView(s.screen_rules),
          h("details", null, h("summary.small.muted", null, "舊版五道門（只用於重現舊記錄）"), kv([
            ["門 1 筆數至少", h("span.mono", null, String(sc.min_trades_tune ?? "—"))],
            ["門 3 成本檔", h("span", null, (sc.cost_stress || []).map((x) => x.name).join("；") || "—")],
            ["門 4 鄰域比例", h("span.mono", null, String(sc.neighbor_min_positive_ratio ?? "—"))],
            ["相關性上限", h("span.mono", null, String(sc.max_correlation ?? "—"))],
            ["固定手數", h("span.mono", null, String(sc.lots ?? "—"))],
          ]))),
        h("div", null, h("h4", null, "策略生成"), kv([
          ["工具", gen.provider === "codex" ? "Codex CLI" : "Claude Code CLI"],
          ["模型／力度", h("span.mono", null, `${gen.model || "CLI 預設"} / ${gen.effort || "—"}`)],
          ["同時運行", h("span.mono", null, String(gen.max_parallel ?? "—") + " 條")],
          ["每步時限", h("span.mono", null, String(gen.timeout_minutes ?? "—") + " 分鐘")],
          ["校驗區間", h("span.mono", null, `${(st.gen || {}).verify_start || "—"} 至 ${(st.gen || {}).verify_end || "—"}`)],
        ])),
        h("div", null, h("h4", null, "回測默認"), kv([
          ["初始資金", h("span.mono", null, String((st.backtest || {}).initial_balance ?? "—"))],
          ["成本", h("span", null, FX.COST[(st.backtest || {}).cost_model] || "—")],
          ["倉位", h("span", null, FX.SIZING[(st.backtest || {}).sizing] || "—")],
          ["缺口門檻", h("span.mono", null, String((st.quality || {}).gap_minutes ?? "—") + " 分鐘")],
        ])));

      const u = s.usage;
      box.append(
        h("div.grid-2", { style: { marginBottom: "16px" } }, h("section.panel", null, h("div.plate", null, "版本與代碼"), gitBody), h("section.panel", null, h("div.plate", null, "平台服務"), svc)),
        section("設置一覽", h("p.small.muted", { style: { marginTop: 0 } }, `來自 ${s.settings_file}；名字像密鑰、令牌、密碼的值已隱去，.env 不讀。`), key,
          h("details", { style: { marginTop: "12px" } }, h("summary.small", { style: { cursor: "pointer" } }, "全部設置"), h("div", { style: { marginTop: "8px", overflowX: "auto" } }, tree(st, 0)))),
        section(`保留段使用記錄 · ${u.holdout.count}`, h("p.small.muted", { style: { marginTop: 0 } }, "每次顯式動用保留段（命令行 --holdout）追加一行。保留段到最後才用一次。"),
          h("div.table-wrap", null, usageTable(u.holdout, [
            { key: "i", label: "#", num: true }, { key: "time", label: "時間", get: (r) => FX.toSec(r.time), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v, "sec")) },
            { key: "strategy", label: "策略" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
            { key: "start", label: "區間", fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)) }]))),
        section(`驗證段使用記錄 · ${u.validation.count}`, h("p.small.muted", { style: { marginTop: 0 } }, "篩選每動用一次驗證段（門 5）追加一行。"),
          h("div.table-wrap", null, usageTable(u.validation, [
            { key: "i", label: "#", num: true }, { key: "time", label: "時間", get: (r) => FX.toSec(r.time), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v, "sec")) },
            { key: "strategy", label: "策略" }, { key: "version", label: "版本" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期", optional: true },
            { key: "start", label: "區間", fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)), optional: true },
            { key: "result", label: "結果" }]))),
        section("引擎統一行為", h("p.small.muted", { style: { marginTop: 0 } }, "所有策略都一樣、規則單不用重寫的成交規則（來自規則單模板）。"),
          s.engine_rules ? h("details", null, h("summary.small", { style: { cursor: "pointer" } }, "展開全部 12 條成交規則"),
            h("div", { style: { marginTop: "8px" } }, FX.md(s.engine_rules))) : h("p.muted", null, "讀不到規則單模板。")),
      );
    });
    return () => { opDead = true; clearTimeout(opTimer); stopProjection(); };
  };
})();
