(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const PAGE_SIZE = 30;
  const REPAIR_BATCH_SIZE = 100;
  const REPAIR_LABELS = { available: "交給 Codex 整理", queued: "已排隊整理", running: "Codex 整理中",
    manual: "需人工補原稿", failed: "重試 Codex 整理", unavailable: "暫不可整理" };
  const TYPES = { main: "主策略", variant: "變體", sub: "子策略", unknown: "未分類" };
  const PLAN_COUNTS = { pending: "排隊中", running: "轉換中", done: "完成", waiting: "待處理",
    failed: "失敗", skipped: "跳過", cancelled: "已取消" };

  const CONVERSION = { ready: "可轉換", review: "原稿待核實", attention: "需處理", blocked: "等待資料", incomplete: "未完成轉換",
    none: "未轉換", failed: "轉換失敗", waiting: "待人工核實", running: "轉換中", done: "已轉換成功",
    stopped: "已取消或跳過", eliminated: "已淘汰", all: "全部" };

  function stage(idea) {
    if (idea.planStatus) return "running";
    if (!idea.code) return "none";
    const { outcome, state } = idea.conversion || {};
    if (["skipped", "cancelled"].includes(state)) return "stopped";
    if (state === "awaiting_ruling") return "waiting";
    return ["done", "failed", "running", "waiting", "eliminated"].includes(outcome) ? outcome : "none";
  }
  function sourceIssue(idea) {
    return idea.review_reason || (idea.complete === false ? "請核對原稿後重新掃描" : "");
  }
  function canRepair(repair) {
    return ["available", "failed"].includes(repair?.state) && typeof repair.id === "string" && /^[a-f0-9]{64}$/i.test(repair.id);
  }
  function qualified(idea) {
    return !sourceIssue(idea) && !idea.blocked && idea.generation_eligible === true && idea.sampling_eligible === true;
  }
  function conversionMatch(value, idea) {
    switch (value) {
      case "all": return true;
      case "ready": return !idea.code && !idea.planStatus && qualified(idea) && idea.mark !== "skip";
      case "repaired": return idea.repaired === true && conversionMatch("ready", idea);
      case "review": return Boolean(sourceIssue(idea));
      case "attention": return ["failed", "waiting"].includes(stage(idea)) && idea.mark !== "skip";
      case "blocked": return Boolean(idea.blocked);
      case "incomplete": return ["none", "failed", "waiting"].includes(stage(idea));
      default: return stage(idea) === value;
    }
  }

  function conversionBadge(idea) {
    if (idea.planStatus) return h("span.badge.run", null, PLAN_COUNTS[idea.planStatus]);
    const c = idea.conversion;
    if (!idea.code || !c) return null;
    if (stage(idea) === "stopped") return h("span.badge", null, c.label || "已停止");
    if (c.state === "awaiting_ruling") return h("span.badge.warn", null, "待裁定");
    if (c.outcome === "done") return h("span.badge.frozen", null, "已凍結（在策略庫）");
    if (c.outcome === "failed") return h("span.badge.warn", null, `轉換失敗：${c.label}`);
    if (c.outcome === "waiting") return h("span.badge.warn", null, c.label || "中斷待核實");
    if (c.outcome === "running") return h("span.badge.run", null, `轉換中：${c.label}`);
    if (c.outcome === "eliminated") return h("span.badge", { title: c.note || "" }, "已淘汰（要精調請到策略生成頁重跑）");
    return h("span.badge", null, "生成任務已不存在");
  }
  function lockReason(idea) {
    if (sourceIssue(idea)) return sourceIssue(idea);
    const st = stage(idea);
    return idea.blocked ? (idea.dependency?.label || "需外部數據（COT），暫不可生成")
      : !idea.code && !qualified(idea) ? "生成資格待確認"
      : st === "done" ? "已凍結在策略庫，不需要再轉換" : st === "running" ? "正在轉換中"
      : st === "waiting" ? "請到生成流程核對已有產物後再繼續"
      : st === "eliminated" ? "已淘汰；要精調請到策略生成頁手動重跑"
      : "";
  }

  function options(values, selected, name) {
    const field = h("select", { "aria-label": name }, Object.entries(values).map(([value, label]) =>
      h("option", { value }, label)));
    field.value = selected;
    return field;
  }

  function score(value) {
    return h("span.inbox-score", { title: "可轉換度", "aria-label": `可轉換度 ${value} 分` },
      h("meter", { min: "0", max: "100", value: String(value), "aria-hidden": "true" }),
      h("b.mono", null, value));
  }

  function strategyLink(code, section = "gen") {
    return h("a", { href: `#/${section}/${encodeURIComponent(code)}` }, code);
  }
  function flowLink(code, available, reason) {
    return available === true ? strategyLink(code)
      : code ? h("span.small.muted", null, `${code} · ${reason || "生成流程不可用"}`) : "—";
  }

  FX.views.inbox = function (main) {
    if (/^#\/inbox\/external(?:\?|$)/.test(location.hash)) return externalArtifacts(main);
    FX.setTitle("收件庫");
    let data, plan, ideas = [], page = 0, busy = false, alive = true;
    let catalogProblem = "", planProblem = "", catalogRead = 0, planRead = 0;
    let planDraft = null, updateToolControls = null;
    let filteredRepairIds = [], previewKey = null;
    const selected = new Set();
    const tally = {};
    const batchKeys = new Set();
    const summary = h("div.inbox-source-summary");
    const scanStatus = h("span.small.muted");
    const toolLine = h("span.small.muted.inbox-tool-line");
    const scanButton = h("button.btn.primary", { disabled: true, onclick: () => act(async () => {
      await FX.postGeneration(data, "/api/inbox/scan", {});
      page = 0;
      await refreshCatalog();
      return "收件掃描完成";
    }) }, "掃描收件");
    const notice = h("div", { role: "status", "aria-live": "polite" });
    const serviceNotice = h("div");
    const planBox = h("div"), lastPlan = h("div"), dropBox = h("div"), dropNotice = h("div");
    const catalog = h("section.panel.inbox-catalog", { "aria-label": "策略想法" });
    const preview = h("dialog.inbox-dialog", { "aria-label": "策略想法詳情" });
    const records = h("section.panel.inbox-records#inbox-records", { hidden: true, "aria-label": "收件紀錄" },
      h("div.inbox-records-head", null, h("h3", null, "收件統計"), scanStatus), summary, lastPlan, dropBox, toolLine);
    const recordsButton = h("button.btn", { type: "button", "aria-controls": "inbox-records", "aria-expanded": "false",
      onclick: () => {
        records.hidden = !records.hidden;
        recordsButton.setAttribute("aria-expanded", String(!records.hidden));
        if (!records.hidden) loadGen().catch(() => { toolLine.textContent = "生成工具設定待確認"; });
      } }, "收件紀錄");
    const heading = h("div.page-head", null, h("h2", null, "收件庫"),
      h("div.toolbar.inbox-nav", null, recordsButton, h("a.btn", { href: "#/inbox/external" }, "外部產物"),
        h("a.btn", { href: "#/gen" }, "策略生成")), scanButton);
    main.append(h("div.inbox-page", null, heading, serviceNotice, notice, dropNotice, records, planBox, catalog, preview));

    const search = h("input", { type: "search", placeholder: "搜尋想法、影片、標籤或原稿", "aria-label": "搜尋想法" });
    const type = options({ all: "全部類型", ...TYPES }, "all", "想法類型");
    const instrument = options({ all: "全部品種" }, "all", "品種");
    const mark = options({ all: "全部標記", none: "未標記", todo: "要做", maybe: "待定", skip: "不做" }, "all", "篩選標記");
    const conversion = options(CONVERSION, "ready", "篩選轉換狀態");
    const repairedOption = h("option", { value: "repaired" });
    const sort = options({ score: "可轉換度最高", title: "依想法名稱" }, "score", "排序");
    const result = h("div", null, FX.loading("正在讀取收件…"));
    const selectionText = h("span.small.muted");
    const batchMark = options({ todo: "要做", maybe: "待定", skip: "不做", clear: "清除標記" }, "todo", "批量標記");
    const markButton = h("button.btn", { onclick: () => setMarks([...selected], batchMark.value) }, "標記所選");
    const clearButton = h("button.btn", { onclick: () => { selected.clear(); renderRows(); } }, "取消勾選");
    const settingsBox = h("div");
    const configure = h("button.btn.primary", { onclick: showSettings }, "設定批量轉換");
    const more = h("div.inbox-filters#inbox-filters", { hidden: true }, type, mark, conversion, sort);
    const moreButton = h("button.btn.inbox-more", { type: "button", "aria-controls": "inbox-filters",
      "aria-expanded": "false", onclick: () => {
        more.hidden = !more.hidden;
        moreButton.setAttribute("aria-expanded", String(!more.hidden));
      } }, "篩選");
    const flash = h("div.inbox-filter-note", { hidden: true });
    const scopes = h("div.inbox-scopes", { role: "group", "aria-label": "想法清單" });
    const shortcuts = ["ready", "review", "attention", "all", "repaired"].map((key) => {
      const isRepaired = key === "repaired";
      const button = h("button.inbox-scope" + (isRepaired ? ".inbox-repaired-scope" : ""), { type: "button", hidden: isRepaired, onclick: () => {
        if (isRepaired) { resetFilters(key); return; }
        conversion.value = key;
        changeFilter();
      } });
      scopes.append(button);
      return { key, button };
    });
    const controls = h("div.inbox-controls", null, scopes, h("div.inbox-search", null, search, instrument, moreButton));
    const selectionBar = h("div.toolbar.inbox-selection", { hidden: true },
      selectionText, clearButton, batchMark, markButton, configure);
    const batchRepair = h("button.btn", { type: "button", disabled: true, onclick: () => {
      if (batchRepair.disabled || !window.confirm(`將目前篩選內的 ${filteredRepairIds.length} 份原稿交給 Codex 整理？同一份原稿只排一次，整理可能使用 Codex 額度。完成後仍需手動開始策略轉換。`)) return;
      submitRepairs(filteredRepairIds);
    } });
    const repairStatus = h("div.inbox-repair-status.small", { role: "status", hidden: true });
    const cancelRepair = h("button.btn", { type: "button", hidden: true, onclick: cancelQueuedRepairs }, "取消等候");
    const fileSummary = h("summary"), fileList = h("ul");
    const fileDetails = h("details", { hidden: true }, fileSummary, fileList);
    const reviews = h("div.inbox-reviews", { hidden: true },
      h("div.inbox-repair-intro", null, h("p", null,
        "原稿整理可能使用 Codex 額度。核對通過且符合資格的想法會列入「可轉換」，由你勾選開始生成。"), batchRepair),
      h("div.inbox-repair-progress", null, repairStatus, cancelRepair), fileDetails);
    catalog.append(controls, more, flash, reviews, selectionBar, settingsBox, result);
    function changeFilter() {
      page = 0;
      renderRows();
    }
    function resetFilters(scope) {
      search.value = "";
      type.value = instrument.value = mark.value = "all";
      sort.value = "score";
      conversion.value = scope;
      changeFilter();
    }
    for (const field of [search, type, instrument, mark, conversion, sort]) {
      field.addEventListener(field === search ? "input" : "change", changeFilter);
    }

    async function act(action) {
      if (busy || !alive || catalogProblem || planProblem) return;
      busy = true;
      syncControls();
      try {
        FX.clear(notice);
        const message = await action();
        if (message) notice.append(h("div.ok", null, message));
      } catch (e) {
        notice.append(FX.errorBox(e.message));
        if (e.status === 409 || e.status === 503) await Promise.allSettled([refreshPlan(), refreshCatalog()]);
      } finally {
        busy = false;
        syncControls();
      }
    }

    function convertibleKeys() {
      return [...selected].filter((key) => batchKeys.has(key));
    }

    function repairsCurrent() {
      return typeof data?.repairs?.revision === "string" && data.repairs.revision === plan?.repairs?.revision &&
        data.expected?.owner === plan.expected?.owner;
    }

    function repairDisabled() {
      return busy || !!catalogProblem || !!planProblem || !repairsCurrent();
    }

    function syncControls() {
      const waitingCatalog = data?.expected && plan?.expected && data.expected.owner !== plan.expected.owner;
      const problem = planProblem || catalogProblem || (waitingCatalog ? "正在重新核對收件清單…" : "");
      const blocked = busy || !!problem;
      scanButton.disabled = blocked || !data;
      markButton.disabled = blocked || !selected.size;
      const hasKeys = convertibleKeys().length > 0;
      const canSubmit = !blocked && plan && !plan.plan && hasKeys;
      configure.disabled = !canSubmit;
      for (const button of planBox.querySelectorAll(".inbox-plan-head button")) button.disabled = blocked;
      if (planDraft) {
        const before = planDraft.view?.expected, now = plan?.expected;
        const changed = before?.owner !== now?.owner || JSON.stringify(before?.plan) !== JSON.stringify(now?.plan) ||
          JSON.stringify(before?.queue) !== JSON.stringify(now?.queue);
        planDraft.submit.disabled = !canSubmit || changed;
        planDraft.note.textContent = changed ? "轉換設定或計劃已變更，請核對後重新開啟設定。" :
          !hasKeys ? "請先勾選可轉換的想法。" : "";
      }
      updateToolControls?.();
      const disableRepair = repairDisabled();
      batchRepair.disabled = disableRepair || !filteredRepairIds.length;
      cancelRepair.hidden = reviews.hidden || !(plan?.repairs?.queued > 0);
      cancelRepair.disabled = disableRepair || cancelRepair.hidden;
      for (const button of main.querySelectorAll("[data-submit-repair]")) button.disabled = disableRepair;
      renderRepairStatus(problem);
      if (serviceNotice.textContent !== problem) FX.fill(serviceNotice, problem ? h("div.warn", { role: "status" }, problem) : null);
      scopes.classList.toggle("is-stale", Boolean(problem));
    }

    async function refreshCatalog() {
      const read = ++catalogRead;
      try {
        const latest = await FX.get("/api/inbox");
        if (!alive || read !== catalogRead) return;
        catalogProblem = FX.generationProblem(latest);
        if (!catalogProblem || !data) data = latest;
        renderCatalog();
      } catch (e) {
        if (!alive || read !== catalogRead) return;
        catalogProblem = "無法更新收件清單，請稍後重試。";
        if (!data) FX.fill(result, FX.errorBox(e.message, refreshCatalog));
      }
      syncControls();
    }

    function renderCatalog() {
      const counts = data.counts || {};
      const invalid = (counts.empty || 0) + (counts.archived || 0) + (counts.not_packet || 0) + (counts.error || 0);
      const n = (v) => Number.isFinite(v) ? FX.num(v, 0) : "—";
      const valid = counts.packet ?? (counts.files == null ? undefined : counts.files - invalid);
      const stats = [["來源檔案", counts.files], ["有效交接包", valid], ["採用的代表檔", counts.groups],
        ["同來源其他檔案", counts.duplicates], ["策略想法", data.ideas.length],
        ["已導入生成", data.ideas.filter((idea) => idea.code).length],
        ["等待資料", data.ideas.filter((idea) => idea.blocked).length]];
      const compared = counts.same_text_as_rep + counts.different_text_from_rep === counts.duplicates;
      FX.fill(summary,
        h("dl.inbox-totals", null, stats.map(([label, count]) => h("div", null,
          h("dt", null, label), h("dd.mono", null, n(count))))),
        h("p", null, "每個影片 ID 選一份代表檔，沒有 ID 才按整理後文字的 SHA-256 前 10 碼分組。其餘檔案仍保留。",
          compared && counts.duplicates ? `與各組代表檔相比，${n(counts.same_text_as_rep)} 份文字相同，${n(counts.different_text_from_rep)} 份文字不同。` : ""),
        invalid ? h("p.small.muted", null, `未納入 ${n(invalid)} 份，包含空白、已歸檔、非交接包或無法讀取的檔案。`) : null);
      scanStatus.textContent = data.scanned_at ? "上次掃描 " + FX.fmtTime(data.scanned_at) : "尚未掃描";
      const previous = instrument.value;
      const symbols = new Set(data.ideas.filter((idea) => idea.instrument !== "other").map((idea) => idea.symbol).filter(Boolean));
      const choices = { all: "全部品種", ...Object.fromEntries([...symbols].sort().map((s) => [s, s])) };
      if (data.ideas.some((idea) => idea.instrument === "other")) choices.other = "非外匯素材";
      FX.fill(instrument, Object.entries(choices).map(([value, label]) => h("option", { value }, label)));
      instrument.value = Object.hasOwn(choices, previous) ? previous : "all";
      // 排進計劃後、尚未產生策略代號前，也應從可轉換清單移出。
      const pending = new Map((plan?.plan?.items || []).filter((item) =>
        item.status === "pending" || item.status === "running").map((item) => [item.key, item.status]));
      const previousPreview = preview.open ? ideas.find((idea) => idea.key === previewKey) : null;
      ideas = data.ideas.map((idea) => !idea.code && pending.has(idea.key)
        ? { ...idea, planStatus: pending.get(idea.key) } : idea);
      batchKeys.clear();
      const pickable = new Set();
      for (const idea of ideas) {
        if (lockReason(idea)) continue;
        pickable.add(idea.key);
        // 保留在「全部」手動重新導入已不存在的任務，首頁只列全新想法。
        if (idea.mark !== "skip" && idea.generation_eligible === true &&
            (!idea.code || idea.conversion?.outcome === "missing")) batchKeys.add(idea.key);
      }
      for (const key of selected) if (!pickable.has(key)) selected.delete(key);
      Object.keys(CONVERSION).forEach((name, i) => {
        tally[name] = ideas.filter((idea) => conversionMatch(name, idea)).length;
        conversion.options[i].textContent = `${CONVERSION[name]}（${tally[name]}）`;
      });
      tally.repaired = ideas.filter((idea) => conversionMatch("repaired", idea)).length;
      if (tally.repaired || conversion.value === "repaired") {
        repairedOption.textContent = `已整理可轉換（${tally.repaired}）`;
        repairedOption.hidden = !tally.repaired;
        if (!repairedOption.parentNode) conversion.append(repairedOption);
      } else if (repairedOption.parentNode) conversion.removeChild(repairedOption);
      renderRows();
      if (previousPreview) {
        const current = ideas.find((idea) => idea.key === previewKey);
        if (!current) preview.close();
        else if (sourceIssue(previousPreview) !== sourceIssue(current) ||
                 JSON.stringify(previousPreview.repair) !== JSON.stringify(current.repair)) showIdea(previewKey);
      }
    }

    function renderRepairStatus(problem) {
      if (reviews.hidden) return;
      let level = "idle";
      const lines = [];
      const snapshot = plan?.repairs;
      if (problem || !repairsCurrent()) {
        lines.push("原稿整理狀態待確認");
      } else {
        if (snapshot.running) lines.push(`Codex 正在整理 ${snapshot.running} 份原稿`);
        if (snapshot.queued) {
          lines.push(`${snapshot.queued} 份原稿等候整理`);
          if (plan.expected?.queue?.paused) lines.push("生成隊列已暫停，恢復後繼續整理");
        }
        if (lines.length) level = "run";
        const last = snapshot.last;
        if (last) {
          const label = { done: "最近整理完成", manual: "最近一份需人工補原稿", failed: "最近整理失敗" }[last.state];
          lines.push([label, last.message].filter(Boolean).join(" · "));
          if (level === "idle") level = { done: "ok", manual: "warn", failed: "fault" }[last.state] || "idle";
        }
      }
      const text = lines.join(" · ");
      repairStatus.hidden = !text;
      if (text !== repairStatus.textContent) FX.fill(repairStatus, FX.dot(level), h("span", null, text));
    }

    function repairControl(repair) {
      const actionable = canRepair(repair);
      const state = actionable || ["queued", "running", "manual"].includes(repair?.state) ? repair.state : "unavailable";
      const level = { queued: "idle", running: "run", manual: "warn", failed: "fault", unavailable: "idle" }[state];
      const button = h("button.btn", { type: "button", disabled: !actionable || repairDisabled(),
        "data-submit-repair": actionable, onclick: () => { if (!button.disabled) submitRepairs([repair.id]); } },
        level ? FX.dot(level) : null, REPAIR_LABELS[state]);
      let message = "";
      if (state === "manual") message = [repair.message, "補齊原稿後點「掃描收件」。"].filter(Boolean).join(" ");
      if (state === "failed") message = repair.message || "上次整理失敗，可重新排隊。";
      if (state === "unavailable") message = repair?.message || "整理資格待確認，可手動補齊後掃描收件。";
      return h("div.inbox-repair-control", null, button, message ? h("span.small.muted", null, message) : null);
    }

    async function submitRepairs(ids) {
      if (!ids.length || repairDisabled()) return;
      const view = data;
      if (preview.open) preview.close();
      await act(async () => {
        let accepted = 0, skipped = 0, snapshot;
        try {
          for (let start = 0; start < ids.length; start += REPAIR_BATCH_SIZE) {
            const response = await FX.postGeneration(view, "/api/inbox/repairs", { ids: ids.slice(start, start + REPAIR_BATCH_SIZE) });
            accepted += response.accepted;
            skipped += response.skipped;
            snapshot = response.repairs;
          }
        } catch (e) {
          if (accepted || skipped) throw Object.assign(
            new Error(`已排入 ${accepted} 份、略過 ${skipped} 份。其餘原稿的排隊結果待確認。${e.message}`), { status: e.status });
          throw e;
        } finally {
          await refreshAfterRepair(snapshot);
        }
        if (!accepted && skipped) return `這 ${skipped} 份原稿已有整理紀錄，本次已略過`;
        return `已將 ${accepted} 份原稿排入整理` + (skipped ? `，略過 ${skipped} 份` : "");
      });
    }

    function cancelQueuedRepairs() {
      if (cancelRepair.disabled || cancelRepair.hidden) return;
      const view = plan, snapshot = view.repairs;
      if (!window.confirm(`取消所有等候整理的 ${snapshot.queued} 份原稿？` + (snapshot.running ? "正在整理的原稿會繼續執行。" : ""))) return;
      act(async () => {
        const response = await FX.postGeneration(view, "/api/inbox/repairs/cancel", { revision: snapshot.revision });
        await refreshAfterRepair(response.repairs);
        return `已取消 ${response.cancelled} 份原稿的等候`;
      });
    }

    async function refreshAfterRepair(snapshot) {
      if (!alive) return;
      if (snapshot) plan = { ...plan, repairs: snapshot };
      await refreshCatalog();
      if (alive && !repairsCurrent()) await refreshPlan();
    }

    function renderReview(matching, term) {
      if (reviews.hidden) { filteredRepairIds = []; return 0; }
      // 沒讀出想法的檔案沒有品種、類型或標記，不能混入有這些條件的批次。
      const files = type.value === "all" && instrument.value === "all" && mark.value === "all"
        ? (data.unparsed_sources || []).filter((file) => !term ||
          [file.path, file.reason].some((value) => value?.toLowerCase().includes(term))) : [];
      const ids = new Set();
      for (const item of [...matching, ...files]) if (canRepair(item.repair)) ids.add(item.repair.id);
      filteredRepairIds = [...ids];
      batchRepair.hidden = !filteredRepairIds.length;
      batchRepair.textContent = `整理篩選內 ${filteredRepairIds.length} 份原稿`;
      fileDetails.hidden = !files.length;
      fileSummary.textContent = `另有 ${files.length} 份原稿讀不到想法`;
      FX.fill(fileList, files.map((file) => {
        const name = file.path.split(/[\\/]/).pop();
        return h("li.inbox-review-file", null, h("div.inbox-file-description", null,
          h("strong", { title: file.path }, name), h("span.small", null, file.reason)), repairControl(file.repair),
          file.path !== name ? h("span.small.muted.inbox-file-path", null, file.path) : null);
      }));
      return files.length;
    }

    function renderRows() {
      if (!data) return;
      const term = search.value.trim().toLowerCase();
      for (const { key, button } of shortcuts) {
        const hasSources = key === "review" && data.unparsed_sources?.length;
        const warning = key === "attention" || key === "review";
        button.hidden = key === "repaired" ? !tally.repaired : warning && !tally[key] && !hasSources && conversion.value !== key;
        button.setAttribute("aria-pressed", String(conversion.value === key));
        FX.fill(button, key !== "all" && key !== "repaired" && (tally[key] || hasSources) && !catalogProblem ? FX.dot(warning ? "warn" : "ok") : null,
          key === "repaired" ? "查看已整理" : CONVERSION[key], hasSources && !tally[key] ? null : h("b", null, FX.num(tally[key], 0)));
      }
      reviews.hidden = conversion.value !== "review";
      const matching = ideas.filter((idea) =>
        conversionMatch(conversion.value, idea) &&
        (type.value === "all" || idea.type === type.value) &&
        (instrument.value === "all" || (idea.instrument === "other" ? "other" : idea.symbol) === instrument.value) &&
        (mark.value === "all" ||
          (idea.mark || "none") === mark.value) &&
        (!term || [idea.name, idea.title, idea.key, idea.path, idea.dependency?.label, idea.review_reason, ...(idea.tags || [])]
          .filter(Boolean).some((value) => value.toLowerCase().includes(term))));
      matching.sort((a, b) => (sort.value === "score" ? b.score - a.score : 0) ||
        (a.name || a.title || a.key).localeCompare(b.name || b.title || b.key, "zh-Hant"));
      const pages = Math.max(1, Math.ceil(matching.length / PAGE_SIZE));
      page = Math.min(page, pages - 1);
      const rows = matching.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
      const fileCount = renderReview(matching, term);
      const filters = [type, mark, sort, conversion].filter((field) => field === conversion
        ? !shortcuts.some((entry) => field.value === entry.key) : field.value !== (field === sort ? "score" : "all"));
      const hasFilters = !!term || instrument.value !== "all" || filters.length > 0;
      flash.hidden = !hasFilters;
      FX.fill(flash, hasFilters ? [h("span.small.muted", null,
        [...filters.map((field) => field.options[field.selectedIndex]?.textContent), `符合 ${matching.length} 個想法`,
          fileCount ? `${fileCount} 份未解析原稿` : ""].filter(Boolean).join(" · ")),
        h("button.inbox-reset", { type: "button", onclick: () => resetFilters("ready") }, "重設篩選")] : null);
      selectionBar.hidden = !selected.size;
      const outside = selected.size - rows.filter((idea) => selected.has(idea.key)).length;
      const ready = convertibleKeys().length;
      selectionText.textContent = `已選 ${selected.size} 個` + (outside ? `（含本頁外 ${outside} 個）` : "") +
        (ready < selected.size ? ` · 可轉換 ${ready} 個` : "");
      clearButton.disabled = !selected.size;
      syncControls();
      if (!rows.length) {
        if (fileCount) {
          FX.clear(result);
          return;
        }
        if (!reviews.hidden) {
          FX.fill(result, FX.empty(hasFilters ? "沒有符合篩選的待核實原稿" : "目前沒有待核實的原稿",
            hasFilters ? "調整或重設篩選條件。" : "可到「可轉換」查看能開始生成的想法。"));
          return;
        }
        if (conversion.value === "repaired" && !hasFilters) {
          FX.fill(result, FX.empty("目前沒有已整理且可轉換的想法", "點「可轉換」查看其他想法。"));
          return;
        }
        const noReady = !hasFilters && conversion.value === "ready" && data.ideas.length;
        FX.fill(result, FX.empty(noReady ? "目前沒有可直接轉換的想法" : data.scanned_at ? "沒有符合的策略想法" : "尚未掃描收件",
          noReady ? "切到「全部」查看其他想法，或掃描新加入的材料。" : data.scanned_at ? "調整搜尋條件，或掃描新加入的材料。" : "點「掃描收件」建立清單。"));
        return;
      }
      const all = h("input", { type: "checkbox", "aria-label": "選取本頁所有想法" });
      const pickable = rows.filter((idea) => !lockReason(idea));
      all.disabled = !pickable.length;
      all.checked = pickable.length > 0 && pickable.every((idea) => selected.has(idea.key));
      all.indeterminate = !all.checked && pickable.some((idea) => selected.has(idea.key));
      all.addEventListener("change", () => {
        for (const idea of pickable) {
          if (all.checked) selected.add(idea.key);
          else selected.delete(idea.key);
        }
        renderRows();
        result.querySelector("thead input")?.focus();
      });
      const hasState = rows.some((idea) => idea.mark || idea.code || idea.planStatus || idea.changed || sourceIssue(idea));
      const table = h("table.grid.inbox-table" + (hasState ? "" : ".inbox-no-state"), null,
        h("thead", null, h("tr", null, h("th", null, all), h("th", null, "策略想法"),
          h("th", null, "試跑品種"), h("th", null, "類型"), h("th", null, reviews.hidden ? "標記／狀態" : "原稿整理"))),
        h("tbody", null, rows.map(row)));
      function movePage(delta) {
        page += delta;
        renderRows();
        catalog.scrollIntoView({ block: "start" });
        result.querySelector(".inbox-title")?.focus({ preventScroll: true });
      }
      const prev = h("button.btn", { onclick: () => movePage(-1) }, "上一頁");
      const next = h("button.btn", { onclick: () => movePage(1) }, "下一頁");
      prev.disabled = page === 0;
      next.disabled = page + 1 === pages;
      FX.fill(result, h("div.table-wrap", null, table), h("div.toolbar.inbox-pages", null, prev,
        h("span.small.muted", null, `第 ${page + 1} / ${pages} 頁`), next));
    }

    function row(idea) {
      const name = idea.name || idea.title || idea.key;
      const check = h("input", { type: "checkbox", "aria-label": `選取 ${name}` });
      if (stage(idea) === "failed") check.setAttribute("title", "轉換失敗：可批量標記，但不能批量轉換（請到策略生成頁重跑）");
      else if (!batchKeys.has(idea.key)) check.setAttribute("title", "只能標記，無法批量轉換");
      const locked = lockReason(idea);
      check.checked = selected.has(idea.key);
      if (locked) {
        check.disabled = true;
        check.checked = false;
        check.setAttribute("title", locked);
      }
      check.addEventListener("change", () => {
        if (check.checked) selected.add(idea.key);
        else selected.delete(idea.key);
        const index = [...result.querySelectorAll("tbody input")].indexOf(check);
        renderRows();
        result.querySelectorAll("tbody input")[index]?.focus();
      });
      const badge = conversionBadge(idea);
      const symbol = idea.instrument === "other" ? "非外匯素材" : idea.symbol || "待確認";
      return h("tr", { class: check.checked ? "is-selected" : "" }, h("td", null, check),
        h("td", null, h("button.inbox-title", { type: "button", title: name, onclick: () => showIdea(idea.key) }, name),
          sourceIssue(idea) || idea.blocked || (!idea.code && !idea.planStatus && locked)
            ? h("div.small.warn", { title: sourceIssue(idea) || idea.dependency?.reason || "" }, locked) : null),
        h("td.mono", null, symbol), h("td.small.muted", null, TYPES[idea.type] || TYPES.unknown),
        h("td.inbox-row-state", null, idea.mark ? h("span.badge", null, data.marks[idea.mark]) : null,
          badge, idea.code && idea.flow_available === true ? h("a", { href: "#/gen/" + encodeURIComponent(idea.code) }, "查看生成") :
            idea.code && (!badge || idea.flow_missing_reason) ? h("span.small.muted", null, idea.flow_missing_reason || "生成流程待確認") : null,
          idea.changed ? h("span.small.neg", null, "來源有更新") : null,
          sourceIssue(idea) ? repairControl(idea.repair) : null));
    }

    async function setMarks(keys, value) {
      await act(async () => {
        const r = await FX.postGeneration(data, "/api/inbox/mark", { keys, mark: value === "clear" ? null : value });
        for (const key of keys) selected.delete(key);
        await refreshCatalog();
        return `已更新 ${r.updated} 個標記`;
      });
    }

    function sourceSummary(idea) {
      const check = idea.source_check;
      const reason = sourceIssue(idea);
      if (!check && !reason) return null;
      const original = check?.instruments || [];
      const problem = FX.generationProblem(idea);
      const mismatch = original.length && idea.symbol && !original.includes(idea.symbol);
      return h("section.inbox-source-check", null,
        h("div", null, FX.dot(reason ? "warn" : "ok"),
          h("strong", null, reason ? "原稿待核實" : idea.repaired ? "整理稿核對通過，已保留原稿" : "原稿核對通過"),
          h("span.small.muted", null, check?.idea_id ? `${check.idea_id} · ` : "", TYPES[idea.type] || TYPES.unknown)),
        reason ? [h("p.warn", null, reason), repairControl(problem ? { state: "unavailable", message: problem } : idea.repair)] : null,
        idea.symbol ? h("p", { class: mismatch ? "inbox-trial-note" : "" },
          mismatch ? h("strong", null, FX.dot("warn"), "試跑品種不同") : null,
          original.length ? `原文提及 ${original.join("、")}` : "原文未辨識到指定品種",
          ` · 預設試跑 ${idea.symbol}`) : null);
    }

    function sourceCounts(check) {
      if (!check) return null;
      return h("div.inbox-counts", null, h("strong", null, "交接包清單核對"),
        h("table.grid.small", null,
          h("thead", null, h("tr", null, ["項目", "原稿標示", "清單列出"].map((label) => h("th", null, label)))),
          h("tbody", null, check.counts.map((item) => h("tr", null, h("td", null, item.name),
            h("td.mono", null, item.declared ?? "—"), h("td.mono", null, item.parsed ?? "—"))))),
        h("p.small.muted", null, `本想法有 ${check.rule_count} 條規則。`,
          check.parents?.length ? `另附 ${check.parents.join("、")} 的規則，分開列在來源稿。` : "",
          check.shared ? "各主想法已分開整理，共用說明保留在原稿。" : ""));
    }

    function excerpt(text, limit, label) {
      if (!text) return null;
      if (text.length <= limit) return h("p.inbox-description", null, text);
      const summary = text.slice(0, limit);
      return h("details.inbox-excerpt", null, h("summary", null,
        h("span", null, summary + "…"), h("span.small", null, label)), h("p.inbox-description", null, text));
    }

    async function showIdea(key) {
      previewKey = key;
      const contents = h("div", null, FX.loading());
      FX.fill(preview, h("div.inbox-dialog-bar", null,
        h("button.btn", { onclick: () => preview.close() }, "關閉")), contents);
      if (!preview.open) preview.showModal();
      try {
        const idea = await FX.get(`/api/inbox/idea?key=${encodeURIComponent(key)}`);
        const title = idea.name || idea.title || key;
        const parts = idea.score_parts.map((part) => h("tr", null, h("th", { scope: "row" }, part.name),
          h("td.mono", null, part.max ? `${part.points} / ${part.max}` : part.points), h("td", null, part.detail)));
        const duplicates = idea.dups.map((dup) => h("li", null, dup.rel,
          dup.same_content === true ? "（文字相同）" : dup.same_content === false ? "（文字不同）" : ""));
        const longName = title.length > 72;
        const prefix = title.split(/[：:]/, 1)[0];
        const heading = longName && prefix.length >= 14 && prefix.length <= 72 ? prefix :
          longName ? title.slice(0, 72) + "…" : title;
        const check = idea.source_check;
        FX.fill(contents, h("h2", null, heading),
          longName ? h("details", null, h("summary", null, "完整想法名稱"), h("p", null, title)) : null,
          sourceSummary(idea),
          idea.blocked ? h("div.warn", null, idea.dependency?.label || "需外部數據（COT），暫不可生成",
            h("div.small", null, idea.dependency?.reason || "必要 COT 數據目前不可用。")) : null,
          excerpt(check?.description, 135, "完整假設"),
          h("details", { open: !check }, h("summary", null, "來源稿預覽"), FX.md(idea.preview)),
          h("details", null, h("summary", null, "來源檔案與可轉換度"),
            idea.title && idea.title !== title ? h("p", null, idea.title) : null,
            idea.url ? h("a", { href: idea.url, target: "_blank", rel: "noopener noreferrer" }, "來源影片") : null,
            h("p.small.muted", null, idea.path, idea.version ? ` · v${idea.version}` : ""),
            duplicates.length ? [h("strong", null, `同一來源的其他檔案（${duplicates.length}）`), h("ul", null, duplicates)] : null,
            sourceCounts(check),
            idea.missing.length ? h("p.small.warn", null, idea.missing.join("、")) : null,
            h("div.toolbar", null, score(idea.score), h("span.small.muted", null, idea.tags.join(" · "))),
            h("div.table-wrap", null, h("table.grid", null, h("tbody", null, parts)))));
      } catch (e) {
        FX.fill(contents, FX.errorBox(e.message));
      }
    }

    // 生成工具：與策略生成頁共用同一份選擇
    async function loadGen() {
      const r = await FX.get("/api/gen");
      if (alive) toolLine.textContent = FX.genTool.summary(r.settings);
      return r;
    }

    function toolPicker() {
      const G = FX.genTool;
      const provider = h("select", { "aria-label": "生成工具" }, Object.entries(G.PROVIDER).map(([value, name]) =>
        h("option", { value }, name)));
      const roleSelects = Object.fromEntries(G.ROLES.map((role) => [role, h("select", { "aria-label": `${G.ROLE_LABEL[role]}用的工具` })]));
      const all = [provider, ...Object.values(roleSelects)];
      const status = h("div");
      let shown = null;
      const box = h("div.inbox-tool", null,
        h("div.inbox-fields", null, h("label", null, "生成工具", provider),
          ...G.ROLES.map((role) => h("label", null, G.ROLE_LABEL[role], roleSelects[role]))),
        status,
        h("p.small.muted", null, "與策略生成頁共用；更改後，之後開始的步驟都用新的選擇，進行中的步驟不受影響。"));

      function fillValues(view) {
        shown = view;
        const st = shown.settings || {};
        const problem = FX.generationProblem(shown);
        FX.fill(status, problem ? h("div.warn", { role: "status" }, problem) : null);
        const agents = st.agents || {};
        provider.value = st.provider || "";
        const supported = "agents" in st && "agent_roles" in st;
        G.ROLES.forEach((role) => {
          const select = roleSelects[role], chosen = (st.agent_roles || {})[role] || "";
          select.replaceChildren(...G.agentOptions(agents, chosen));
          select.value = chosen;
          select.parentElement.hidden = !supported;
        });
      }
      function syncPicker() {
        const changed = shown?.expected && plan?.expected && (shown.expected.owner !== plan.expected.owner ||
          JSON.stringify(shown.expected.queue) !== JSON.stringify(plan.expected.queue));
        if (changed) FX.fill(status, h("p.small.muted", { role: "status" }, "生成工具設定已變更，請重新開啟設定核對。"));
        const blocked = busy || changed || !!planProblem || !!catalogProblem || !!FX.generationProblem(shown);
        all.forEach((field) => { field.disabled = blocked; });
      }
      updateToolControls = syncPicker;
      async function save(path, body, okText) {
        await act(async () => {
          let result;
          try { result = await FX.postGeneration(shown, path, body); }
          catch (e) { if (shown) fillValues(shown); throw e; }
          const before = planDraft?.view?.expected, after = result.expected;
          // 表單內親自更改的工具可沿用；別人更換的計劃或設定仍須重新核對。
          if (before && after && before.owner === after.owner && JSON.stringify(before.plan) === JSON.stringify(after.plan) &&
              JSON.stringify(before.queue) === JSON.stringify(shown.expected?.queue)) {
            planDraft.view = { ...planDraft.view, expected: after };
          }
          shown = null;
          try { fillValues(await loadGen()); }
          catch (e) { FX.fill(status, FX.errorBox("工具設定已保存，請重新開啟設定核對。")); throw e; }
          if (after) await refreshPlan();
          return okText;
        });
      }
      provider.addEventListener("change", () => save("/api/gen/provider", { provider: provider.value }, "已切換生成工具"));
      G.ROLES.forEach((role) => roleSelects[role].addEventListener("change", () =>
        save("/api/gen/agents", { roles: Object.fromEntries(G.ROLES.map((r) => [r, roleSelects[r].value || null])) }, "已更新各步驟用的工具")));

      syncPicker();
      status.append(FX.loading());
      loadGen().then((r) => { fillValues(r); syncPicker(); }).catch((e) => {
        FX.fill(status, FX.errorBox(`讀不到生成工具設定：${e.message}（不影響提交計劃）`));
      });
      return box;
    }

    function showSettings() {
      const draft = { view: plan };
      const parallel = h("input", { type: "number", min: "1", max: String(data.max_parallel), value: String(data.max_parallel), required: true });
      const hours = h("input", { type: "text", placeholder: "例如 22:00-06:00" });
      const limit = h("input", { type: "number", min: "1", max: "1000", placeholder: "不限" });
      const windowHours = h("input", { type: "number", min: "1", max: "48", value: "5", required: true });
      const ruling = options({ ai: "AI 補完", manual: "由我裁定" }, "ai", "未決問題");
      const syms = data.symbols || [];
      const symbolMode = options({ original: "按原意（外匯、黃金照原文，其他用 EURUSD）",
        ...Object.fromEntries(syms.map((s) => [s, `全部用 ${s}`])),
        ...(syms.length > 1 ? { all: `${syms.join("、")} 各生成一份` } : {}) }, "original", "試跑品種");
      const autoFreeze = h("input", { type: "checkbox", checked: true });
      const autoResume = h("input", { type: "checkbox", checked: true });
      const submit = h("button.btn.primary", { type: "submit" }, "開始轉換");
      const note = h("span.small.muted", { role: "status" });
      const closeSettings = () => {
        FX.clear(settingsBox);
        planDraft = updateToolControls = null;
      };
      const form = h("form.inbox-settings", { onsubmit: (event) => {
        event.preventDefault();
        if (submit.disabled) return;
        act(async () => {
          const keys = convertibleKeys();
          if (!keys.length) throw new Error("請先選擇想法");
          await FX.postGeneration(draft.view, "/api/inbox/plan", { keys, settings: {
            parallel: parallel.valueAsNumber, hours: hours.value.trim() || null,
            window_limit: limit.value ? limit.valueAsNumber : null, window_hours: windowHours.valueAsNumber,
            ruling_mode: ruling.value, auto_freeze: autoFreeze.checked, auto_resume: autoResume.checked,
            symbol_mode: symbolMode.value,
          } });
          selected.clear();
          closeSettings();
          await refreshCatalog();
          await refreshPlan();
          return `已提交 ${keys.length} 個想法`;
        });
      } },
      h("div.inbox-fields", null, h("label", null, "同時轉換數", parallel), h("label", null, "未決問題", ruling),
        h("label", null, "試跑品種", symbolMode),
        h("label", null, "允許啟動時段（本機時間）", hours), h("label", null, "每窗口啟動上限", limit),
        h("label", null, "窗口時長（小時）", windowHours)),
      toolPicker(),
      h("div.toolbar", null, h("label", null, autoFreeze, " 通過後自動凍結"),
        h("label", null, autoResume, " 額度恢復後自動繼續")),
      h("div.toolbar", null, submit, h("button.btn", { type: "button", onclick: closeSettings }, "關閉設定"), note));
      planDraft = Object.assign(draft, { submit, note });
      FX.fill(settingsBox, form);
      syncControls();
      parallel.focus();
    }

    function planAction(action, view) {
      act(async () => {
        await FX.postGeneration(view, `/api/inbox/plan/${action}`, {});
        await refreshPlan();
        return { pause: "已暫停排入新任務", resume: "已繼續轉換計劃", cancel: "已取消轉換計劃" }[action];
      });
    }

    function renderPlan() {
      const view = plan;
      const current = view.plan || view.last;
      if (!current) { FX.clear(planBox); FX.clear(lastPlan); return; }
      const active = Boolean(plan.plan);
      const target = active ? planBox : lastPlan;
      FX.clear(active ? lastPlan : planBox);
      const completed = current.total - (current.counts.pending || 0) - (current.counts.running || 0);
      const text = Object.entries(PLAN_COUNTS).filter(([key]) => current.counts[key])
        .map(([key, label]) => `${label} ${current.counts[key]}`).join(" · ");
      const actions = active ? h("div.toolbar", null, current.state === "paused" || current.quota?.active
        ? h("button.btn", { onclick: () => planAction("resume", view) }, "繼續計劃")
        : h("button.btn", { onclick: () => planAction("pause", view) }, "暫停排入"),
      h("button.btn", { onclick: () => {
        if (window.confirm("取消計劃並停止仍在轉換的任務？")) planAction("cancel", view);
      } }, "取消計劃")) : null;
      const quota = active && current.quota?.active ? h("div.warn", null, current.quota.reason,
        current.settings.auto_resume && current.state === "running" && !current.quota.suspended && current.quota.resume_at
          ? ` · 預計 ${FX.fmtTime(current.quota.resume_at)} 恢復` : null) : null;
      const shortlist = current.items.filter((item) => item.code && data?.screen_list?.includes(item.code));
      const detail = h("div.table-wrap.inbox-plan-items");
      const items = h("details", { open: target.querySelector("details")?.open, ontoggle: fillPlanItems },
        h("summary", null, `轉換明細（${current.total}）`),
        current.id ? h("span.small.mono", { title: "計劃代號" }, current.id) : null, detail);
      function fillPlanItems() {
        if (!items.open || detail.firstChild) return;
        const byKey = new Map((data?.ideas || []).map((idea) => [idea.key, idea.name || idea.title]));
        const rows = current.items.map((item) => h("tr", null, h("td", null, byKey.get(item.key) || item.key,
            item.symbol ? h("span.small.muted", null, ` · ${item.symbol}`) : null),
          h("td", null, item.step_label || item.status_label),
          h("td", null, flowLink(item.code, item.flow_available, item.flow_missing_reason)),
          h("td", null, item.strategy_label || "—"), h("td.small.muted", null, item.note)));
        FX.fill(detail, h("table.grid", null,
          h("thead", null, h("tr", null, ["想法", "批次狀態", "策略代號", "策略現況", "備註"].map((label) => h("th", null, label)))),
          h("tbody", null, rows)));
      }
      fillPlanItems();
      FX.fill(target, h("section.panel.inbox-plan", null,
        h("div.inbox-plan-head", null, h("h3", null, active ? "轉換計劃" : "上次轉換計劃"),
          h("span.badge", null, { running: "進行中", paused: "已暫停", done: "已結束", cancelled: "已取消" }[current.state]), actions),
        active ? h("progress", { max: String(current.total), value: String(completed), "aria-label": "轉換進度" }) : null,
        h("p.small.muted", null, text),
        current.state === "paused" ? h("p.small.warn", null, `暫停原因：${current.pause_reason_label || "原因未記錄"}` + (current.batch ? `（${current.batch}）` : "")) : null,
        quota, active && current.gate ? h("p.small.muted", null, current.gate) : null,
        active && current.last_error ? FX.errorBox(current.last_error) : null, items,
        shortlist.length ? h("p.small.muted", null, `${shortlist.length} 個已凍結並列入待篩選`) : null));
    }

    const DROP_ACTIONS = {
      moved: "已搬入收件", unpacked: "已解包歸檔並刪除壓縮包", duplicate: "與收件已有檔重複，已刪除", ignored: "不認識的格式，未動",
      verify_failed: "複製後核對不一致，保留原檔", changed: "檔案仍在變動，稍後再搬", error: "搬移失敗，保留原檔",
      gave_up: "多次未能搬入，已停止重試", scanned: "已重新掃描收件", scan_deferred: "收件正在掃描，稍後再掃",
      planned: "已排進轉換計劃", plan_failed: "排進轉換計劃失敗",
    };
    function dropDetail(row) {
      if (row.action === "moved") return `→ ${row.rel || row.to}`;
      if (row.action === "unpacked") {
        return `共 ${row.members || 0} 份無遺漏：新歸檔 ${row.moved_count || 0} 份、重複跳過 ${row.duplicate_count || 0} 份` +
          (row.dest_dir ? ` → ${row.dest_dir}` : "");
      }
      if (row.action === "scanned") {
        const skipped = (row.skipped || []).map((x) => `${x.key}（${x.why}）`).join("、");
        const odd = (row.not_packets || []).length;
        return `${row.ideas || 0} 個想法，${(row.eligible || []).length} 個可轉換${skipped ? `；未排入：${skipped}` : ""}` +
          (odd ? `；${odd} 份不是交接包格式，沒有產生想法` : "");
      }
      if (row.action === "planned") return `${(row.keys || []).length} 個想法${row.created ? "（新建計劃）" : ""}` +
        ((row.blocked || []).length ? `；${row.blocked.length} 個暫不可生成` : "");
      return row.reason || "";
    }
    let renderedDrop = "", lastDropScan = null;
    async function refreshDrop() {
      const drop = await FX.get("/api/inbox/drop");
      if (!alive || (drop.generation_service && FX.generationProblem(drop))) return;
      const signature = JSON.stringify(drop);
      if (signature === renderedDrop) return;
      renderedDrop = signature;
      if (drop.enabled === false) { FX.clear(dropBox); FX.clear(dropNotice); return; }
      FX.fill(dropNotice, drop.last_error ? h("div.warn", { role: "status" }, FX.dot("warn"),
        "自動導入遇到問題，請打開「收件紀錄」查看。") : null);
      const recent = drop.recent || [];
      const scan = recent.find((row) => row.action === "scanned");
      if (scan && lastDropScan !== null && scan.at !== lastDropScan) refreshCatalog().catch(() => {});
      if (scan) lastDropScan = scan.at; else if (lastDropScan === null) lastDropScan = "";
      const rows = recent.slice(0, 15).map((row) => h("tr", null, h("td.small.mono", null, FX.fmtTime(row.at)),
        h("td", null, row.file || "—"), h("td", null, DROP_ACTIONS[row.action] || row.action),
        h("td.small.muted", null, dropDetail(row))));
      FX.fill(dropBox, h("section.panel.inbox-drop", null,
        h("details", { open: dropBox.querySelector("details")?.open },
          h("summary", null, "自動導入", h("span.small.muted", null, ` · 投遞資料夾 ${drop.drop_dir}`)),
          h("p.small.muted", null, "把交接包（Word、Markdown、純文字，或含交接包的 .zip 壓縮包）放進投遞資料夾，會自動核對搬進收件、無遺漏後刪掉投遞處的原檔，" +
            "重新整理清單，並把能轉換的新想法排進轉換計劃。"),
          drop.last_error ? FX.errorBox(drop.last_error) : null,
          rows.length ? h("div.table-wrap", null, h("table.grid", null,
            h("thead", null, h("tr", null, ["時間", "檔案", "處理", "說明"].map((label) => h("th", null, label)))),
            h("tbody", null, rows))) : h("p.small.muted", null, "還沒有處理紀錄。"))));
    }

    let renderedPlan = "", pollCount = 0;
    async function refreshPlan() {
      const read = ++planRead;
      const previous = plan?.plan;
      let latest;
      try { latest = await FX.get("/api/inbox/plan"); }
      catch (e) {
        if (!alive || read !== planRead) return;
        planProblem = "無法更新轉換計劃，請稍後重試。";
        syncControls();
        return;
      }
      if (!alive || read !== planRead) return;
      planProblem = FX.generationProblem(latest);
      if (!planProblem || !plan) plan = latest;
      if (++pollCount % 5 === 0 && !records.hidden) loadGen().catch(() => {});
      if (pollCount % 3 === 1) refreshDrop().catch(() => {});
      const signature = JSON.stringify([plan.plan || plan.last, plan.expected]);
      if (signature !== renderedPlan) {
        renderedPlan = signature;
        renderPlan();
      }
      syncControls();
      const progressChanged = previous?.id !== plan.plan?.id ||
        JSON.stringify(previous?.counts) !== JSON.stringify(plan.plan?.counts);
      const repairsChanged = plan.repairs?.revision !== data?.repairs?.revision;
      if (!planProblem && (catalogProblem || progressChanged || repairsChanged || data?.expected?.owner !== plan.expected?.owner)) {
        await refreshCatalog();
      }
    }

    let timer;
    async function poll() {
      try {
        await refreshPlan();
      } finally {
        if (alive) timer = setTimeout(poll, 4000);
      }
    }
    syncControls();
    refreshCatalog().finally(() => {
      if (alive) poll();
    });
    return { destroy() { alive = false; clearTimeout(timer); } };
  };

  // External artifacts are a separate, offline reference workflow. Keep the upload
  // form mounted while list and detail content changes so selected files survive.
  function externalArtifacts(main) {
    FX.setTitle("外部產物");
    let alive = true, busy = false, records = [], uploadMaxKb = null, uploadMaxFiles = null;
    let folderStrategies = [], folderTexts = new Map(), folderWarnings = [], validationRun = 0;
    let selectedId = new URLSearchParams(location.hash.split("?")[1] || "").get("id");
    const heading = h("div.page-head", null,
      h("div", null, h("h2", null, "外部產物"), h("div.sub", null, "上傳外部規則、筆記與研究材料供離線檢視；上傳內容不會直接執行。")),
      h("div.toolbar", null, h("a.btn", { href: "#/inbox" }, "收件庫"), h("a.btn.primary", { href: "#/inbox/external", "aria-current": "page" }, "外部產物")));
    const refLine = h("div.external-ref-line", null, "外部參照・單位 R・不參與排名");
    const notice = h("div", { role: "status", "aria-live": "polite" });
    const capabilities = h("details.panel.external-capabilities.external-upload", { "aria-label": "引擎能力目錄" },
      h("summary", null, "檢視本地引擎能力與依賴雜湊"));
    const capabilityContent = h("div.small.muted", null, "正在讀取本地引擎能力…");
    capabilities.append(capabilityContent);
    const uploadStatus = h("span.small.muted");
    const uploadMode = options({ legacy: "Manifest 套件（現有格式）", fxnext: "fx-next 研究交易 CSV／JSON" }, "legacy", "匯入格式");
    const fileInput = h("input", { type: "file", multiple: true, "aria-label": "選擇外部參照檔案" });
    const uploadForm = h("form.panel.external-upload", { onsubmit: (event) => {
      event.preventDefault(); upload();
    } },
      h("div", null, h("h3", null, "匯入外部資料"),
        h("p.small.muted", null, "選擇匯入格式。Manifest 套件依原流程驗證；fx-next 模式可選一個 canonical 交易檔，並可附 sidecar。資料只會傳送到本機平台。")),
      h("div.toolbar", null, uploadMode, fileInput, h("button.btn.primary", { type: "submit" }, "驗證並匯入")),
      uploadStatus);
    const validationResult = h("section.panel.external-detail", null, FX.empty("尚未執行策略驗證", "上傳 reviewed profile 的 rule.yaml 後，可在調參段用本機 M1 資料回測。"));
    const validationHistory = h("section.panel.external-list", null);
    const ruleFile = h("input", { type: "file", accept: ".yaml,.yml", "aria-label": "選擇 reviewed profile rule.yaml" });
    const validationMode = options({ "fx-next": "fx-next 相容後端撮合與結算", local: "本機預設撮合（不支援相對止損策略）" }, "fx-next", "撮合／結算模式");
    const validationTier = options({ normal: "normal tier", double: "double tier" }, "normal", "fx-next 成本 tier");
    const validationSegment = options({ tune: "完整調參段", custom: "調參段內自訂區間" }, "tune", "回測區間");
    const customStart = h("input", { type: "datetime-local", "aria-label": "自訂開始時間 UTC", hidden: true });
    const customEnd = h("input", { type: "datetime-local", "aria-label": "自訂結束時間 UTC", hidden: true });
    const customStartField = h("label.field", { hidden: true }, h("span", null, "自訂開始 UTC"), customStart);
    const customEndField = h("label.field", { hidden: true }, h("span", null, "自訂結束 UTC（不含）"), customEnd);
    const validationStatus = h("span.small.muted", { role: "status", "aria-live": "polite" });
    const validationSubmit = h("button.btn.primary", { type: "submit" }, "本機引擎驗證策略");
    const validationModeForm = h("form.panel.external-upload", { onsubmit: (event) => {
      event.preventDefault(); runExternalValidation();
    } },
      h("div", null, h("h3", null, "本機策略驗證"),
        h("p.small.muted", null, "上傳 translator 支援的 fx-next Golden H1 SMA rule.yaml；系統只用固定 translator，不會執行上傳程式碼。資料使用本機 EURUSD M1，調參段內回測並受分段守衛保護。")),
      h("div.toolbar", null, ruleFile, validationMode, validationTier, validationSegment,
        customStartField, customEndField, validationSubmit),
      validationStatus);
    // fx-next 原引擎：另一個引擎在獨立環境計算；結果只在本區塊顯示，不與本機結果混排。
    let engineBusy = false;
    const engineRuleFile = h("input", { type: "file", accept: ".yaml,.yml", "aria-label": "選擇 fx-next 規則 YAML" });
    const engineSymbol = options({ EURUSD: "EURUSD", XAUUSD: "XAUUSD" }, "EURUSD", "fx-next 原引擎品種");
    const engineTier = options({ normal: "normal tier", double: "double tier" }, "normal", "fx-next 原引擎成本 tier");
    const engineSegment = options({ tune: "完整調參段", custom: "調參段內自訂日期" }, "custom", "fx-next 原引擎回測區間");
    const engineStart = h("input", { type: "date", "aria-label": "fx-next 原引擎開始日 UTC", value: "2019-01-01" });
    const engineEnd = h("input", { type: "date", "aria-label": "fx-next 原引擎結束日 UTC（含）", value: "2019-12-31" });
    const engineStartField = h("label.field", null, h("span", null, "開始日 UTC"), engineStart);
    const engineEndField = h("label.field", null, h("span", null, "結束日 UTC（含）"), engineEnd);
    const engineReady = h("div.small", { role: "status", "aria-live": "polite" }, "正在檢查 fx-next 原引擎環境…");
    const engineStatus = h("span.small.muted", { role: "status", "aria-live": "polite" });
    const engineSubmit = h("button.btn.primary", { type: "submit" }, "用 fx-next 原引擎回測");
    const engineForm = h("form.panel.external-upload.external-engine", { onsubmit: (event) => {
      event.preventDefault(); runEngineValidation();
    } },
      h("div", null, h("h3", null, "fx-next 原引擎（另一引擎）"),
        h("p.small.muted", null, "直接用 fx-next 自己的引擎跑它的 YAML 規則，適合本機引擎做不到的策略（多持倉、加倉、週線月線、各類掛單）。只用調參段數據；結果只在下方獨立區塊顯示，不與本機結果混排，不進篩選排名，也不進影子盤。")),
      engineReady,
      h("div.toolbar", null, engineRuleFile, engineSymbol, engineTier, engineSegment, engineStartField, engineEndField, engineSubmit),
      engineStatus);
    const engineResult = h("section.panel.external-detail.external-engine", null,
      FX.empty("尚未用 fx-next 原引擎回測", "結果會標明是另一引擎計算，不與本機結果混排。"));
    const engineHistory = h("section.panel.external-list.external-engine", null);
    const folderInput = h("input", { type: "file", webkitdirectory: "", directory: "", multiple: true,
      "aria-label": "選擇外部策略資料夾" });
    const folderPreviewStatus = h("span.small.muted", { role: "status", "aria-live": "polite" });
    const folderPreviewButton = h("button.btn", { type: "button", onclick: previewFolder }, "掃描資料夾");
    const folderRunButton = h("button.btn.primary", { type: "button", disabled: true, onclick: runFolderValidations }, "驗證勾選策略");
    const folderPreview = h("div.external-folder-preview", null, FX.empty("尚未掃描策略資料夾", "資料夾只會讀取 YAML、依賴清單與其他小型設定文字；行情及二進位檔不會讀取。"));
    const folderForm = h("section.panel.external-upload", null,
      h("div", null, h("h3", null, "批次預覽外部策略資料夾"),
        h("p.small.muted", null, "掃描整個資料夾並顯示每個策略的組件與依賴。只有就緒策略可以勾選；送驗時沿用上方模式與區間。")),
      h("div.toolbar", null, folderInput, folderPreviewButton, folderRunButton, folderPreviewStatus), folderPreview);
    const list = h("section.panel.external-list", null);
    const detail = h("section.panel.external-detail", null, FX.empty("選擇一筆外部參照", "匯入後可在此查看清單與驗證結果。"));
    main.append(heading, refLine, notice, capabilities, uploadForm, validationModeForm, folderForm, validationHistory, validationResult,
      engineForm, engineHistory, engineResult, list, detail);
    engineSegment.addEventListener("change", () => {
      engineStartField.hidden = engineEndField.hidden = engineSegment.value !== "custom";
    });
    validationMode.addEventListener("change", () => {
      validationTier.hidden = validationMode.value !== "fx-next";
      validationTier.disabled = validationMode.value !== "fx-next";
    });
    validationSegment.addEventListener("change", () => {
      const custom = validationSegment.value === "custom";
      customStartField.hidden = customEndField.hidden = !custom;
      customStart.hidden = customEnd.hidden = !custom;
      customStart.required = customEnd.required = custom;
    });
    function fmtNumber(value, digits = 3) {
      const n = Number(value);
      return Number.isFinite(n) ? n.toFixed(digits) : "—";
    }
    function fmtPrice(value) {
      const n = Number(value);
      return Number.isFinite(n) ? n.toFixed(5) : "—";
    }
    function renderValidationResult(result) {
      const trades = arr(result.trades), summary = result.summary || {};
      const modeText = result.mode === "fx-next" ? `fx-next · ${result.tier}` : "本機預設";
      const tradeTable = trades.length ? h("div.table-wrap", null, h("table.grid.external-table", null,
        h("thead", null, h("tr", null, ...["#", "方向", "進場時間 UTC", "出場時間 UTC", "進場價", "出場價", "出場原因", "點差成本 pips", "成本 USD", "滑點 pips", "滑點 USD", "Swap pips（有符號）", "Swap USD（有符號）", "淨盈虧 USD", "淨 R"].map((x) => h("th", null, x)))),
        h("tbody", null, trades.map((trade) => h("tr", null,
          h("td.mono", null, trade.number), h("td", null, trade.direction || "—"),
          h("td.mono", null, trade.entry_time || "—"), h("td.mono", null, trade.exit_time || "—"),
          h("td.mono", null, fmtPrice(trade.entry_price)), h("td.mono", null, fmtPrice(trade.exit_price)),
          h("td", null, trade.exit_reason || "—"), h("td.mono", null, fmtNumber(result.mode === "fx-next"
            ? trade.extra_spread_cost_pips : Number(trade.entry_spread_pips || 0) + Number(trade.exit_spread_pips || 0), 4)),
          h("td.mono", null, fmtNumber(trade.cost_usd, 2)),
          h("td.mono", null, fmtNumber(trade.slippage_pips, 4)), h("td.mono", null, fmtNumber(trade.slippage_usd, 2)),
          h("td.mono", null, fmtNumber(trade.swap_pips, 4)), h("td.mono", null, fmtNumber(trade.swap_usd, 2)),
          h("td.mono", null, fmtNumber(trade.pnl_usd, 2)),
          h("td.mono", null, fmtNumber(trade.net_r, 6)))))))
        : FX.empty("此區間沒有成交", "可以檢查資料涵蓋與規則訊號。" );
      FX.fill(validationResult,
        h("div.external-detail-head", null, h("div", null, h("h3", null, "本機策略驗證結果"),
          h("div.small.muted", null, `${modeText} · ${result.symbol} ${result.timeframe} · ${result.segment} · ${result.start} 至 ${result.end}`)),
          h("span.badge.ok", null, "已記錄")),
        h("div.external-categories", null,
          h("div.inbox-stat", null, h("span.small.muted", null, "成交筆數"), h("b.mono", null, result.trade_count ?? trades.length)),
          h("div.inbox-stat", null, h("span.small.muted", null, "總淨 R"), h("b.mono", null, fmtNumber(result.net_r_total, 4))),
          h("div.inbox-stat", null, h("span.small.muted", null, "總成本 USD"), h("b.mono", null, fmtNumber(summary.cost_usd_total, 2))),
          h("div.inbox-stat", null, h("span.small.muted", null, "最終餘額 USD"), h("b.mono", null, fmtNumber(summary.balance, 2)))),
        result.source_name || result.source_path ? h("p.small.muted", null,
          `來源策略 ${result.source_name || "未命名"}${result.source_path ? ` · ${result.source_path}` : ""}`) : null,
        h("p.small.muted", null, `驗證 ID ${result.id} · profile ${result.profile_id} · rule SHA-256 ${result.rule_sha256}`),
        h("p.small.muted", null, `逐筆淨 R = 本機引擎淨盈虧 ÷ 初始止損風險。fx-next 的 2 pip Ask floor 直接反映在成交價；點差成本 pips 只列本機進出場點差或 fx-next double 加收。價格五位小數、成本 pip 四位、淨 R 六位。`),
        tradeTable,
        h("details", null, h("summary", null, "回測參數與成本明細欄位"), h("pre.external-manifest", null, JSON.stringify({ params: result.params, limitations: result.limitations }, null, 2))));
    }
    async function loadValidationHistory() {
      try {
        const payload = await FX.get("/api/external-validation");
        if (!alive) return;
        const all = arr(payload.validations);
        const rows = all.filter((row) => row.mode !== "fx-next-engine");
        renderEngineHistory(all.filter((row) => row.mode === "fx-next-engine"));
        FX.fill(validationHistory, h("h3", null, "最近本機驗證"), rows.length
          ? h("div.table-wrap", null, h("table.grid.external-table", null,
            h("thead", null, h("tr", null, ...["時間", "來源策略", "資料夾路徑", "模式／tier", "品種週期", "成交", "總淨 R", "狀態"].map((x) => h("th", null, x)))),
            h("tbody", null, rows.map((row) => h("tr", null,
              h("td", null, row.created_at ? FX.fmtTime(row.created_at) : "—"),
              h("td", null, row.source_name || "—"), h("td.mono", null, row.source_path || "—"),
              h("td", null, `${row.mode === "fx-next" ? "fx-next" : "本機預設"} · ${row.tier || "—"}`),
              h("td", null, `${row.symbol || "—"} ${row.timeframe || ""}`), h("td.mono", null, row.trade_count ?? 0),
              h("td.mono", null, fmtNumber(row.net_r_total, 4)),
              h("td", null, h("button.btn", { type: "button", onclick: () => loadValidation(row.id) }, "查看")))))))
          : FX.empty("沒有已保存的策略驗證", "完成一次本機引擎回測後，模式與 tier 會保存在這裡。"));
      } catch (error) {
        if (alive) FX.fill(validationHistory, h("h3", null, "最近本機驗證"), h("p.small.muted", null, `無法載入記錄：${error.message || error}`));
      }
    }
    function renderEngineHistory(rows) {
      FX.fill(engineHistory, h("h3", null, "fx-next 原引擎記錄（另一引擎）"), rows.length
        ? h("div.table-wrap", null, h("table.grid.external-table", null,
          h("thead", null, h("tr", null, ...["時間", "品種", "tier", "區間", "成交", "總結果 R", ""].map((x) => h("th", null, x)))),
          h("tbody", null, rows.map((row) => h("tr", null,
            h("td", null, row.created_at ? FX.fmtTime(row.created_at) : "—"),
            h("td", null, row.symbol || "—"), h("td", null, row.tier || "—"), h("td", null, row.segment === "tune" ? "完整調參段" : "調參段內自訂"),
            h("td.mono", null, row.trade_count ?? 0), h("td.mono", null, fmtNumber(row.net_r_total, 4)),
            h("td", null, h("button.btn", { type: "button", onclick: () => loadEngineValidation(row.id) }, "查看")))))))
        : FX.empty("沒有 fx-next 原引擎記錄", "上傳 fx-next 規則 YAML 後，結果會保存在這裡。"));
    }
    function renderEngineResult(result) {
      const trades = arr(result.trades), runs = arr(result.runs), fp = result.fingerprints || {};
      const tradeTable = trades.length ? h("div.table-wrap", null, h("table.grid.external-table", null,
        h("thead", null, h("tr", null, ...["#", "版本", "方向", "進場時間 UTC", "進場價", "初始止蝕", "出場時間 UTC", "出場價", "出場原因", "點差 pips", "滑點 pips", "隔夜利息 pips", "結果 R", "持倉編號／同時持倉"].map((x) => h("th", null, x)))),
        h("tbody", null, trades.map((t) => h("tr", null,
          h("td.mono", null, t.number), h("td.mono", null, t.version || "—"), h("td", null, t.direction || "—"),
          h("td.mono", null, t.entry_time || "—"), h("td.mono", null, fmtPrice(t.entry_price)), h("td.mono", null, fmtPrice(t.initial_stop)),
          h("td.mono", null, t.exit_time || "—"), h("td.mono", null, fmtPrice(t.exit_price)), h("td", null, t.exit_reason || "—"),
          h("td.mono", null, fmtNumber(t.spread_pips, 4)), h("td.mono", null, fmtNumber(t.slippage_pips, 4)),
          h("td.mono", null, fmtNumber(t.swap_pips, 4)), h("td.mono", null, t.r_text ?? fmtNumber(t.net_r, 6)),
          h("td.mono", null, `${t.seq ?? 1}／${t.concurrency ?? 1}`))))))
        : FX.empty("此區間沒有成交", "可以檢查規則訊號與區間。");
      FX.fill(engineResult,
        h("div.external-detail-head", null, h("div", null, h("h3", null, "fx-next 原引擎結果"),
          h("div.small.muted", null, `${result.symbol} · ${result.tier} · ${result.start} 至 ${result.end}（含）· 規則 ${result.family || "—"}`)),
          h("span.badge.warn", null, "另一引擎・不與本機結果混排")),
        h("div.external-categories", null,
          h("div.inbox-stat", null, h("span.small.muted", null, "成交筆數"), h("b.mono", null, result.trade_count ?? trades.length)),
          h("div.inbox-stat", null, h("span.small.muted", null, "總結果 R"), h("b.mono", null, fmtNumber(result.net_r_total, 4))),
          h("div.inbox-stat", null, h("span.small.muted", null, "版本數"), h("b.mono", null, runs.length)),
          h("div.inbox-stat", null, h("span.small.muted", null, "耗時 秒"), h("b.mono", null, fmtNumber(result.worker?.elapsed_s, 1)))),
        h("p.small.muted", null, `記錄 ${result.id} · 規則 SHA-256 ${fp.rule_sha256 || result.rule_sha256 || "—"}`),
        h("p.small.muted", null, `fx-next 代碼指紋 ${fp.upstream?.git_head || fp.upstream?.src_tree_sha256 || "—"} · 依賴鎖定檔 SHA-256 ${fp.lock_sha256 || "—"}`),
        h("ul.small.muted", null, arr(result.limitations).map((x) => h("li", null, x))),
        tradeTable,
        h("details", null, h("summary", null, "各版本統計與指紋明細"), h("pre.external-manifest", null,
          JSON.stringify({ runs, fingerprints: fp, worker: result.worker }, null, 2))));
    }
    async function loadEngineValidation(id) {
      try { renderEngineResult(await FX.get(`/api/external-validation/${encodeURIComponent(id)}`)); }
      catch (error) { showError(engineResult, error, () => loadEngineValidation(id)); }
    }
    async function loadEngineStatus() {
      try {
        const state = await FX.get("/api/external-validation/fx-next-engine");
        if (!alive) return;
        if (state.ready) {
          engineReady.textContent = "fx-next 原引擎環境已就緒。";
          engineReady.className = "small muted";
        } else {
          FX.fill(engineReady, h("div.warn", null, "fx-next 原引擎暫時不能用：", h("ul", null, arr(state.problems).map((x) => h("li", null, x)))));
        }
        engineSubmit.disabled = !state.ready;
      } catch (error) {
        if (alive) engineReady.textContent = `無法檢查 fx-next 原引擎環境：${error.message || error}`;
      }
    }
    async function runEngineValidation() {
      if (engineBusy) return;
      const file = engineRuleFile.files?.[0];
      if (!file) { engineStatus.textContent = "請選擇 fx-next 規則 YAML。"; return; }
      if (file.size > 256 * 1024) { engineStatus.textContent = "規則 YAML 超過 256 KB。"; return; }
      if (engineSegment.value === "custom" && (!engineStart.value || !engineEnd.value)) {
        engineStatus.textContent = "請輸入完整的開始日與結束日。"; return;
      }
      engineBusy = true; engineSubmit.disabled = true;
      engineStatus.textContent = "正在用 fx-next 原引擎回測（較長區間可能需要數分鐘）…";
      try {
        const payload = { mode: "fx-next-engine", rule_yaml: await file.text(), symbol: engineSymbol.value,
          tier: engineTier.value, segment: engineSegment.value, source_name: file.name };
        if (engineSegment.value === "custom") { payload.start = engineStart.value; payload.end = engineEnd.value; }
        const result = await FX.post("/api/external-validation", payload);
        if (!alive) return;
        engineStatus.textContent = `完成並已保存 · 另一引擎 · ${result.trade_count} 筆 · 總結果 R ${fmtNumber(result.net_r_total, 4)}`;
        renderEngineResult(result);
        await loadValidationHistory();
      } catch (error) {
        if (alive) engineStatus.textContent = `回測未完成：${error.message || error}`;
      } finally { engineBusy = false; if (alive) engineSubmit.disabled = false; }
    }
    async function loadValidation(id) {
      try { renderValidationResult(await FX.get(`/api/external-validation/${encodeURIComponent(id)}`)); }
      catch (error) { showError(validationResult, error, () => loadValidation(id)); }
    }
    async function runExternalValidation() {
      if (busy) return;
      const file = ruleFile.files?.[0];
      if (!file) { validationStatus.textContent = "請選擇 reviewed profile 的 rule.yaml。"; return; }
      if (file.size > 256 * 1024) { validationStatus.textContent = "rule.yaml 超過 256 KB。"; return; }
      if (validationSegment.value === "custom" && (!customStart.value || !customEnd.value)) {
        validationStatus.textContent = "請輸入完整的自訂起訖日期。"; return;
      }
      busy = true; validationSubmit.disabled = true;
      validationStatus.textContent = "正在載入本機 M1 並執行回測…";
      try {
        const payload = { rule_yaml: await file.text(), mode: validationMode.value, tier: validationTier.value,
          segment: validationSegment.value };
        if (validationSegment.value === "custom") {
          payload.start = `${customStart.value}:00Z`;
          payload.end = `${customEnd.value}:00Z`;
        }
        const result = await FX.post("/api/external-validation", payload);
        if (!alive) return;
        validationStatus.textContent = `完成並已保存 · ${result.mode === "fx-next" ? `fx-next ${result.tier}` : "本機預設"} · ${result.trade_count} 筆 · 淨 R ${fmtNumber(result.net_r_total, 4)}`;
        renderValidationResult(result);
        await loadValidationHistory();
      } catch (error) {
        if (alive) validationStatus.textContent = `驗證未完成：${error.message || error}`;
      } finally { busy = false; if (alive) validationSubmit.disabled = false; }
    }
    // Only small, human-authored config/dependency files are read. All other
    // entries are sent as paths so the server can report missing components.
    function isFolderTextFile(file) {
      const name = file.name.toLowerCase();
      return /\.(ya?ml)$/.test(name) || ["dependencies.json", "組件依賴.json", "依賴.json"].includes(name);
    }
    async function previewFolder() {
      if (busy) return;
      const files = [...(folderInput.files || [])];
      if (!files.length) { folderPreviewStatus.textContent = "請先選擇策略資料夾。"; return; }
      if (files.length > 4096) { folderPreviewStatus.textContent = "資料夾超過 4,096 個檔案；請選擇較小的子資料夾。"; return; }
      const readableFiles = files.filter(isFolderTextFile);
      if (readableFiles.some((file) => file.size > 256 * 1024) ||
          readableFiles.reduce((total, file) => total + file.size, 0) > 4 * 1024 * 1024) {
        folderPreviewStatus.textContent = "YAML／依賴文字超過單檔 256 KiB 或合計 4 MiB 限制；請選擇較小的子資料夾。"; return;
      }
      busy = true; folderInput.disabled = true; folderPreviewButton.disabled = true; folderRunButton.disabled = true;
      folderPreviewStatus.textContent = `正在掃描 ${files.length} 個路徑…`;
      try {
        const entries = [];
        const readWarnings = [];
        const orderedFiles = [...files].sort((a, b) => Number(isFolderTextFile(b)) - Number(isFolderTextFile(a)));
        for (const file of orderedFiles) {
          const path = file.webkitRelativePath || file.name;
          if (!isFolderTextFile(file)) {
            entries.push({ path }); continue;
          }
          try {
            const text = await file.text();
            // Binary content mislabeled with a text extension is not uploaded.
            if (text.includes("\u0000")) {
              entries.push({ path });
              readWarnings.push(`${path} 含二進位內容，未讀取。`);
              continue;
            }
            folderTexts.set(path, text);
            entries.push({ path, text });
          } catch (error) {
            entries.push({ path });
            readWarnings.push(`${path} 讀取失敗：${error.message || error}`);
          }
        }
        folderTexts = new Map(entries.filter((entry) => typeof entry.text === "string").map((entry) => [entry.path, entry.text]));
        const response = await FX.post("/api/external-validation/preview", { files: entries });
        if (!alive) return;
        folderStrategies = arr(response.strategies).map((strategy) => ({ ...strategy, selected: false, state: "待驗證" }));
        folderWarnings = [...arr(response.warnings), ...readWarnings];
        renderFolderPreview();
        folderPreviewStatus.textContent = `找到 ${folderStrategies.length} 個策略；就緒 ${folderStrategies.filter((item) => item.ready).length} 個。`;
      } catch (error) {
        if (alive) {
          folderStrategies = [];
          folderWarnings = [`資料夾預覽失敗：${error.message || error}`];
          folderPreviewStatus.textContent = "資料夾掃描失敗。";
        }
      } finally { busy = false; if (alive) { folderInput.disabled = false; folderPreviewButton.disabled = false; renderFolderPreview(); } }
    }
    function renderFolderPreview() {
      const statuses = { ok: "就緒", ready: "就緒", supported: "受支援", mapped: "已對應", provided: "已提供",
        "source-reference": "來源參照（非執行依賴）", unknown: "未知／未確認", invalid: "格式無效",
        mismatch: "不匹配", missing: "缺少", unsupported: "不支援", failed: "失敗", warning: "注意" };
      const strategyCards = folderStrategies.map((strategy) => {
        const pick = h("input", { type: "checkbox", "aria-label": `選取 ${strategy.name || strategy.path}` });
        pick.checked = strategy.selected;
        pick.disabled = !strategy.ready || busy;
        pick.addEventListener("change", () => {
          strategy.selected = pick.checked;
          folderRunButton.disabled = !folderStrategies.some((item) => item.ready && item.selected) || busy;
        });
        const modules = arr(strategy.modules).map((module) => h("li", null,
          h("b", null, module.name || "組件"), ` · ${statuses[module.status] || module.status || "未知"}`,
          module.detail ? `：${module.detail}` : ""));
        return h("article.external-strategy-card", null,
          h("div.external-detail-head", null, h("div", null, h("h4", null, strategy.name || strategy.path),
            h("div.small.muted.mono", null, strategy.path || "（未提供路徑）")),
            strategy.ready ? h("label", null, pick, " 可送驗") : h("span.badge.warn", null, "不可送驗")),
          modules.length ? h("ul", null, modules) : h("p.small.muted", null, "未提供組件資訊。"),
          arr(strategy.missing).length ? h("p.neg", null, "缺少依賴：", arr(strategy.missing).join("、")) : null,
          strategy.reason ? h("p.small.muted", null, `原因：${strategy.reason}`) : null,
          h("p.small.muted", null, `送驗狀態：${strategy.state || "待驗證"}`),
          strategy.validationId ? h("button.btn", { type: "button", onclick: async () => {
            await loadValidation(strategy.validationId);
            validationResult.scrollIntoView?.({ behavior: "smooth", block: "start" });
          } }, "查看此策略結果") : null);
      });
      FX.fill(folderPreview,
        folderWarnings.length ? h("div.warn", null, "掃描警告：", folderWarnings.map((warning) => h("div", null, String(warning)))) : null,
        strategyCards.length ? strategyCards : FX.empty("沒有可辨識策略", "請選擇包含策略規則與依賴描述的資料夾。"));
      folderRunButton.disabled = !folderStrategies.some((item) => item.ready && item.selected) || busy;
    }
    function ruleTextFor(strategy) {
      return folderTexts.get(strategy.path) || null;
    }
    async function runFolderValidations() {
      if (busy) return;
      const picked = folderStrategies.filter((item) => item.ready && item.selected);
      if (!picked.length) return;
      if (validationSegment.value === "custom" && (!customStart.value || !customEnd.value)) {
        folderPreviewStatus.textContent = "請先輸入完整的自訂起訖日期。"; return;
      }
      const run = ++validationRun;
      busy = true; folderInput.disabled = true; folderRunButton.disabled = true; folderPreviewButton.disabled = true;
      const payloadBase = { mode: validationMode.value, tier: validationTier.value, segment: validationSegment.value };
      if (validationSegment.value === "custom") {
        payloadBase.start = `${customStart.value}:00Z`; payloadBase.end = `${customEnd.value}:00Z`;
      }
      try {
        for (const strategy of picked) {
          if (!alive || run !== validationRun) return;
          const rule_yaml = ruleTextFor(strategy);
          if (!rule_yaml) {
            strategy.state = "失敗：找不到對應的 rule.yaml";
          } else {
            strategy.state = "驗證中…"; renderFolderPreview();
            try {
              const result = await FX.post("/api/external-validation", { ...payloadBase, rule_yaml,
                source_path: strategy.path, source_name: strategy.name || strategy.path });
              strategy.state = `完成 · ${result.trade_count ?? 0} 筆 · 淨 R ${fmtNumber(result.net_r_total, 4)}`;
              strategy.validationId = result.id;
              renderValidationResult(result);
              await loadValidationHistory();
            } catch (error) { strategy.state = `失敗：${error.message || error}`; }
          }
          renderFolderPreview();
        }
        const failed = picked.filter((item) => String(item.state).startsWith("失敗：")).length;
        folderPreviewStatus.textContent = failed
          ? `送驗結束：成功 ${picked.length - failed} 個，失敗 ${failed} 個。`
          : `送驗完成：${picked.length} 個策略。`;
      } finally { busy = false; if (alive) { folderInput.disabled = false; folderPreviewButton.disabled = false; renderFolderPreview(); } }
    }
    folderInput.addEventListener("change", () => {
      if (busy) return;
      folderStrategies = []; folderTexts.clear();
      folderWarnings = [];
      folderPreviewStatus.textContent = folderInput.files?.length ? `${folderInput.files.length} 個檔案已選取。` : "";
      FX.fill(folderPreview, FX.empty("尚未掃描策略資料夾", "資料夾只會讀取 YAML、依賴清單與其他小型設定文字；行情及二進位檔不會讀取。"));
      folderRunButton.disabled = true;
    });
    fileInput.addEventListener("change", () => {
      const files = [...(fileInput.files || [])];
      if (uploadMode.value === "fxnext") {
        uploadStatus.textContent = files.length ? `${files.length} 個檔案已選取；由本機驗證器依內容辨識交易檔與 sidecar。` : "選一個 canonical CSV 或 JSON；可附加 sidecar。";
      } else uploadStatus.textContent = files.length ? `${files.length} 個檔案已選取` : "";
      if (uploadMaxFiles && files.length > uploadMaxFiles) uploadStatus.textContent += `（上限 ${uploadMaxFiles} 個）`;
      if (uploadMaxKb && files.some((f) => f.size > uploadMaxKb * 1024)) uploadStatus.textContent += `（單檔上限 ${uploadMaxKb} KB）`;
    });
    uploadMode.addEventListener("change", () => {
      fileInput.setAttribute("aria-label", uploadMode.value === "fxnext" ? "選擇 fx-next 交易檔與 sidecar" : "選擇外部參照檔案");
      uploadStatus.textContent = uploadMode.value === "fxnext" ? "fx-next：選一個 canonical CSV 或 JSON，可另附 sidecar JSON。" : "選取 manifest 與其宣告的資料檔。";
    });

    function arr(v) { return Array.isArray(v) ? v : []; }
    function renderCapabilities(catalog) {
      const engine = catalog.engine || {}, costs = catalog.costs || {};
      const actions = engine.actions || {};
      const actionLabels = { Open: "開倉", Modify: "修改持倉", Close: "平倉", PlaceOrder: "掛單", CancelOrder: "取消掛單" };
      const orderLabels = { market: "市價單", limit: "回撤掛單", stop: "突破掛單" };
      const costModeLabels = { data: "使用行情買賣價", fixed: "固定成本" };
      const sizingModeLabels = { fixed: "固定手數", risk: "按風險定倉" };
      const rows = (entries) => h("ul", null, entries.map(([key, value]) => h("li", null,
        h("code", null, key), "：", value)));
      const hash = catalog.deps_combined || "未提供";
      const entryModes = Object.entries(engine.entry_field_modes || {});
      const fxNext = catalog.fx_next_backend || {};
      const modeRows = entryModes.map(([name, modes]) =>
        [`${actionLabels[name] || name} (${name})`, Object.entries(modes).filter(([key]) => key !== "mutually_exclusive").map(([mode, spec]) =>
          `${mode}：必需 ${arr(spec.required).join("、") || "—"}；可選 ${arr(spec.optional).join("、") || "—"}${spec.units ? `；單位 ${spec.units}` : ""}${spec.anchor ? `；基準 ${spec.anchor}` : ""}`).join("；") +
          (modes.mutually_exclusive ? "（模式互斥）" : "")]);
      FX.fill(capabilityContent,
        h("p", null, "本地引擎能力、欄位名、指標簽名與依賴雜湊。"),
        h("label.field", null, h("span", null, "依賴合併 SHA-256"), h("input", { type: "text", readonly: true, "aria-label": "完整依賴合併 SHA-256", value: hash, class: "mono" })),
        h("h4", null, "動作與欄位（保留 Python 欄位名）"),
        rows(Object.entries(actions).map(([name, spec]) => [`${actionLabels[name] || name} (${name})`, arr(spec.fields).join(", ") || "—"])),
        h("p", null, `進場類型：${arr(engine.entry_types).map((x) => `${orderLabels[x] || x} (${x})`).join("、") || "—"}。`),
        h("p", null, `持倉上限：${engine.position_limit ?? "—"}。`),
        h("h4", null, "必要進場欄位"), rows(Object.entries(engine.required_entry_fields || {}).map(([name, fields]) =>
          [`${actionLabels[name] || name} (${name})`, arr(fields).join(", ") || "—"])),
        ...(entryModes.length ? [h("h4", null, "進場欄位模式"), rows(modeRows)] : []),
        ...(fxNext.backend ? [h("h4", null, "fx-next 相容後端（非本機引擎，不可用於本機策略生成）"),
          h("p.small.muted", null, fxNext.scope || ""),
          rows([[`開倉指令 (${fxNext.entry_action || "—"})`, `必需 ${arr(fxNext.entry_fields?.required).join("、") || "—"}；可選 ${arr(fxNext.entry_fields?.optional).join("、") || "—"}；單位 ${fxNext.entry_fields?.units || "—"}；基準 ${fxNext.entry_fields?.anchor || "—"}`],
            ["支援品種", arr(fxNext.instruments).join("、") || "—"],
            ["不支援", arr(fxNext.unsupported).join("、") || "—"]])] : []),
        h("p", null, `成本模式：${arr(costs.modes).map((x) => `${costModeLabels[x] || x} (${x})`).join("、") || "—"}；成本欄位：${arr(costs.fields).join(", ") || "—"}。`),
        h("p", null, `定倉模式：${arr(costs.sizing_modes).map((x) => `${sizingModeLabels[x] || x} (${x})`).join("、") || "—"}；定倉欄位：${arr(costs.sizing_fields).join(", ") || "—"}。`),
        h("p", null, `週期：${arr(catalog.timeframes).join("、") || "—"}。品種：${arr(catalog.instruments).join("、") || "—"}。`),
        h("h4", null, "指標名稱與函式簽名"), rows(Object.entries(catalog.indicators || {})));
    }
    function loadCapabilities() {
      FX.get("/api/inbox/external/capabilities").then((catalog) => {
        if (alive) renderCapabilities(catalog || {});
      }).catch((error) => {
        if (!alive) return;
        FX.fill(capabilityContent, FX.errorBox(`無法讀取引擎能力目錄：${error.message || error}`, loadCapabilities));
      });
    }
    function label(v) {
      return ({ received: "已收件", draft: "草稿待本地流程", conflict: "有衝突", rejected: "已拒收",
        valid: "有效", invalid: "無效", warning: "需注意", RULE_INVALID: "規則無效", RULE_ENGINE_GAP: "引擎能力缺口",
        matched: "已對應", unmapped: "尚未對應", unsupported: "尚不支援", rule: "規則", notes: "筆記",
        "fx-next-v1": "外匯研究交易", "fx-research-trades": "外匯研究交易",
        "fx-research-trades v1": "外匯研究交易" })[v] || v || "—";
    }
    function badge(value, cls) { return h("span.badge" + (cls ? "." + cls : ""), null, label(value)); }
    function showError(target, error, retry) { FX.fill(target, FX.errorBox(error.message || String(error), retry)); }
    async function refreshList(loadSelected = true) {
      const payload = await FX.get("/api/inbox/external");
      if (!alive) return;
      records = arr(payload.records);
      uploadMaxKb = payload.upload_max_kb;
      uploadMaxFiles = payload.upload_max_files;
      renderList();
      if (loadSelected && selectedId) loadDetail(selectedId);
    }
    function renderList() {
      if (!records.length) {
        FX.fill(list, h("h3", null, "已匯入資料"), FX.empty("尚無外部參照", "匯入一組帶 manifest 的檔案後，資料會列在這裡。"));
        return;
      }
      const table = h("table.grid.external-table", null,
        h("thead", null, h("tr", null, ...["外部 ID", "來源", "接收時間", "狀態"].map((x) => h("th", null, x)))),
        h("tbody", null, records.map((record) => {
          const id = record.id || record.external_id;
          return h("tr", null,
            h("td", null, h("button.inbox-title", { type: "button", onclick: () => loadDetail(id) }, record.external_id || id || "—")),
            h("td", null, record.source_system || record.source || "—"),
            h("td", null, record.received_at ? FX.fmtTime(record.received_at) : "—"),
            h("td", null, badge(record.status, record.status === "rejected" || record.status === "conflict" ? "warn" : "")));
        })));
      FX.fill(list, h("h3", null, "已匯入資料"), h("div.table-wrap", null, table));
    }
    async function loadDetail(id) {
      selectedId = id;
      FX.fill(detail, FX.loading("讀取外部資料…"));
      try {
        const d = await FX.get(`/api/inbox/external/${encodeURIComponent(id)}`);
        if (alive && selectedId === id) renderDetail(d);
      } catch (e) { if (alive && selectedId === id) showError(detail, e, () => loadDetail(id)); }
    }
    function renderDetail(d) {
      const manifest = d.manifest || {};
      const files = arr(d.files || manifest.files), rejected = arr(d.rejections || d.rejected), ignored = arr(d.ignored_flags);
      const rules = arr(d.rules);
      const ruleReports = rules.filter((x) => x.precheck).map((rule) => ({ name: rule.name, report: rule.precheck }));
      if (d.precheck) ruleReports.push({ name: "規則", report: d.precheck });
      const items = ruleReports.flatMap((x) => arr(x.report.items).map((item) => ({ ...item, rule_name: x.name })));
      const invalids = items.filter((x) => x.code === "RULE_INVALID");
      const gaps = items.filter((x) => x.code === "RULE_ENGINE_GAP");
      const research = arr(d.research);
      const researchRows = research.flatMap((group) => arr(group.trades).map((trade) => ({ ...trade, source_file: group.name, unit: group.unit || "R" })));
      const researchNames = new Set(research.map((x) => x.name));
      const rowErrors = rejected.filter((x) => x.line !== undefined && researchNames.has(x.name));
      const showRuleStats = rules.length > 0 || items.length > 0 || rejected.some((item) => /^RULE_/.test(item.code || ""));
      const isInvalidTrade = (r) => /invalid|rejected|error|無效|拒收/i.test(r.status || "");
      const invalidTrades = researchRows.filter(isInvalidTrade);
      const warningTrades = researchRows.filter((r) => arr(r.warnings).length || r.usage?.source_period_ok === false);
      const groupWarnings = research.flatMap((group) => arr(group.warnings));
      const validTradeCount = researchRows.length - invalidTrades.length;
      const fxResearch = research.filter((group) => group.adapter === "fx-next-v1");
      const researchPurpose = (r) => {
        const purpose = r.usage?.purpose;
        if (["tune", "tune_reference"].includes(purpose)) return "tune";
        if (["validation", "validation_reference"].includes(purpose)) return "validation";
        if (["reference_only", "outside"].includes(purpose)) return "reference";
        return "unclassified";
      };
      const usageLabel = (value) => ({ tune: "調參段", validation: "驗證段", holdout: "保留段", outside: "區間外",
        tune_reference: "調參參照", validation_reference: "驗證參照", reference_only: "一般參照" })[value] || value || "—";
      const metricLabel = (name, value) => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value))
        ? `${name} ${value}` : null;
      const researchAudit = fxResearch.length ? h("details", null, h("summary", null, `fx-next 研究檔案範圍、cutoff 與檔案影響（${fxResearch.length}）`),
        fxResearch.map((group) => {
          const sourceManifest = group.source_manifest || {};
          const restricted = group.source_period_ok === false || arr(group.trades).some((trade) => trade.usage?.source_period_ok === false);
          const reasonLabels = { outside_fx_next_source_period: "列超出 fx-next 來源期間", file_contains_source_cutoff_violation: "檔案含有超出來源截止時間的列", file_contains_unassessable_rows: "檔案含有無法判定來源期間的列" };
          const purposes = [...new Set(arr(group.trades).map((trade) => usageLabel(trade.usage?.purpose)).filter(Boolean))];
          return h("details", null, h("summary", null, `${group.name || "交易檔"} · 有效 ${group.valid_rows ?? arr(group.trades).length} · 無效 ${group.bad_rows ?? 0}`),
            h("p.small.muted", null, `用途 ${purposes.join("、") || "—"} · assessment periods：${JSON.stringify(group.assessment_periods || [])}`),
            h("p.small.muted", null, `fx-next 階段 cutoff：2021-12-31 00:00 UTC · source_period_ok ${group.source_period_ok ?? "—"}`),
            restricted ? h("p.warn", null, "來源期間限制：此檔含來源期間不符或不可判定的列；相關用途會標為一般參照。", [...new Set(arr(group.trades).map((trade) => trade.usage?.source_period_reason).filter(Boolean))].map((reason) => ` ${reasonLabels[reason] || reason}`).join("；")) : null,
            group.adapter || group.input_sha256 || group.normalized_sha256 ? h("p.small.muted", null, `adapter ${group.adapter || "—"} · input SHA-256 ${group.input_sha256 || "—"} · normalized SHA-256 ${group.normalized_sha256 || "—"}`) : null,
            sourceManifest.version_name || sourceManifest.rule_sha256 ? h("p.small.muted", null, `原始版本 ${sourceManifest.version_name || "—"} · rule SHA-256 ${sourceManifest.rule_sha256 || "—"}`) : null,
            group.source_manifest ? h("details", null, h("summary", null, "來源 manifest 原文"), h("pre.external-manifest", null, JSON.stringify(group.source_manifest, null, 2))) : null,
            group.source_metadata ? h("details", null, h("summary", null, "來源 metadata 原文"), h("pre.external-manifest", null, JSON.stringify(group.source_metadata, null, 2))) : null);
        })) : null;
      const fieldRows = items;
      const classCounts = { "等價": 0, "需裁定": 0, "不支援": 0 };
      for (const item of items) if (Object.hasOwn(classCounts, item.classification)) classCounts[item.classification] += 1;
      const classification = (item) => item.classification || item.category || "unmapped";
      const fieldTable = fieldRows.length ? h("div.table-wrap", null, h("table.grid.external-table", null,
        h("thead", null, h("tr", null, ...["規則檔案", "外部欄位", "本地欄位", "分類", "驗證代碼／說明"].map((x) => h("th", null, x)))),
        h("tbody", null, fieldRows.map((x) => h("tr", null,
          h("td.mono", null, x.rule_name || "—"), h("td.mono", null, x.field || "—"), h("td.mono", null, x.local_field || "—"),
          h("td", null, badge(classification(x), classification(x) === "等價" ? "ok" : classification(x) === "需裁定" ? "warn" : "")),
          h("td", null, x.code ? h("span.mono", null, x.code, " · ") : null, x.message || "—"))))))
        : FX.empty("沒有欄位映射結果", "此資料可能不含規則欄位。");
      const isFxNext = fxResearch.length > 0;
      const researchTable = researchRows.length ? (() => {
        const purposeFilter = h("select", { "aria-label": "按用途篩選外部研究交易", onchange: renderResearchRows },
          ...[["all", "全部用途"], ["tune", "調參"], ["validation", "驗證"], ["reference", "一般參照"], ["unclassified", "未分類"]].map(([value, text]) => h("option", { value }, text)));
        const counter = h("span.small.muted", { role: "status", "aria-live": "polite" });
        const tbody = h("tbody");
        function renderResearchRows() {
          const visible = purposeFilter.value === "all" ? researchRows : researchRows.filter((r) => researchPurpose(r) === purposeFilter.value);
          counter.textContent = `顯示 ${visible.length}/${researchRows.length} 筆`;
          FX.fill(tbody, visible.length ? visible.map((r) => {
            const cells = isFxNext ? [
              h("td.mono", null, r.source_file || r.name || "—", r.line !== undefined ? `:${r.line}` : r.source_line !== undefined ? `:${r.source_line}` : ""),
              h("td.mono", null, [r.strategy_id || r.strategy_type, r.variant || r.variant_id, r.timeframe].filter(Boolean).join(" / ") || "—"),
              h("td", null, [`用途 ${usageLabel(r.usage?.purpose)}`, `進 ${usageLabel(r.usage?.entry_segment)}`, `出 ${usageLabel(r.usage?.exit_segment)}`].join(" · ")),
              h("td", null, [r.symbol, r.direction].filter(Boolean).join(" / ") || "—"),
              h("td", null, r.entry_time_utc || r.entry_time_original || r.entry_time || "—"), h("td", null, r.exit_time_utc || r.exit_time_original || r.exit_time || "—"),
              h("td.mono", null, [metricLabel("R", r.r), metricLabel("R雙", r.r_double), metricLabel("MFE", r.mfe_r), metricLabel("MAE", r.mae_r)].filter(Boolean).join(" / ") || "—"),
              h("td.mono", null, r.exit_reason || r.reason || "—"),
              h("td", null, r.reason || r.message || label(r.status || "有效"), r.usage?.source_period_ok === false ? ` · ${({ outside_fx_next_source_period: "超出 fx-next 來源期間", file_contains_source_cutoff_violation: "檔案含截止時間違規列", file_contains_unassessable_rows: "來源期間無法判定" })[r.usage.source_period_reason] || "來源期間限制：僅供參考"}` : "", arr(r.warnings).length ? ` · ${arr(r.warnings).join("、")}` : "",
                h("details", null, h("summary", null, "本機保留欄位（含 extensions）"), h("pre.external-manifest", null,
                  JSON.stringify({ normalized: Object.fromEntries(Object.entries(r).filter(([key]) => !["source_fields", "original_fields", "raw", "extensions"].includes(key))), source_fields: r.source_fields || r.original_fields || r.raw || {}, extensions: r.extensions || {} }, null, 2))))
            ] : [h("td.mono", null, r.strategy_id || "—"), h("td.mono", null, r.symbol || "—"), h("td", null, r.direction || "—"),
              h("td", null, r.entry_time_utc || r.entry_time || "—"), h("td", null, r.exit_time_utc || r.exit_time || "—"), h("td.mono", null, r.r ?? "—"), h("td", null, r.reason || r.message || label(r.status || "有效"))];
            return h("tr", { class: isInvalidTrade(r) ? "neg" : "" }, ...cells);
          }) : [h("tr", null, h("td", { colspan: isFxNext ? 9 : 7 }, h("p.small.muted", null, "沒有符合此用途的研究交易列。"), h("button.btn", { type: "button", onclick: () => { purposeFilter.value = "all"; renderResearchRows(); } }, "回到全部")))]);
        }
        const table = h("table.grid.external-table", null,
          h("thead", null, h("tr", null, ...(isFxNext
            ? ["來源檔案／列", "策略／變體／週期", "用途／區段", "品種／方向", "進場（UTC）", "出場（UTC）", "R／雙成本 R／MFE／MAE", "出場原因", "狀態／警告"]
            : ["策略代號", "品種", "方向", "進場時間（UTC）", "出場時間（UTC）", "結果（單位 R）", "狀態／原因"]).map((x) => h("th", null, x)))), tbody);
        renderResearchRows();
        return h("div", null, isFxNext ? h("div.toolbar", null, purposeFilter, counter) : null, h("div.table-wrap", null, table));
      })()
        : FX.empty("沒有研究交易列", "此資料包未包含 fx-research-trades v1 記錄。");
      const rejectionList = (rows) => rows.length ? h("ul.external-reasons", null, rows.map((x) => {
        if (typeof x === "string") return h("li", null, x);
        const reasons = arr(x.reasons);
        return h("li", null, x.name || "資料", x.line !== undefined ? ` 第 ${x.line} 行` : "", "：",
          x.field ? `${x.field}：` : "", x.code ? `${x.code} · ` : "", x.reason || x.message || x.detail || (reasons.length ? reasons.join("、") : "拒收"));
      }))
        : h("p.small.muted", null, "沒有項目。");
      FX.fill(detail,
        h("div.external-detail-head", null, h("div", null, h("h3", null, manifest.external_id || d.external_id || d.id || "外部參照詳情"),
          h("div.small.muted", null, `${manifest.source_system || d.source_system || d.source || "未知來源"} · ${manifest.version || "版本未提供"} · ${manifest.generated_at || "產生時間未提供"}`)),
        badge(d.status, d.status === "rejected" || d.status === "conflict" ? "warn" : "")),
        showRuleStats ? h("div.external-categories", null, Object.entries(classCounts).map(([title, count]) =>
          h("div.inbox-stat", null, h("span.small.muted", null, title), h("b.mono", null, count))),
          ...[["RULE_INVALID", invalids.length], ["RULE_ENGINE_GAP", gaps.length]].map(([title, count]) =>
            h("div.inbox-stat", null, h("span.small.muted", null, title), h("b.mono", null, count)))) : null,
        h("div.external-categories", null, ["rule", "notes", "fx-research-trades"].map((type) =>
          h("div.inbox-stat", null, h("span.small.muted", null, label(type)), h("b.mono", null,
            files.filter((f) => type === "fx-research-trades"
              ? ["fx-next-v1", "fx-research-trades", "fx-research-trades v1"].includes(f.type)
              : f.type === type).length)))),
        h("details", null, h("summary", null, `Manifest、來源溯源與檔案（${files.length}）`),
          h("pre.external-manifest", null, JSON.stringify(manifest, null, 2)),
          files.length ? h("ul", null, files.map((f) => h("li", null, badge(f.type || "未分類"), " ", h("span.mono", null, f.name || f.path || "—"), ` · ${f.stored ? "已保存" : "未保存"}`, f.sha256 ? ` · SHA-256 ${f.sha256}` : ""))) : null),
        d.conflicts_with?.length ? h("p.neg", null, "此版本與既有記錄衝突：", d.conflicts_with.map((id, i) =>
          h("span", null, i ? "、" : "", h("a", { href: `#/inbox/external?id=${encodeURIComponent(id)}` }, id))), "。請檢視兩個版本的差異。") : null,
        h("details", null, h("summary", null, `拒收項目（${rejected.length}）`), rejectionList(rejected)),
        h("details", null, h("summary", null, `忽略旗標（${ignored.length}）`), ignored.length ? h("ul", null, ignored.map((x) => h("li", null, `${x.field || "旗標"}：${JSON.stringify(x.value)}（${x.effect || "已忽略"}）`))) : h("p.small.muted", null, "沒有忽略旗標。")),
        rules.length ? h("h4", null, "欄位映射與驗證分類") : null, rules.length ? fieldTable : null,
        rules.length ? h("h4", null, `規則無效（RULE_INVALID · ${invalids.length}）`) : null, rules.length ? rejectionList(invalids) : null,
        rules.length ? h("h4", null, `引擎能力缺口（RULE_ENGINE_GAP · ${gaps.length}）`) : null, rules.length ? rejectionList(gaps) : null,
        rules.some((x) => x.draft) ? h("details", null, h("summary", null, "本地草稿（未批准）"), rules.filter((x) => x.draft).map((x) => h("pre.external-manifest", null, x.draft))) : null,
        h("h4", null, `外部研究交易・單位 R（有效 ${validTradeCount} · 無效／拒收 ${invalidTrades.length + rowErrors.length} · 警告 ${warningTrades.length + groupWarnings.length}）`), researchTable,
        researchAudit,
        !researchRows.length && !rowErrors.length ? h("p.small.muted", null, "驗證完成，但沒有輸出研究交易列。") : null,
        rowErrors.length ? h("details", null, h("summary", null, `無效研究列（${rowErrors.length}）`), rejectionList(rowErrors)) : null);
    }
    async function upload() {
      if (busy) return;
      const files = [...(fileInput.files || [])];
      if (!files.length) { notice.textContent = "請先選擇 manifest 與資料檔。"; return; }
      if (uploadMode.value === "fxnext") {
        if (files.length > 2) { notice.textContent = "fx-next 模式最多選兩個檔案（一個交易檔與可選 sidecar）。"; return; }
      }
      if (uploadMaxFiles && files.length > uploadMaxFiles) { notice.textContent = `檔案數超過上限 ${uploadMaxFiles}。`; return; }
      if (uploadMaxKb && files.some((f) => f.size > uploadMaxKb * 1024)) { notice.textContent = `單檔大小超過上限 ${uploadMaxKb} KB。`; return; }
      busy = true;
      const submit = uploadForm.querySelector('button[type="submit"]'); submit.disabled = true;
      FX.clear(notice); notice.append(FX.loading("正在本機驗證並匯入…"));
      try {
        const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
        const payloadFiles = await Promise.all(files.map(async (file) => ({ name: file.name, text: decoder.decode(await file.arrayBuffer()) })));
        const result = await FX.post("/api/inbox/external", uploadMode.value === "fxnext"
          ? { source_format: "fx-next-v1", files: payloadFiles }
          : { files: payloadFiles });
        if (!alive) return;
        selectedId = result.id;
        FX.clear(notice);
        notice.append(h(result.status === "rejected" || result.status === "conflict" ? "div.warn" : "div.ok", null,
          `匯入結果：${label(result.status)}`, result.rejections?.length ? ` · ${result.rejections.length} 項拒收資訊` : ""));
        await refreshList(false);
        renderDetail(result);
      } catch (e) { if (alive) showError(notice, e, null); }
      finally { busy = false; if (alive) submit.disabled = false; }
    }
    loadCapabilities();
    loadValidationHistory();
    loadEngineStatus();
    refreshList().catch((e) => showError(list, e, refreshList));
    return { destroy() { alive = false; } };
  }
})();
