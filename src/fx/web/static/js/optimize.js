/* 凍結策略的探索回測及該策略的回測批次。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const API = (code) => "/api/optimize/" + encodeURIComponent(code);
  const basisLabel = (batch) => batch.basis === "screen" ? "篩選口徑回測（固定手數）" :
    batch.mode === "manual_deep" ? "手動深度研究（美元）" : "探索回測（美元）";
  const number = (v, digits = 2) => v === null || v === undefined || !Number.isFinite(Number(v)) ? "—" : FX.num(Number(v), digits);
  const escText = (v) => v === null || v === undefined ? "—" : String(v);
  const ACTIVE = ["queued", "running", "pending", "started"];
  const DONE = ["done", "completed", "succeeded"];
  const FAILED = ["failed", "error", "interrupted"];
  const STATUS = { queued: "排隊中", pending: "等待中", started: "已啟動", running: "執行中", done: "完成", completed: "完成", succeeded: "完成", failed: "失敗", error: "錯誤", interrupted: "已中斷", paused: "已暫停" };

  FX.optimizePanel = function (code, params, options = {}) {
    const formal = options.formalBatch;
    const query = new URLSearchParams(location.hash.split("?")[1]);
    const openDeep = options.mode === "manual_deep" || query.get("view") === "manual-deep";
    const requestedVersion = openDeep ? query.get("version") : null;
    const requestedBatch = openDeep && /^[a-f0-9]{12}$/.test(query.get("batch") || "") ? query.get("batch") : null;
    const title = () => h("div.plate", null, formal ? "正式調優原批次" : "探索性參數回測");
    const root = h("section.panel.optimize-panel", null, title(), FX.loading("讀取回測設定…"));
    let timer = null, alive = true, pollEpoch = 0, schemaWorkers = [], history = [], historyHost = null;
    let sortKey = "net_pnl_usd", sortAsc = false;
    const stop = () => { if (timer) clearTimeout(timer); timer = null; };
    const set = (...kids) => FX.fill(root, title(), ...kids);
    const error = (e, retry) => set(FX.errorBox(e.message || String(e), retry));
    const statusText = (s) => STATUS[s] || escText(s || "排隊中");
    const workerName = (id) => {
      if (!id) return "Mac（本機）";
      const w = schemaWorkers.find((x) => x.id === id);
      return FX.workstationLabel(id) || (w ? (w.hostname || w.host || w.id) : id);
    };
    const parseValues = (raw, p) => {
      const s = raw.trim(); if (!s) return [];
      return s.split(",").map((x) => {
        const t = x.trim();
        if (p.choices) {
          const choice = p.choices.find((v) => String(v) === t);
          if (choice === undefined) throw new Error(`${p.name}：請選擇 ${p.choices.join("、")}。`);
          return choice;
        }
        if (!t || !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(t)) throw new Error(`${p.name}：請輸入逗號分隔的數字。`);
        const n = Number(t);
        if (!Number.isFinite(n)) throw new Error(`${p.name}：數值無效。`);
        if (p.is_int && !Number.isInteger(n)) throw new Error(`${p.name}：只接受整數。`);
        if ((p.lo !== null && p.lo !== undefined && n < Number(p.lo)) || (p.hi !== null && p.hi !== undefined && n > Number(p.hi))) throw new Error(`${p.name}：候選值須在 ${p.lo ?? "—"} 至 ${p.hi ?? "—"} 之間。`);
        return n;
      }).filter((v, i, a) => a.indexOf(v) === i);
    };
    const getSummary = (c) => c.summary || c;
    const batchCounts = (batch) => {
      const cases = batch.cases || [];
      const terminal = cases.filter((c) => [...DONE, ...FAILED].includes(c.status)).length;
      const completed = batch.completed ?? terminal;
      const failedFromCases = cases.filter((c) => FAILED.includes(c.status)).length;
      const failed = Number.isFinite(Number(batch.failed)) ? Number(batch.failed) : failedFromCases;
      const succeeded = Number.isFinite(Number(batch.succeeded)) ? Number(batch.succeeded) : Math.max(0, completed - failed);
      return { completed, failed, succeeded, total: batch.total ?? cases.length };
    };
    const batchStatusText = (batch) => {
      const counts = batchCounts(batch);
      return DONE.includes(batch.status) && counts.failed > 0 ? "部分失敗" : statusText(batch.status);
    };
    const batchStatusClass = (batch) => {
      if (batch.status === "paused") return "warn";
      const counts = batchCounts(batch);
      return DONE.includes(batch.status) && counts.failed > 0 ? "warn" : DONE.includes(batch.status) ? "ok" : FAILED.includes(batch.status) ? "fault" : "run";
    };
    const batchProgressText = (batch) => {
      const c = batchCounts(batch);
      return c.failed > 0
        ? `已處理 ${c.completed}/${c.total} · 成功 ${c.succeeded} · 失敗 ${c.failed}`
        : `${c.completed} / ${c.total} 組完成`;
    };
    const metric = (c, k) => {
      const s = getSummary(c), v = s && s[k];
      if (v === null || v === undefined || v === "") return null;
      const n = Number(v);
      return Number.isFinite(n) ? n : null;
    };
    function renderHistory() {
      if (!historyHost) return;
      const cards = history.slice().sort((a, b) => String(b.created || b.id).localeCompare(String(a.created || a.id)));
      FX.fill(historyHost,
        h("div.optimize-history-head", null, h("div", null, h("b", null, "參數回測紀錄"), h("span.small.muted", null, ` · ${cards.length} 批`))),
        cards.length ? h("div.optimize-history-grid", null, cards.map((b) => {
          const id = b.id || b.batch_id;
          const message = b.retry_blocked_reason || b.message;
          return h("button.optimize-history-card", { type: "button", onclick: () => id && poll(id, resultsTarget) },
            h("span.badge." + batchStatusClass(b), null, batchStatusText(b)), h("b.mono", null, id || "—"),
            h("span.small", null, basisLabel(b)),
            h("span.small.muted", null, `${FX.rangeText(b.start, b.end)} · ${workerName(b.worker)}`),
            h("span.small", null, batchProgressText(b)),
            message ? h("span.small.muted", null, message) : null);
        })) : h("p.small.muted", null, "尚無參數回測紀錄。"));
    }
    let resultsTarget = null;
    function mergeHistory(batch) {
      const id = batch.id || batch.batch_id;
      if (!id) return;
      const idx = history.findIndex((x) => (x.id || x.batch_id) === id);
      if (idx < 0) history.unshift(batch);
      else history[idx] = { ...history[idx], ...batch, retry_blocked_reason: batch.retry_blocked_reason };
      renderHistory();
    }
    function caseTable(batch, reviewable) {
      const cases = batch.cases || [];
      if (!cases.length) return h("p.muted.small", null, "目前沒有候選結果。");
      const rows = cases.map((c, i) => ({ ...c, _index: i, _baseline: !!c.baseline }));
      const columns = [
        { key: "plan", label: "方案", get: (r) => r._baseline ? "0 基準" : `候選 ${r.id ?? ""}`, fmt: (_, r) => h("div", { class: r._baseline ? "opt-plan baseline" : "opt-plan" },
          h("b", null, r._baseline ? "預設參數基準" : `候選 ${r.id ?? ""}`),
          h("div.small.muted.mono", null, `${r.tf ? `週期 ${r.tf} · ` : ""}${Object.entries(r.params || {}).map(([k, v]) => `${k}=${v}`).join(" · ") || "預設參數"}`)) },
        { key: "status", label: "狀態", get: (r) => r.status || "queued", fmt: (status, r) => {
          if (r.summary?.balance_depletion) return h("span.badge.fault", { title: r.message || "此組曾耗盡模擬餘額，不可採用。" }, "餘額耗盡");
          const onHold = batch.status === "paused" && status === "queued";
          const tone = onHold || status === "paused" ? "warn" : DONE.includes(status) ? "ok" : FAILED.includes(status) ? "fault" : "run";
          return h("div", null, h("span.badge." + tone, null, onHold ? "隨批次暫停" : statusText(status)),
            r.message ? h("div.small.neg", null, r.message) : null);
        } },
        { key: "n_trades", label: "成交", num: true, get: (r) => metric(r, "n_trades"), fmt: (v) => v === null ? "—" : v === 0 ? h("span.badge.warn", { title: "無成交；不應視為獲利候選" }, "0 筆 · 無成交") : `${FX.num(v, 0)} 筆` },
        { key: "net_pnl_usd", label: "淨損益", num: true, get: (r) => metric(r, "net_pnl_usd"), fmt: (v) => v === null ? "—" : h("span", { class: FX.signClass(v) }, FX.usd(v, true)) },
        { key: "max_drawdown_pct", label: "最大回撤", num: true, get: (r) => metric(r, "max_drawdown_pct"), fmt: (v) => v === null ? "—" : FX.pctRaw(v) },
        { key: "expectancy_usd", label: "期望值", num: true, get: (r) => metric(r, "expectancy_usd"), fmt: (v) => v === null ? "—" : number(v) },
        { key: "win_rate", label: "勝率", num: true, get: (r) => metric(r, "win_rate"), fmt: (v) => v === null ? "—" : FX.pct(v) },
        { key: "run_id", label: "回測", sortable: false, fmt: (v, r) => v && r.run_available === true
          ? h("a", { href: "#/run/" + encodeURIComponent(v), onclick: (e) => e.stopPropagation() }, "查看")
          : h("span.small.muted", null, r.run_missing_reason || "回測記錄不可用") },
      ];
      if (reviewable && typeof FX.researchPromotionAction === "function") {
        columns.push({ key: "promotion", label: "送審", sortable: false, fmt: (_, row) =>
          DONE.includes(row.status) && !row.summary?.balance_depletion ? FX.researchPromotionAction(code, batch, row) : null });
      }
      const wrap = h("div.table-wrap.optimize-results-table");
      function draw(focusKey) {
        const c = columns.find((x) => x.key === sortKey);
        const data = rows.slice().sort((a, b) => {
          if (c.num && c.key !== "n_trades") {
            const aEmpty = metric(a, "n_trades") === 0, bEmpty = metric(b, "n_trades") === 0;
            if (aEmpty !== bEmpty) return aEmpty ? 1 : -1;
          }
          const x = c.get ? c.get(a) : a[c.key], y = c.get ? c.get(b) : b[c.key];
          if (x === y) return a._index - b._index;
          if (x === null || x === undefined) return 1;
          if (y === null || y === undefined) return -1;
          const cmp = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
          return cmp * (sortAsc ? 1 : -1);
        });
        let focusButton;
        const thead = h("thead", null, h("tr", null, columns.map((col) => {
          const active = sortKey === col.key;
          const button = col.sortable === false ? null : h("button.grid-sort", { type: "button", onclick: () => {
            if (active) sortAsc = !sortAsc; else { sortKey = col.key; sortAsc = !col.num; }
            draw(col.key);
          } }, col.label);
          if (col.key === focusKey) focusButton = button;
          return h("th", { scope: "col",
            class: (col.num ? "num " : "") + (col.sortable === false ? "" : "sortable") + (active ? (sortAsc ? " asc" : " desc") : ""),
            "aria-sort": active ? (sortAsc ? "ascending" : "descending") : null,
          }, button || col.label);
        })));
        const tbody = h("tbody", null, data.map((r) => h("tr", { class: r._baseline ? "opt-baseline-row" : "" }, columns.map((col) => {
          const v = col.get ? col.get(r) : r[col.key];
          return h("td", { class: col.num ? "num" : "" }, col.fmt ? col.fmt(v, r) : escText(v));
        }))));
        FX.fill(wrap, h("table.grid.small", null, thead, tbody));
        if (cases.some((item) => metric(item, "n_trades") === 0)) {
          wrap.appendChild(h("p.small.muted", null, "零成交方案仍保留在批次中，按績效排序時置於表尾。"));
        }
        focusButton?.focus({ preventScroll: true });
      }
      draw();
      return wrap;
    }
    function batchView(batch) {
      const { total, completed } = batchCounts(batch);
      const blocked = batch.retry_blocked_reason;
      const reviewable = batch.mode === "manual_deep" && batch.basis === "usd" &&
        ["done", "failed"].includes(batch.status) && batch.cases?.some((row) => row.status === "done");
      const retryMessage = h("span.small.neg", { role: "status" });
      const retry = h("button.btn", { type: "button" }, "資源恢復後重試");
      retry.addEventListener("click", async () => {
        if (formal && !window.confirm("確認工作站資源已恢復，將暫停的候選放回原調優批次？")) return;
        retry.disabled = true;
        try {
          await FX.post(API(code) + "/" + encodeURIComponent(batch.id), {});
          if (alive) await poll(batch.id, resultsTarget);
        } catch (e) {
          retryMessage.textContent = e.message;
          retry.disabled = false;
        }
      });
      // Whether a previous remote run has stopped can only be verified by the research service.
      const failedRetryable = !blocked && batch.can_retry_failed === true && !!batch.client_ref &&
        ["done", "failed"].includes(batch.status);
      const retryFailedMessage = h("span.small.neg", { role: "status" });
      const retryFailed = h("button.btn", { type: "button" }, "重試失敗的候選");
      retryFailed.addEventListener("click", async () => {
        if (formal && !window.confirm("只將失敗的候選放回原調優批次，保留已完成的成績。確認重試？")) return;
        retryFailed.disabled = true;
        try {
          await FX.post(API(code) + "/" + encodeURIComponent(batch.id) + "/retry-failed", { client_ref: batch.client_ref });
          if (alive) await poll(batch.id, resultsTarget);
        } catch (e) {
          retryFailedMessage.textContent = e.message;
          retryFailed.disabled = false;
        }
      });
      return h("section.optimize-batch-card", null,
        h("div.optimize-batch-head", null,
          h("div", null, h("div.optimize-batch-title", null, h("b", null, "批次結果"), h("span.badge." + batchStatusClass(batch), null, batchStatusText(batch))),
            h("div.small.muted", null, `${basisLabel(batch)} · ${FX.rangeText(batch.start, batch.end)} · ${workerName(batch.worker)}`)),
          h("div.optimize-progress-summary", null, h("b.mono", null, batchProgressText(batch)))),
        h("progress.optimize-progress", { max: Math.max(1, total), value: completed, "aria-label": "調優執行進度" }),
        batch.warmup_warning ? h("details.warn", null, h("summary", null, "起跑前歷史不足，部分指標會延後就緒。"),
          h("p.small", null, batch.warmup_warning)) : null,
        reviewable && batch.strategy === code && /^[a-f0-9]{12}$/.test(batch.id) ?
          h("a.btn", { href: "#/screen/" + encodeURIComponent(code) + "?view=research&batch=" + batch.id }, "查看送審進度") : null,
        blocked ? h("p.small.warn.optimize-batch-message", { role: "status" }, blocked)
          : batch.message ? h("p.small.muted.optimize-batch-message", null, batch.message) : null,
        !blocked && batch.can_retry_memory ? h("div.toolbar.optimize-submit", null, retry,
          h("span.small.muted", null, "暫停的資源不足／工作站忙組合"), retryMessage) : null,
        failedRetryable ? h("div.toolbar.optimize-submit", null, retryFailed,
          h("span.small.muted", null, "把暫時失敗的候選排回原批次再算一次"), retryFailedMessage) : null,
        h("div.plate", null, "預設基準與候選方案"),
        caseTable(batch, reviewable));
    }
    async function poll(batchId, target) {
      stop();
      const epoch = ++pollEpoch;
      const check = async () => {
        if (!alive || epoch !== pollEpoch) return;
        try {
          const response = await FX.get(API(code) + "/" + encodeURIComponent(batchId));
          if (!alive || epoch !== pollEpoch) return;
          const batch = response.batch || response;
          if (formal && (batch.id !== batchId || batch.strategy !== code || batch.basis !== "screen" ||
              ["client_ref", "version", "sheet_sha256", "code_sha256"].some((key) => !formal[key] || batch[key] !== formal[key]))) {
            throw new Error("批次與本版調優紀錄不符，請重新整理篩選頁。");
          }
          mergeHistory(batch);
          FX.fill(target, batchView(batch));
          if (ACTIVE.includes(batch.status)) timer = setTimeout(check, 1800);
        } catch (e) {
          if (alive && epoch === pollEpoch) FX.fill(target, FX.errorBox(e.message, () => poll(batchId, target)));
        }
      };
      await check();
    }
    function render(data) {
      const schema = data.schema || data;
      const ps = schema.params || params || [];
      const deepCap = schema.manual_deep_max_cases;
      const frozen = schema.frozen !== false && schema.freeze_status !== "mismatch";
      // A generation verdict refers to one frozen version. Do not fall back to another version or auto mode.
      if (requestedVersion !== null && (schema.strategy !== code || !Number.isInteger(schema.version) ||
          String(schema.version) !== requestedVersion || !frozen || !deepCap || !ps.some((p) => !p.fixed))) {
        set(h("p.warn", { role: "status" }, "無法確認所選版本仍可手動調優，請回到策略生成核對最新狀態。"),
          h("a.btn", { href: "#/gen/" + encodeURIComponent(code) }, "返回策略生成"));
        root.scrollIntoView?.({ block: "start" });
        return;
      }
      schemaWorkers = schema.workers || [];
      history = (schema.batches || data.batches || []).slice();
      const start = h("input", { type: "date", value: schema.start, min: schema.start, max: schema.end });
      const end = h("input", { type: "date", value: schema.end, min: schema.start, max: schema.end });
      const modes = h("div.seg-btns", { role: "group", "aria-label": "調優方式" });
      let mode = openDeep && deepCap ? "manual_deep" : "auto";
      const maxCases = () => mode === "manual_deep" ? deepCap : schema.max_cases || 32;
      const timeframes = [...new Set(schema.timeframes?.length ? schema.timeframes : [schema.tf])];
      const tfChecks = timeframes.map((tf) => ({ tf, input: h("input", { type: "checkbox", checked: true }) }));
      const tfBox = h("div.optimize-tfs", null, h("span.small.muted", null, `策略目前週期：${schema.tf || "—"}；選擇執行週期`), tfChecks.map(({ tf, input }) => h("label", null, input, h("span.mono", null, tf))));
      const workers = schemaWorkers.filter((w) => w.enabled && w.research_enabled !== false);
      const workerStatus = { ready: "在線", checking: "檢查中", offline: "離線", ssh_online: "等待工作程式", incompatible: "待更新" };
      const worker = h("select", { "aria-label": "執行工作站" }, h("option", { value: "__mac__" }, "Mac（本機）"),
        workers.map((w) => h("option", { value: w.id }, `${w.hostname || w.host || w.id} · ${workerStatus[w.state] || "待確認"}`)));
      worker.value = (workers.find((w) => w.state === "ready") || workers[0])?.id || "__mac__";
      const workerNote = h("span.small.muted", null, "Windows 離線時，已指派的任務會留在該工作站的隊列。");
      const valueInputs = new Map();
      let total = 1n;
      const estimate = h("span.badge", { "aria-live": "polite" }, "基準 1 組");
      const list = h("div.optimize-params");
      for (const p of ps) {
        const fixed = !!p.fixed;
        const inp = fixed ? null : h("input", { type: "text", placeholder: p.choices ? p.choices.map(String).join(", ") : "例如 10, 14, 18", "aria-label": `${p.name} 候選值` });
        if (inp) valueInputs.set(p.name, { inp, p });
        list.appendChild(h("div.optimize-param", null,
          h("div.optimize-param-meta", null, h("code", null, p.name), h("span.muted.small", null, `預設 ${escText(p.default)} · 範圍 ${escText(p.choices ? p.choices.map(String).join("／") : p.lo) }${p.choices ? "" : ` 至 ${escText(p.hi)}`}${p.is_int ? " · 整數" : ""}`), fixed ? h("span.badge.idle", null, "固定·唯讀") : h("span.badge", null, "可調")),
          fixed ? h("input", { type: "text", value: escText(p.default), readOnly: true, "aria-label": `${p.name} 固定參數` }) : inp));
      }
      const status = h("div", { role: "status", class: "small muted", "aria-live": "polite" });
      const results = h("div.optimize-results");
      resultsTarget = results;
      const submit = h("button.btn.primary", { type: "button", disabled: !frozen }, frozen ? "比較候選參數" : "策略未凍結，無法回測");
      let submitting = false;
      // Persist the attempted request before POST so a retry after a reload can adopt its batch.
      const attemptKey = "fx.optimize.manual-deep." + code;
      let attempt;
      try { attempt = JSON.parse(sessionStorage.getItem(attemptKey)); } catch (_) { /* Storage may be unavailable. */ }
      function referenceFor(payload) {
        const values = Object.fromEntries(Object.entries(payload.values).map(([name, axis]) =>
          [name, axis.slice().sort((a, b) => Number(a) - Number(b))]));
        const key = JSON.stringify({ ...payload, values });
        if (attempt?.key !== key || !attempt.ref) {
          const words = crypto.getRandomValues(new Uint32Array(4));
          attempt = { key, ref: "deep-" + Array.from(words, (n) => n.toString(16).padStart(8, "0")).join("") };
          try { sessionStorage.setItem(attemptKey, JSON.stringify(attempt)); } catch (_) { /* Retain it in this panel. */ }
        }
        return attempt.ref;
      }
      const calc = () => {
        if (submitting) return;
        const limit = maxCases();
        submit.textContent = frozen ? "比較候選參數" : "策略未凍結，無法回測";
        const selected = tfChecks.filter((x) => x.input.checked).map((x) => x.tf);
        if (mode === "auto") {
          estimate.className = "badge"; estimate.textContent = `含基準最多 ${limit} 組`;
          const hasAlternatives = ps.some((p) => !p.fixed) || selected.some((tf) => tf !== schema.tf);
          status.textContent = hasAlternatives ? "自動模式會由系統探索已宣告的可調參數與週期。" : "此策略沒有可調參數或其他週期，無法產生候選組合。";
          submit.disabled = !frozen || !hasAlternatives || (tfChecks.length > 0 && !tfChecks.some((x) => x.input.checked)); return;
        }
        try {
          let combinations = 1n, baselineIncluded = selected.includes(schema.tf), anyInput = false;
          for (const { inp, p } of valueInputs.values()) {
            const vals = parseValues(inp.value, p);
            if (vals.length) { anyInput = true; combinations *= BigInt(vals.length); if (!vals.includes(p.default)) baselineIncluded = false; }
          }
          total = combinations * BigInt(selected.length) + (baselineIncluded ? 0n : 1n);
          estimate.className = "badge " + (total > limit ? "fault" : "ok");
          FX.fill(estimate, `含基準共 ${total} 組 / ${limit}`);
          status.textContent = !selected.length ? "至少選一個執行週期。" :
            total > limit ? "超過上限，請減少候選值或週期。" : total <= 1 ? "目前只有基準組，請增加候選值或選擇其他週期。" :
            mode === "manual_deep" ? `調參段額外研究，${total - 1n} 組候選與 1 組凍結預設基準。` :
            (anyInput ? "基準組會使用目前預設參數。" : "只比較不同週期下的預設參數。");
          if (mode === "manual_deep" && frozen) submit.textContent = `提交 ${total} 組深度回測`;
          submit.disabled = !frozen || !selected.length || total <= 1 || total > limit;
        } catch (e) { total = 0n; estimate.className = "badge fault"; estimate.textContent = "候選值有誤"; status.textContent = e.message; submit.disabled = true; }
      };
      const modeButtons = new Map();
      function syncMode() {
        list.hidden = mode === "auto";
        for (const [value, button] of modeButtons) {
          button.className = value === mode ? "on" : "";
          button.setAttribute("aria-pressed", String(value === mode));
        }
        calc();
      }
      for (const [value, label] of [["auto", "自動產生候選"], ["manual", "手動候選"], ["manual_deep", "手動深度"]]) {
        if (value === "manual_deep" && !deepCap) continue;
        const button = h("button", { type: "button", onclick: () => { mode = value; syncMode(); } }, label);
        modeButtons.set(value, button);
        modes.appendChild(button);
      }
      tfChecks.forEach((x) => x.input.addEventListener("change", calc));
      valueInputs.forEach(({ inp }) => inp.addEventListener("input", calc));
      syncMode();
      submit.addEventListener("click", async () => {
        if (submitting) return;
        let message;
        try {
          if (!start.reportValidity() || !end.reportValidity() || !start.value || !end.value || start.value >= end.value) {
            throw new Error("請選擇調參段內的有效起訖日期。");
          }
          const values = {};
          if (mode !== "auto") for (const [name, { inp, p }] of valueInputs) { const a = parseValues(inp.value, p); if (a.length) values[name] = a; }
          const selectedTfs = tfChecks.filter((x) => x.input.checked).map((x) => x.tf);
          if (tfChecks.length && !selectedTfs.length) throw new Error("至少選一個執行週期。");
          if (mode !== "auto" && (total > maxCases() || total <= 1)) return;
          const countText = mode === "auto" ? `最多 ${maxCases()} 組` : `${total} 組`;
          if (!window.confirm(`確認提交${mode === "manual_deep" ? "深度回測" : "探索回測"}？本次將回測${countText}候選參數，提交後會佔用算力排隊執行。`)) return;
          submitting = true;
          submit.disabled = true; status.textContent = "提交中…";
          const payload = { mode, start: start.value, end: end.value, worker: worker.value === "__mac__" ? null : worker.value };
          if (mode !== "auto" ? (selectedTfs.length !== 1 || selectedTfs[0] !== schema.tf) : (selectedTfs.length < tfChecks.length)) payload.timeframes = selectedTfs;
          if (mode !== "auto") payload.values = values;
          if (mode === "manual_deep") {
            payload.basis = "usd";
            payload.expected_version = schema.version;
            payload.expected_sheet_sha256 = schema.sheet_sha256;
            payload.expected_code_sha256 = schema.code_sha256;
            payload.client_ref = referenceFor(payload);
          }
          const out = await FX.post(API(code), payload);
          const batch = out.batch || out;
          const id = batch.id || out.batch_id;
          if (!id) throw new Error("提交成功，但 API 沒有返回批次 ID。");
          mergeHistory(batch);
          message = "批次已加入隊列。";
          await poll(id, results);
        } catch (e) { message = e.message; }
        finally {
          submitting = false;
          if (alive) { calc(); if (message) status.textContent = message; }
        }
      });
      const settings = h("section.optimize-settings", null,
        h("div.optimize-settings-title", null, h("b", null, "回測設定"), h("span.small.muted", null, `只使用調參段 · ${schema.symbol || ""} · ${schema.tf || ""}`)),
        h("div.optimize-settings-grid", null,
          h("label", null, "開始日", start), h("label", null, "結束日", end),
          h("div.optimize-settings-wide", null, tfBox),
          h("label.optimize-worker", null, "執行工作站", worker, workerNote),
          h("div.optimize-settings-wide.optimize-estimate", null, estimate)));
      const historyPanel = h("section.optimize-history");
      historyHost = historyPanel;
      renderHistory();
      set(h("p.small.muted", null, requestedVersion ? `v${schema.version} · ` : "",
        "比較候選參數與凍結預設值在調參段的回測成績。B 類正式選參、送篩與驗證進度請看",
        h("a", { href: "#/screen/" + encodeURIComponent(code) }, "策略篩選詳情"), "。"),
        modes,
        !ps.length ? FX.empty("沒有可調參數", "此策略沒有參數宣告。") : list,
        settings,
        h("div.toolbar.optimize-submit", null, submit, status), results,
        historyPanel);
      if (openDeep && mode === "manual_deep") root.scrollIntoView?.({ block: "start" });
      const latest = history.find((batch) => ACTIVE.includes(batch.status)) || history[0];
      if (requestedBatch || latest) poll(requestedBatch || latest.id, results);
    }
    let loadEpoch = 0;
    const load = () => {
      stop(); const epoch = ++loadEpoch;
      FX.fill(root, title(), FX.loading("讀取回測設定…"));
      FX.get(API(code)).then((d) => alive && epoch === loadEpoch && render(d)).catch((e) => alive && epoch === loadEpoch && error(e, load));
    };
    if (formal) {
      // Only the verified grid is reachable from screening. Never default to the latest experiment.
      resultsTarget = h("div", null, FX.loading("讀取正式調優批次…"));
      set(resultsTarget);
      poll(formal.id, resultsTarget);
    } else load();
    root.destroy = () => { alive = false; loadEpoch++; pollEpoch++; stop(); };
    return root;
  };
})();
