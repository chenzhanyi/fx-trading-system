/* 系統頁：版本與代碼（只讀本地 git）、服務信息、設置一覽（隱去像憑據的值）、保留段與驗證段使用記錄、引擎統一行為。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const section = (title, ...kids) => h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, title), ...kids);
  // 一鍵連線測試：本機 Tailscale、MT4 接收端、兩台工作站 SSH、OANDA／CFTC／GitHub；結果留在頁面直到下次測試
  let lastConnectivity = null;
  let connectivityOutput = null, connectivityButton = null, connectivityError = null;
  const batchActionsInFlight = new Set();
  const batchControlNotices = new Map();
  const pendingBatchReceipts = new Map();
  const dismissedBatchReceipts = new Set();
  const batchRefreshRequired = new Set();
  let batchRefreshFailed = false;
  let batchSourceFault = false;
  const batchControlFaults = new Set();
  const batchControlLocked = (key) => batchActionsInFlight.has(String(key)) || batchRefreshRequired.has(String(key)) ||
    batchRefreshFailed || batchSourceFault || batchControlFaults.has(String(key));
  const batchDataStale = (batch) => batch.stale === true || ["stale", "fault", "unknown"].includes(batch.freshness);
  const { batchStepLabel, validPendingBatchReceipt: validPendingReceipt } = FX;
  const ledgerReviews = new Map();
  const firstRoundReviews = new Map();

  function firstRoundReviewControls(batch, reload) {
    const id = batch.id, view = firstRoundReviews.get(id) || {};
    const labels = { deferred: "人工暫緩", closed: "複核結案", preserved: "保留歷史", review: "人工複核中",
      qualified: "已核資格", pending: "待核實" };
    const feedback = h("div.small", { role: "status" }, view.message || "");
    const receipt = view.result;
    const ready = receipt?.state === "ready";
    const button = h("button.btn.ghost", { type: "button", disabled: !!view.busy, onclick: async () => {
      if (firstRoundReviews.get(id)?.busy) return;
      const message = ready ? "正在依原批次規則結算首輪…" : "正在核對原批次與舊版處置收據…";
      firstRoundReviews.set(id, { busy: true, message });
      button.disabled = true;
      feedback.textContent = message;
      try {
        const result = await FX.post(`/api/batches/${encodeURIComponent(id)}/first-round-review`,
          ready ? { review_id: receipt.review_id } : {});
        if (result.state === "reconciled" || result.state === "already_reconciled") {
          firstRoundReviews.delete(id);
        } else {
          firstRoundReviews.set(id, { result, message: result.state === "ready"
            ? "處置已核實。確認後會結算本批既有首輪結果，後續批次依原排程進行。"
            : "本批仍有項目待核實。完成策略處置或取得首輪收據後，可再次覆核。" });
        }
      } catch (error) {
        firstRoundReviews.set(id, { message: error.message || "無法取得首輪覆核結果。" });
      } finally {
        await reload();
      }
    } }, ready ? "確認並結算本批首輪" : "覆核舊版首輪停點");
    return h("div", null, feedback, (receipt?.items || []).map(item =>
      h("div.small.muted", null, `${item.code} v${item.version} · ${labels[item.status] || item.status} · ${item.reason}`)), button);
  }

  function ledgerReviewControls(batch, reload) {
    const id = batch.id;
    const view = ledgerReviews.get(id) || {};
    const status = h("div.small", { role: "status" }, view.message || "");
    const button = h("button.btn.ghost", { type: "button", disabled: !!view.busy,
      onclick: async () => {
        if (ledgerReviews.get(id)?.busy) return;
        const preview = view.preview;
        const pending = preview ? "正在保存本批裁定…" : "正在核對封存帳本、寫入紀錄與退回收據…";
        ledgerReviews.set(id, { busy: true, message: pending });
        button.disabled = true;
        status.textContent = pending;
        try {
          const result = await FX.post(`/api/batches/${encodeURIComponent(id)}/ledger-review`,
            preview ? { review_id: preview.review_id } : {});
          if (preview) {
            ledgerReviews.delete(id);
          } else {
            const releases = result.released_keys.length ? result.released_keys.join("、") : "無";
            const message = `${result.pipelines.length} 本舊帳與封存相符，新帳已核對至結案及目前狀態。已封存退回的策略為 ${releases}。封存紀錄為 ${result.archive}。確認後會結束本批並交給排程器接續。`;
            ledgerReviews.set(id, { preview: result, message });
          }
        } catch (error) {
          ledgerReviews.set(id, { message: error.message || "覆核未完成，請重新核對。" });
        } finally {
          await reload();
        }
      } }, view.preview ? "認列本次並續跑" : "覆核帳本");
    return h("div", null, status, button);
  }
  let batchControlGeneration = 0;
  const singleOperations = new Map();
  const singleOperationNotices = new Map();
  let singleStatusHost = null;
  function renderSingleStatus() {
    if (!singleStatusHost) return;
    FX.clear(singleStatusHost);
    for (const [key, notice] of singleOperationNotices) {
      singleStatusHost.append(h("p.small", { role: notice.role, "aria-live": notice.role === "alert" ? "assertive" : "polite", "data-status-key": key }, notice.message));
    }
  }
  async function submitBatchControl({ batchId, action, version, requestId, reload, confirmCancel = false, buttons = [] }) {
    const key = String(batchId);
    if (batchControlLocked(key)) return;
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
    connectivityOutput = out;
    const busy = singleOperations.has("connectivity");
    const render = (r) => {
      const target = connectivityOutput || out;
      if (connectivityError) { FX.fill(target, FX.errorBox(connectivityError)); return; }
      if (!r) { FX.fill(target, h("p.small.muted", null, "還沒測試。按「測試全部連線」約需 5–20 秒。")); return; }
      FX.fill(target,
        h("p.small", { class: r.ok ? "pos" : "neg" }, `${r.ok ? "全部連得上" : "有連不上的項目"} · 測於 `, FX.timeNode(r.checked_at), ` · 共 ${FX.num(r.elapsed_ms / 1000, 1)} 秒`),
        h("div.table-wrap", null, h("table.grid", null,
          h("thead", null, h("tr", null, ["類別", "項目", "結果", "耗時", "說明"].map((x) => h("th", null, x)))),
          h("tbody", null, r.results.map((x) => h("tr", null, h("td.muted", null, x.group), h("td", null, x.name),
            h("td", null, h(`span.badge.${x.ok === null ? "idle" : x.ok ? "ok" : "fault"}`, null, x.ok === null ? "未啟用" : x.ok ? "連得上" : "連不上")),
            h("td.num.mono", null, x.ms === null ? "—" : `${FX.num(x.ms, 0)} 毫秒`), h("td.small", null, x.detail)))))));
    };
    const btn = h("button.btn", { type: "button", "data-focus-key": "system-connectivity-test", disabled: busy, onclick: async (event) => {
      const button = event.currentTarget;
      if (singleOperations.has("connectivity")) return;
      singleOperations.set("connectivity", { state: "submitting" });
      singleOperationNotices.set("connectivity", { role: "status", message: "連線測試進行中。" });
      renderSingleStatus();
      button.disabled = true; button.textContent = "測試中…";
      try {
        lastConnectivity = await FX.post("/api/operations/connectivity", {});
        connectivityError = null;
        singleOperations.delete("connectivity");
        singleOperationNotices.set("connectivity", { role: lastConnectivity.ok ? "status" : "alert", message: lastConnectivity.ok ? "連線測試已完成：全部連得上。" : "連線測試已完成：有連不上的項目，請查看逐項結果。" });
        render(lastConnectivity);
      } catch (e) {
        singleOperations.delete("connectivity"); button.disabled = false;
        connectivityError = "連線測試失敗：" + (e.body?.message || e.message || "未知錯誤");
        singleOperationNotices.set("connectivity", { role: "alert", message: connectivityError });
        FX.fill(connectivityOutput || out, FX.errorBox(connectivityError));
      }
      renderSingleStatus();
      const currentButton = connectivityButton || button;
      currentButton.disabled = false; currentButton.textContent = "測試全部連線";
    } }, "測試全部連線");
    connectivityButton = btn;
    render(lastConnectivity);
    // 其他頁的「測試連線」入口：帶旗標跳過來時自動開跑並捲到這裡
    let auto = false;
    try { auto = sessionStorage.getItem("fx.system.connectivity") === "run"; sessionStorage.removeItem("fx.system.connectivity"); } catch (_) { /* 忽略 */ }
    if (auto) setTimeout(() => {
      if (btn.isConnected === false) return;
      btn.scrollIntoView({ block: "center" }); btn.click();
    }, 0);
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
        " ", h("span.muted", { title: "規則指紋 " + r.config_sha256 }, "版本 " + FX.rulesetLabel(r.ruleset_id, r.ruleset_id || "未知")),
        r.activated_at_utc ? h("span.muted", null, "，", FX.timeNode(r.activated_at_utc), " 起") : null),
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
    return h("span", { title: "UTC " + String(v) }, FX.timeNode(v, "min", prefix), `（${FX.ago(v)}）`);
  }
  function textOr(v, empty = "—") {
    if (v === null || v === undefined || v === "") return empty;
    if (typeof v === "boolean") return v ? "是" : "否";
    if (typeof v === "object") return JSON.stringify(v);
    return String(v);
  }
  function operationText(value) {
    if (typeof value !== "string") return textOr(value);
    return /^[A-Z][A-Z0-9]*_[A-Z0-9_]+$/.test(value) ? FX.reasonLabel(value, value) : value;
  }
  function phaseLabel(value) {
    const labels = { first: "第一輪", first_round: "第一輪", second: "第二輪", second_round: "第二輪",
      native: "原生計劃", generation: "策略生成" };
    return Object.hasOwn(labels, String(value)) ? labels[String(value)] : textOr(value, "批次");
  }
  function operationCard(title, state, detail, stamp) {
    return h("div.operation-card", null,
      h("div.operation-card-head", null, h("b", null, title), FX.stateBadge(state)),
      detail ? h("div.small.muted", null, operationText(detail)) : null,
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

  function batchReceiptCard(requestId, item, reload, unavailableReason = "") {
    const receipt = item.receipt || {};
    const locked = !!unavailableReason || batchControlLocked(item.batchId);
    const retryButton = h("button.btn.ghost", { type: "button", onclick: async () => {
      const current = pendingBatchReceipts.get(requestId);
      if (current !== item || current.receipt?.retry_eligible !== true ||
          !current.receipt.pending_steps?.length || batchControlLocked(current.batchId)) return;
      await submitBatchControl({ batchId: item.batchId, action: item.action, version: item.version,
        requestId, reload, buttons: [retryButton] });
    } }, "續做未完成步驟");
    retryButton.disabled = locked;
    return h("div.operation-card", { "data-request-id": requestId, role: "alert" },
      h("div.operation-card-head", null, h("b", null, item.batchId || "批次控制"),
        h("button.btn.ghost", { type: "button", onclick: () => { pendingBatchReceipts.delete(requestId); dismissedBatchReceipts.add(requestId); reload(); } }, "關閉")),
      h("div.small.warn", null, `${operationText(item.message)}；已完成：${(receipt.completed_steps || []).map(batchStepLabel).join("、") || "無"}；失敗步驟：${receipt.failed_step ? batchStepLabel(receipt.failed_step) : "—"}；待處理：${(receipt.pending_steps || []).map(batchStepLabel).join("、") || "無"}`),
      unavailableReason ? h("div.small.badge.fault", { role: "status" }, unavailableReason) :
        batchRefreshRequired.has(String(item.batchId)) ? h("div.small.badge.fault", { role: "status" }, "操作後尚未取得新狀態；刷新完成前無法續做。") : null,
      h("div.operation-actions", null, retryButton));
  }

  function batchReceiptArea(reload, displayedBatches = new Set()) {
    const latestByBatch = new Map();
    for (const [requestId, item] of pendingBatchReceipts) {
      if (displayedBatches.has(String(item.batchId)) || !validPendingReceipt(requestId, item)) continue;
      const prior = latestByBatch.get(String(item.batchId));
      if (prior) { pendingBatchReceipts.delete(prior[0]); dismissedBatchReceipts.add(prior[0]); }
      latestByBatch.set(String(item.batchId), [requestId, item]);
    }
    const pending = [...latestByBatch.values()];
    if (!pending.length) return null;
    return section("批次控制回報", ...pending.map(([requestId, item]) => batchReceiptCard(requestId, item, reload)));
  }

  function renderOperations(box, operations, reload, authoritativeRefresh) {
    const host = box;
    box = h("div");
    const batchSource = operations.batches || {};
    batchSourceFault = !!batchSource.error_summary;
    batchControlFaults.clear();
    for (const row of batchRows(operations)) {
      if (batchDataStale(row) || row.control?.available === false || !row.version) {
        batchControlFaults.add(String(row.id));
      }
    }
    if (batchRefreshFailed) box.append(h("p.small.badge.fault", { role: "status" }, "批次狀態刷新失敗；以下保留的是上次成功讀取的狀態，控制暫時停用。"));
    if (batchSourceFault) box.append(h("p.small.badge.fault", { role: "status" }, operationText(batchSource.error_summary)));
    const services = serviceRows(operations);
    const pull = operations.pull || {};
    const cot = operations.cot_report || operations.cot || {};
    const recovery = operations.recovery || {};
    if (authoritativeRefresh) {
      const pullState = String(pull.state || "");
      if (singleOperations.has("pull") && singleOperations.get("pull").state !== "submitting" &&
          !["running", "already_running", "queued", "pending"].includes(pullState)) {
        singleOperations.delete("pull");
        const notice = ["complete", "completed", "success", "succeeded"].includes(pullState)
          ? "行情補齊已完成。" : ["failed", "error", "interrupted", "cancelled"].includes(pullState)
            ? "行情補齊已結束，請查看逐步結果。" : "目前快照未顯示補齊進行中，請查看最近結果。";
        singleOperationNotices.set("pull", { role: "status", message: notice });
      }
      if (!recovery.notice_needed && singleOperations.has("recovery") && singleOperations.get("recovery").state !== "submitting") {
        singleOperations.delete("recovery");
        singleOperationNotices.set("recovery", { role: "status", message: "恢復提醒已確認並清除。" });
      }
    }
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
      warnings.push(`48 小時排程${scheduleAlert.state === "overdue" ? "已逾期" : "需確認"}：${FX.stateLabel(scheduleAlert.state)}${scheduleAlert.action ? ` — ${operationText(scheduleAlert.action)}` : scheduleAlert.message ? ` — ${operationText(scheduleAlert.message)}` : ""}`);
    }
    const batchList = batchRows(operations);
    const pullBusy = singleOperations.has("pull") || ["running", "already_running"].includes(String(pull.state));
    const pullButton = h("button.btn", { type: "button", "data-focus-key": "system-pull", disabled: pullBusy, onclick: async (event) => {
      const button = event.currentTarget;
      if (singleOperations.has("pull")) return;
      singleOperations.set("pull", { state: "submitting" });
      singleOperationNotices.set("pull", { role: "status", message: "已送出行情補齊要求，正在確認受理狀態。" });
      renderSingleStatus();
      button.disabled = true;
      try {
        const result = await FX.post("/api/operations/pull", {});
        const state = String(result?.state || "accepted");
        const inProgress = ["running", "already_running", "queued", "pending"].includes(state);
        if (inProgress) singleOperations.set("pull", { state }); else singleOperations.delete("pull");
        singleOperationNotices.set("pull", { role: "status", message: state === "already_running" ? "行情補齊已在進行中；目前要求已併入既有工作。" :
          inProgress ? "行情補齊已受理，正在執行。" : "行情補齊要求已受理。" });
        renderSingleStatus();
      } catch (e) {
        singleOperations.delete("pull");
        button.disabled = false;
        const status = Number(e.status || e.statusCode || e.body?.status || 0);
        const timeout = status === 408 || status === 504 || /timeout|timed out|逾時|超時/i.test(String(e.message || ""));
        singleOperationNotices.set("pull", { role: "alert", message: `${timeout ? "行情補齊要求逾時" : status ? "行情補齊要求遭拒" : "行情補齊要求未能確認"}：${e.body?.message || e.message || "未知錯誤"}` });
        renderSingleStatus();
      }
      await reload();
      renderSingleStatus();
    } }, pullBusy ? "補齊進行中" : "執行補齊");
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

    const servicePanel = section("受控服務", services.length ? h("div.operation-grid", null, services.map((row) =>
      operationCard(row.name || row.label || row.id, row.unmanaged_process ? "unmanaged_process" :
        (row.state === "stopped" && row.standby_for ? "standby_path" : row.state || row.health),
        FX.joinText([row.error_summary || row.detail || row.last_error,
          row.unmanaged_process ? `未受管程序 PID ${row.unmanaged_process.pid || "未知"}` : null], "；"),
          row.last_success_utc ? when(row.last_success_utc, "最近成功 ") : (row.pid ? `PID ${row.pid}` : when(row.updated_at))))) :
      h("p.muted", null, "服務狀態尚未提供。"));

    const warningNode = warnings.length
      ? h("div", null, h("b", null, "需要留意"),
          h("ul.small", null, warnings.map((w) => h("li", null,
            typeof w === "string" ? operationText(w) : operationText(w.message || w.detail || w)))))
      : h("p.muted", null, "沒有已回報的 COT 警示。");
    const releasePrecision = String(release.release_time_status || "");
    const releaseTiming = /date.only|date_only|estimated|unknown|unverified/i.test(releasePrecision)
      ? `日內時刻未核實${release.estimated_session_open_utc ? `；保守可用邊界 ${release.estimated_session_open_utc}` : ""}`
      : textOr(release.release_time_status);
    const cotPanel = section("COT 持倉資料", h("div.grid-2", null,
      kv([["持倉日", textOr(release.report_date)], ["官方發布日期／時刻（紐約時間）", textOr(release.updated_local_date)],
          ["發布時間精度", releaseTiming], ["實際收件時間", when(release.receipt_time_utc) || "—"],
          ["48 小時排程", FX.stateLabel(scheduleAlert.state)], ["最近輪詢狀態", FX.stateLabel(poll.state)],
          ["最近輪詢嘗試", when(poll.last_attempt_utc || cot.updated_at_utc || cot.updated_at || cot.checked_at) || "—"],
          ["最近成功輪詢", when(poll.last_success_utc) || "—"]]),
      warningNode));

    const batchPanel = section("批次計畫", batchList.length ? h("div.operation-grid", null, batchList.map((batch) => {
      const actions = [];
      const key = String(batch.id);
      const available = Array.isArray(batch.available_actions) ? batch.available_actions : [];
      const refreshRequired = batchRefreshRequired.has(key);
      const dataStale = batchDataStale(batch);
      const controlsAvailable = !!batch.version && batch.control?.available !== false && !dataStale && !refreshRequired && !batchRefreshFailed && !batchSourceFault;
      const latestReceipt = batch.control_receipt || null;
      const actionNotice = batchControlNotices.get(key);
      if (dataStale || authoritativeRefresh) {
        for (const [requestId, item] of pendingBatchReceipts) {
          if (String(item.batchId) === key &&
              (dataStale || requestId !== latestReceipt?.request_id)) {
            pendingBatchReceipts.delete(requestId);
          }
        }
      }
      if (!dataStale && latestReceipt?.request_id && pendingBatchReceipts.has(latestReceipt.request_id) &&
          (latestReceipt.state === "complete" || latestReceipt.retry_eligible !== true || !latestReceipt.pending_steps?.length)) {
        pendingBatchReceipts.delete(latestReceipt.request_id);
        if (latestReceipt.state === "complete") dismissedBatchReceipts.add(latestReceipt.request_id);
      }
      const receiptMatches = latestReceipt?.batch_id === batch.id && latestReceipt?.round === batch.round;
      const hasPendingSteps = latestReceipt?.retry_eligible === true && latestReceipt.pending_steps?.length > 0;
      const canRestoreReceipt = !dataStale && latestReceipt?.state !== "complete" && receiptMatches && hasPendingSteps && latestReceipt.request_id &&
        latestReceipt.requested_version && latestReceipt.action &&
        !pendingBatchReceipts.has(latestReceipt.request_id) &&
        !dismissedBatchReceipts.has(latestReceipt.request_id);
      if (canRestoreReceipt) {
        pendingBatchReceipts.set(latestReceipt.request_id, {
          batchId: batch.id, action: latestReceipt.action, version: latestReceipt.requested_version,
          message: latestReceipt.error || "批次控制仍有步驟待完成。", receipt: latestReceipt
        });
      }
      const pendingCandidates = [...pendingBatchReceipts.entries()].filter(([requestId, item]) => validPendingReceipt(requestId, item, key));
      const matchingLatest = latestReceipt?.request_id && pendingCandidates.find(([requestId]) => requestId === latestReceipt.request_id);
      const pendingRetry = matchingLatest || pendingCandidates.at(-1);
      const candidateReceipt = pendingRetry?.[1].receipt;
      const latestReceiptMatchesRetry = pendingRetry && latestReceipt?.request_id === pendingRetry[0];
      const inlineReceipt = !dataStale && pendingRetry && (!authoritativeRefresh || latestReceiptMatchesRetry) &&
        (!candidateReceipt.batch_id || candidateReceipt.batch_id === batch.id) &&
        (!candidateReceipt.round || candidateReceipt.round === batch.round) ? pendingRetry : null;
      const retryUnavailableReason = !batch.version ? "目前批次缺少版本資訊，請重新整理後再試。" :
        batch.control?.available === false ? (batch.control_reason || "目前批次控制不可用，無法續做。") : "";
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
        if (batchControlLocked(key)) return;
        batchControlNotices.delete(key);
        return submitBatchControl({ batchId: batch.id, action, version: batch.version,
          requestId: crypto.randomUUID(), reload, confirmCancel: action === "cancel", buttons: actions });
      }
      if (controlsAvailable && !inlineReceipt) for (const action of [...new Set(available)].filter(FX.isBatchControlAction)) {
        const title = { pause: "暫停", resume: "續跑", cancel: "取消" }[action];
        actions.push(h(`button.btn.${action === "cancel" ? "danger" : "ghost"}`, { type: "button", "data-focus-key": `system-batch:${batch.id}:${action}`, disabled: batchActionsInFlight.has(key), onclick: () => act(action) }, title));
      }
      const progress = `${batch.completed ?? batch.counts?.completed ?? 0} / ${batch.total ?? batch.counts?.total ?? 0}`;
      const secondRound = batch.second_round || {};
      const progressText = secondRound.eligible
        ? `首輪 ${progress} · 第二輪已追蹤 ${secondRound.tracked || 0}/${secondRound.eligible}`
        : `${batch.phase_label || phaseLabel(batch.phase || batch.round)} · ${progress}`;
      return h("article.operation-batch", null,
        h("div.operation-card-head", null, h("b", null, batch.short_name || batch.id),
          FX.stateBadge(batch.state, batch.state === "halted" ? { label: FX.reasonLabel("BATCH_HALTED") } : {})),
        h("div.small.muted", null, `${progressText} · 更新 `, batch.updated_at ? FX.timeNode(batch.updated_at) : "—"),
        batch.state === "paused" ? h("div.small.warn", null, "暫停原因：" + (batch.pause_reason_label || "原因未記錄")) : null,
        dataStale ? h("div.small.badge.fault", null, operationText(batch.control_reason || "批次資料已過期，請刷新後重新選擇操作。")) : null,
        refreshRequired ? h("div.small.badge.fault", null, "操作後尚未取得新狀態；重新整理成功前已停用控制。") : null,
        batch.control_reason && !available.length && !dataStale && !refreshRequired ? h("div.small.muted", null, operationText(batch.control_reason)) : null,
        notice ? h("div.small.warn", { role: "status" }, `${operationText(notice.message)}${notice.receipt ? `；已完成：${(notice.receipt.completed_steps || []).map(batchStepLabel).join("、") || "無"}；失敗步驟：${notice.receipt.failed_step ? batchStepLabel(notice.receipt.failed_step) : "—"}；待處理：${(notice.receipt.pending_steps || []).map(batchStepLabel).join("、") || "無"}` : ""}`) : null,
        batch.error_summary ? h("div.small.badge.fault", null, operationText(batch.error_summary)) : null,
        batch.ledger_review_available && !batchSourceFault ? ledgerReviewControls(batch, reload) : null,
        batch.first_round_review_available && !batchSourceFault ? firstRoundReviewControls(batch, reload) : null,
        inlineReceipt ? batchReceiptCard(inlineReceipt[0], inlineReceipt[1], reload, retryUnavailableReason) : h("div.operation-actions", null, actions));
    })) : h("p.muted", null, "目前沒有已登記批次。"));

    const recoveryPanel = recovery.notice_needed
      ? section("上次工作階段需要確認", h("p.small", null, recovery.message || "上次登入後未確認完成全部停止。"),
          h("div.small.muted", { title: recovery.log_path ? `記錄檔：${recovery.log_path}` : "" },
            "發現於 ", recovery.recovered_at_utc ? FX.timeNode(recovery.recovered_at_utc) : "—", "；上一次工作階段開始於 ", recovery.armed_at_utc ? FX.timeNode(recovery.armed_at_utc) : "—", "。看過行情與服務都已恢復後，按「我已確認」關閉提示。"),
          h("div.operation-actions", null, h("button.btn", { type: "button", "data-focus-key": "system-recovery-ack", disabled: singleOperations.has("recovery"), onclick: async (e) => {
            const button = e.currentTarget;
            if (singleOperations.has("recovery")) return;
            singleOperations.set("recovery", { state: "submitting" });
            singleOperationNotices.set("recovery", { role: "status", message: "已送出確認，正在更新恢復提醒狀態。" });
            renderSingleStatus();
            button.disabled = true;
            try {
              await FX.post("/api/operations/recovery/ack", {});
              singleOperations.set("recovery", { state: "accepted" });
              singleOperationNotices.set("recovery", { role: "status", message: "確認已受理；等待最新恢復提醒狀態。" });
              renderSingleStatus();
            } catch (err) {
              singleOperations.delete("recovery");
              button.disabled = false;
              const status = Number(err.status || err.statusCode || err.body?.status || 0);
              const timeout = status === 408 || status === 504 || /timeout|timed out|逾時|超時/i.test(String(err.message || ""));
              singleOperationNotices.set("recovery", { role: "alert", message: `${timeout ? "確認要求逾時" : status ? "確認要求遭拒" : "確認要求未能完成"}：${err.body?.message || err.message || "未知錯誤"}` });
              renderSingleStatus();
            }
            await reload();
            renderSingleStatus();
          } }, "我已確認")))
      : null;
    const connectivityPanel = connectivitySection();
    box.append(...[recoveryPanel, connectivityPanel, servicePanel, cotPanel, pullPanel,
      batchReceiptArea(reload, new Set(batchList.map((batch) => String(batch.id)))), batchPanel].filter(Boolean));
    FX.refreshDetails(host, ...box.childNodes);
    renderSingleStatus();
  }

  FX.views.system = function (main) {
    FX.setTitle("系統");
    const box = h("div"), operationsSourceStatus = h("div"), singleStatus = h("div"), operationsBox = h("div.operations-page");
    singleStatusHost = singleStatus;
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "系統"),
      h("div.sub", null, "查看受控作業、批次與本機代碼版本；可手動要求行情補齊、控制批次或清除恢復提醒，設置值僅供檢視。"))), singleStatus, operationsSourceStatus,
      h("section#state-overview", { "aria-label": "工作站狀態總覽" }), operationsBox, box);
    window.loadStateOverview?.();
    const stopProjection = FX.mountProjection(main, "system", null, "#/system");
    let opTimer = null, opDead = false;
    let lastOperations = null, operationsLastOkAt = null;
    let opRequestGeneration = 0;
    const loadOperations = async () => {
      if (opDead) return false;
      clearTimeout(opTimer); opTimer = null;
      const actionGeneration = batchControlGeneration;
      const requestGeneration = ++opRequestGeneration;
      try {
        const operations = await FX.get("/api/operations");
        if (opDead || requestGeneration !== opRequestGeneration || actionGeneration !== batchControlGeneration) return false;
        lastOperations = operations;
        operationsLastOkAt = new Date().toISOString();
        batchRefreshFailed = false;
        batchRefreshRequired.clear();
        FX.clear(operationsSourceStatus);
        renderOperations(operationsBox, operations, loadOperations, true);
        return true;
      } catch (e) {
        if (opDead || requestGeneration !== opRequestGeneration || actionGeneration !== batchControlGeneration) return false;
        batchRefreshFailed = true;
        FX.sourceFailure(operationsSourceStatus, operationsLastOkAt, "受控作業", e);
        if (lastOperations) renderOperations(operationsBox, lastOperations, loadOperations, false);
        else if (!operationsBox.firstChild) operationsBox.append(FX.errorBox(e.message, loadOperations));
        return false;
      }
      finally {
        if (!opDead && requestGeneration === opRequestGeneration) {
          clearTimeout(opTimer);
          opTimer = setTimeout(loadOperations, 20000);
        }
      }
    };
    loadOperations();
    FX.load(box, "/api/system", (s) => {
      const g = s.git, sv = s.service, st = s.settings || {};
      const gitBody = !g.available ? h("p.muted", null, "讀不到 git 信息（不是 git 倉庫或找不到 git）。") : h("div", null, kv([
        ["當前提交", h("span", null, h("b.mono", null, g.short), "　", g.subject)],
        ["提交時間", h("span.mono", null, FX.timeNode(g.time, "sec"))],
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
        ["啟動時間", h("span.mono", null, FX.timeNode(sv.started_at, "sec"), "（", FX.ago(sv.started_at), "）")],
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
            { key: "i", label: "#", num: true }, { key: "time", label: "時間", get: (r) => FX.toSec(r.time), fmt: (v) => h("span.mono.nowrap", null, FX.timeNode(v, "sec")) },
            { key: "strategy", label: "策略" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
            { key: "start", label: "區間", fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)) }]))),
        section(`驗證段使用記錄 · ${u.validation.count}`, h("p.small.muted", { style: { marginTop: 0 } }, "篩選每動用一次驗證段（門 5）追加一行。"),
          h("div.table-wrap", null, usageTable(u.validation, [
            { key: "i", label: "#", num: true }, { key: "time", label: "時間", get: (r) => FX.toSec(r.time), fmt: (v) => h("span.mono.nowrap", null, FX.timeNode(v, "sec")) },
            { key: "strategy", label: "策略" }, { key: "version", label: "版本" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期", optional: true },
            { key: "start", label: "區間", fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)), optional: true },
            { key: "result", label: "結果" }]))),
        section("引擎統一行為", h("p.small.muted", { style: { marginTop: 0 } }, "所有策略都一樣、規則單不用重寫的成交規則（來自規則單模板）。"),
          s.engine_rules ? h("details", null, h("summary.small", { style: { cursor: "pointer" } }, "展開全部 12 條成交規則"),
            h("div", { style: { marginTop: "8px" } }, FX.md(s.engine_rules))) : h("p.muted", null, "讀不到規則單模板。")),
      );
    });
    return () => { opDead = true; clearTimeout(opTimer); stopProjection(); if (singleStatusHost === singleStatus) singleStatusHost = null; };
  };
})();
