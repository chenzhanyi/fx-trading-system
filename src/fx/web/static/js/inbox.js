(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const PAGE_SIZE = 30;
  const TYPES = { main: "主策略", variant: "變體", sub: "子策略", unknown: "未分類" };
  const PLAN_COUNTS = { pending: "排隊中", running: "轉換中", done: "完成", waiting: "待處理",
    failed: "失敗", skipped: "跳過", cancelled: "已取消" };

  const CONVERSION = { incomplete: "未完成轉換", none: "未轉換", failed: "轉換失敗", waiting: "待人工核實",
    running: "轉換中", done: "已轉換成功", all: "全部" };   // 已淘汰的想法只在「全部」裡顯示（安靜分組）
  const CONVERSION_KEY = "fx.inbox.conversion";

  // 想法的轉換類別：none＝沒送去生成，或生成任務已不存在；其餘取後端給的 conversion.outcome
  function stage(idea) {
    if (!idea.code) return "none";
    const outcome = idea.conversion && idea.conversion.outcome;
    return ["done", "failed", "running", "waiting", "eliminated"].includes(outcome) ? outcome : "none";
  }
  function conversionMatch(value, idea) {
    const st = stage(idea);
    return value === "all" || (value === "incomplete" ? ["none", "failed", "waiting"].includes(st) : st === value);
  }
  function conversionBadge(idea) {
    const c = idea.conversion;
    if (!idea.code || !c) return null;
    if (c.outcome === "done") return h("span.badge.frozen", null, "已凍結（在策略庫）");
    if (c.outcome === "failed") return h("span.badge.warn", null, `轉換失敗：${c.label}`);
    if (c.outcome === "waiting") return h("span.badge.warn", null, c.label || "中斷待核實");
    if (c.outcome === "running") return h("span.badge.run", null, `轉換中：${c.label}`);
    if (c.outcome === "eliminated") return h("span.badge", { title: c.note || "" }, "已淘汰（要精調請到策略生成頁重跑）");
    return h("span.badge", null, "生成任務已不存在");
  }
  function lockReason(idea) {
    const st = stage(idea);
    return idea.blocked ? (idea.dependency?.label || "需外部數據（COT），暫不可生成")
      : st === "done" ? "已凍結在策略庫，不需要再轉換" : st === "running" ? "正在轉換中"
      : st === "waiting" ? "請到生成流程核對已有產物後再繼續"
      : st === "eliminated" ? "已淘汰；要精調請到策略生成頁手動重跑"
      : "";
  }
  // 轉換失敗的想法可勾選來標記（例如「不做」），但不能批量轉換（請到策略生成頁重跑）
  const failedIdea = (idea) => !lockReason(idea) && stage(idea) === "failed";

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
    let data, plan, page = 0, busy = false, alive = true;
    let catalogProblem = "", planProblem = "", catalogRead = 0, planRead = 0;
    let planDraft = null, updateToolControls = null;
    const selected = new Set();
    const heading = h("div.page-head", null,
      h("div", null, h("h2", null, "收件庫"), h("div.sub", null, "從影片交接包挑選要轉成策略的想法。")),
      h("div.toolbar", null, h("a.btn.primary", { href: "#/inbox", "aria-current": "page" }, "收件庫"),
        h("a.btn", { href: "#/inbox/external" }, "外部產物"), h("a.btn", { href: "#/gen" }, "策略生成")));
    const summary = h("section.panel.inbox-summary", { "aria-label": "收件統計" });
    const scanStatus = h("span.small.muted");
    const toolLine = h("span.small.muted.inbox-tool-line");
    const scanButton = h("button.btn", { disabled: true, onclick: () => act(async () => {
      await FX.postGeneration(data, "/api/inbox/scan", {});
      page = 0;
      await refreshCatalog();
      return "收件掃描完成";
    }) }, "掃描收件");
    const notice = h("div", { role: "status", "aria-live": "polite" });
    const serviceNotice = h("div");
    const planBox = h("div");
    const catalog = h("section.panel.inbox-catalog");
    const preview = h("dialog.inbox-dialog", { "aria-label": "策略想法詳情" });
    const dropBox = h("div");
    main.append(heading, serviceNotice, summary, h("div.toolbar.inbox-scan", null, scanButton, scanStatus, toolLine), notice, planBox, dropBox, catalog, preview);

    const search = h("input", { type: "search", placeholder: "搜尋想法、影片或標籤", "aria-label": "搜尋想法" });
    const type = options({ all: "全部類型", ...TYPES }, "all", "想法類型");
    const instrument = options({ all: "全部品種", EURUSD: "EURUSD", XAUUSD: "XAUUSD", other: "非外匯素材" }, "all", "品種");
    const mark = options({ all: "全部標記", none: "未標記", todo: "要做", maybe: "待定", skip: "不做" }, "all", "篩選標記");
    let savedConversion = "incomplete";
    try {
      const stored = localStorage.getItem(CONVERSION_KEY);
      if (stored && CONVERSION[stored]) savedConversion = stored;
    } catch (e) { /* 讀不到就用預設 */ }
    const conversion = options(CONVERSION, savedConversion, "篩選轉換狀態");
    const sort = options({ score: "可轉換度最高", title: "依想法名稱" }, "score", "排序");
    const result = h("div");
    const selectionText = h("span.small.muted");
    const batchMark = options({ todo: "要做", maybe: "待定", skip: "不做", clear: "清除標記" }, "todo", "批量標記");
    const markButton = h("button.btn", { onclick: () => setMarks([...selected], batchMark.value) }, "標記所選");
    const clearButton = h("button.btn", { onclick: () => { selected.clear(); renderRows(); } }, "取消勾選");
    const settingsBox = h("div");
    const configure = h("button.btn.primary", { onclick: showSettings }, "設定批量轉換");
    const controls = h("div.toolbar", null, search, type, instrument, mark, conversion, sort);
    const selectionBar = h("div.toolbar", null, selectionText, clearButton, batchMark, markButton, configure);
    catalog.append(controls, selectionBar, settingsBox, result);
    for (const field of [search, type, instrument, mark, conversion, sort]) {
      field.addEventListener(field === search ? "input" : "change", () => {
        if (field === conversion) {
          try { localStorage.setItem(CONVERSION_KEY, conversion.value); } catch (e) { /* 不影響使用 */ }
        }
        page = 0;
        renderRows();
      });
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
      const failed = new Set((data?.ideas || []).filter(failedIdea).map((idea) => idea.key));
      return [...selected].filter((key) => !failed.has(key));
    }

    function syncControls() {
      const waitingCatalog = data?.expected && plan?.expected && data.expected.owner !== plan.expected.owner;
      const problem = planProblem || catalogProblem || (waitingCatalog ? "正在重新核對收件清單…" : "");
      const blocked = busy || !!problem;
      scanButton.disabled = blocked || !data;
      markButton.disabled = blocked || !selected.size;
      configure.disabled = blocked || !plan || Boolean(plan.plan) || !convertibleKeys().length;
      for (const button of planBox.querySelectorAll(".inbox-plan-head button")) button.disabled = blocked;
      if (planDraft) {
        const before = planDraft.view?.expected, now = plan?.expected;
        const changed = before?.owner !== now?.owner || JSON.stringify(before?.plan) !== JSON.stringify(now?.plan) ||
          JSON.stringify(before?.queue) !== JSON.stringify(now?.queue);
        planDraft.submit.disabled = blocked || !plan || Boolean(plan.plan) || changed;
        planDraft.note.textContent = changed ? "轉換設定或計劃已變更，請核對後重新開啟設定。" : "";
      }
      updateToolControls?.();
      if (serviceNotice.textContent !== problem) FX.fill(serviceNotice, problem ? h("div.warn", { role: "status" }, problem) : null);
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
      const counts = data.counts;
      const imported = data.ideas.filter((idea) => idea.code).length;
      const invalid = (counts.empty || 0) + (counts.archived || 0) + (counts.not_packet || 0) + (counts.error || 0);
      const n = (v) => FX.num(v || 0, 0);
      const valid = (counts.files || 0) - invalid, notImported = data.ideas.length - imported;
      const sampling = counts.ideas_sampling_eligible || 0, cotBlocked = counts.ideas_cot_blocked || 0;
      // 每張卡一句說明（控制台計劃 P2-6）；加總關係只在數字真的對得上時才寫成等式
      const eq = (ok, formula, plain) => ok ? formula : plain;
      FX.fill(summary, [
        ["來源檔案", counts.files, invalid ? `含 ${n(invalid)} 份空白或非交接包，未納入` : "收件資料夾裡的全部檔案"],
        ["重複檔案", counts.duplicates, "內容相同的交接包，只算一次"],
        ["去重後材料", counts.groups, eq(valid - (counts.duplicates || 0) === counts.groups,
          `＝有效交接包 ${n(valid)} − 重複 ${n(counts.duplicates)}`, "內容不同的交接包份數")],
        ["策略想法", counts.ideas, eq(imported + notImported === counts.ideas,
          `＝已導入 ${n(imported)} ＋ 未導入 ${n(notImported)}`, "交接包裡列出的想法總數")],
        ["已導入生成", imported, "已建立策略生成任務"],
        ["未導入生成", notImported, eq(sampling + cotBlocked === notImported,
          `＝可抽樣 ${n(sampling)} ＋ COT 暫不可 ${n(cotBlocked)}`, "還沒建立生成任務")],
        ["未導入可抽樣", sampling, "未導入、現在就能交給 AI 生成"],
        ["COT 暫不可生成", cotBlocked, "未導入、需要的 COT 條件還沒接上"],
      ].map(([label, value, note]) => h("div.inbox-stat", null, h("span.small.muted", null, label),
        h("b.mono", null, value === undefined ? "—" : FX.num(value, 0)), h("span.small.muted.inbox-stat-note", null, note))));
      scanStatus.textContent = data.scanned_at
        ? `上次掃描 ${FX.fmtTime(data.scanned_at)}${invalid ? ` · ${invalid} 份未納入` : ""}`
        : "掃描「收件」資料夾內的 Word、Markdown 和純文字檔";
      const keys = new Set(data.ideas.map((idea) => idea.key));
      const locked = new Set(data.ideas.filter(lockReason).map((idea) => idea.key));
      for (const key of selected) if (!keys.has(key) || locked.has(key)) selected.delete(key);
      renderRows();
    }

    function renderRows() {
      if (!data) return;
      const term = search.value.trim().toLowerCase();
      const tally = { none: 0, failed: 0, waiting: 0, running: 0, done: 0, eliminated: 0 };
      for (const idea of data.ideas) tally[stage(idea)] += 1;
      const countOf = { incomplete: tally.none + tally.failed + tally.waiting, all: data.ideas.length, ...tally };
      Object.keys(CONVERSION).forEach((name, i) => {
        if (conversion.options[i]) conversion.options[i].textContent = `${CONVERSION[name]}（${countOf[name]}）`;
      });
      const matching = data.ideas.filter((idea) =>
        conversionMatch(conversion.value, idea) &&
        (type.value === "all" || idea.type === type.value) &&
        (instrument.value === "all" || (instrument.value === "other" ? idea.instrument === "other" : idea.symbol === instrument.value)) &&
        (mark.value === "all" ||
          (idea.mark || "none") === mark.value) &&
        (!term || [idea.name, idea.title, idea.key, idea.dependency?.label, ...idea.tags]
          .filter(Boolean).some((value) => value.toLowerCase().includes(term))));
      matching.sort((a, b) => (sort.value === "score" ? b.score - a.score : 0) ||
        (a.name || a.title).localeCompare(b.name || b.title, "zh-Hant"));
      const pages = Math.max(1, Math.ceil(matching.length / PAGE_SIZE));
      page = Math.min(page, pages - 1);
      const rows = matching.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
      selectionText.textContent = `已選 ${selected.size} 個 · 符合 ${matching.length} 個`;
      clearButton.disabled = !selected.size;
      syncControls();
      if (!rows.length) {
        FX.fill(result, FX.empty(data.scanned_at ? "沒有符合的策略想法" : "尚未掃描收件",
          data.scanned_at ? "調整搜尋條件，或掃描新加入的材料。" : "點「掃描收件」建立清單。"));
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
      const table = h("table.grid.inbox-table", null,
        h("thead", null, h("tr", null, h("th", null, all), h("th", null, "策略想法"),
          h("th", null, "類型／品種"), h("th", { title: "依材料完整度與引擎能力評分" }, "可轉換度"),
          h("th", null, "標記／狀態"))),
        h("tbody", null, rows.map(row)));
      const prev = h("button.btn", { onclick: () => { page -= 1; renderRows(); } }, "上一頁");
      const next = h("button.btn", { onclick: () => { page += 1; renderRows(); } }, "下一頁");
      prev.disabled = page === 0;
      next.disabled = page + 1 === pages;
      FX.fill(result, h("div.table-wrap", null, table), h("div.toolbar.inbox-pages", null, prev,
        h("span.small.muted", null, `第 ${page + 1} / ${pages} 頁`), next));
    }

    function row(idea) {
      const name = idea.name || idea.title || idea.key;
      const check = h("input", { type: "checkbox", "aria-label": `選取 ${name}` });
      if (failedIdea(idea)) check.setAttribute("title", "轉換失敗：可批量標記，但不能批量轉換（請到策略生成頁重跑）");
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
      return h("tr", null, h("td", null, check),
        h("td", null, h("button.inbox-title", { type: "button", onclick: () => showIdea(idea.key) }, name),
          idea.blocked ? h("div.small.neg", { title: idea.dependency?.reason || "" }, idea.dependency?.label || "需外部數據（COT），暫不可生成") : null,
          idea.title && idea.title !== name ? h("div.small.muted", null, idea.title) : null),
        h("td", null, TYPES[idea.type] || TYPES.unknown, h("div.small.muted", null, idea.instrument === "other" ? "非外匯素材" : idea.symbol)),
        h("td", null, score(idea.score)),
        h("td", null, idea.mark ? h("span.badge", null, data.marks[idea.mark]) : "—",
          idea.code ? h("div.small", null, flowLink(idea.code, idea.flow_available, idea.flow_missing_reason)) : null,
          conversionBadge(idea) ? h("div.small", null, conversionBadge(idea)) : null,
          idea.changed ? h("div.small.neg", null, "來源有更新") : null));
    }

    async function setMarks(keys, value) {
      await act(async () => {
        const r = await FX.postGeneration(data, "/api/inbox/mark", { keys, mark: value === "clear" ? null : value });
        await refreshCatalog();
        return `已更新 ${r.updated} 個標記`;
      });
    }

    async function showIdea(key) {
      const contents = h("div", null, FX.loading());
      FX.fill(preview, h("div.inbox-dialog-bar", null,
        h("button.btn", { onclick: () => preview.close() }, "關閉")), contents);
      preview.showModal();
      try {
        const idea = await FX.get(`/api/inbox/idea?key=${encodeURIComponent(key)}`);
        const title = idea.name || idea.title || key;
        const parts = idea.score_parts.map((part) => h("tr", null, h("th", { scope: "row" }, part.name),
          h("td.mono", null, part.max ? `${part.points} / ${part.max}` : part.points), h("td", null, part.detail)));
        const duplicates = idea.dups.map((dup) => h("li", null, dup.rel));
        FX.fill(contents, h("h2", null, title),
          h("p.small.muted", null, idea.path, idea.version ? ` · v${idea.version}` : ""),
          idea.url ? h("a", { href: idea.url, target: "_blank", rel: "noopener noreferrer" }, "原始影片") : null,
          idea.blocked ? h("div.warn", null, idea.dependency?.label || "需外部數據（COT），暫不可生成",
            h("div.small", null, idea.dependency?.reason || "必要 COT 數據目前不可用。")) : null,
          h("div.toolbar", null, score(idea.score), h("span.small.muted", null, idea.tags.join(" · "))),
          h("details", null, h("summary", null, "可轉換度評分依據"), h("div.table-wrap", null,
            h("table.grid", null, h("tbody", null, parts)))),
          duplicates.length ? h("details", null, h("summary", null, `同一來源的其他檔案（${duplicates.length}）`),
            h("ul", null, duplicates)) : null,
          idea.missing.length ? h("p.small.neg", null, `未解析欄位：${idea.missing.join("、")}`) : null,
          h("h3", null, "來源稿預覽"), FX.md(idea.preview));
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
      if (!current) { FX.clear(planBox); return; }
      const active = Boolean(plan.plan);
      const completed = current.total - (current.counts.pending || 0) - (current.counts.running || 0);
      const byKey = new Map((data?.ideas || []).map((idea) => [idea.key, idea.name || idea.title]));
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
      const rows = current.items.map((item) => h("tr", null, h("td", null, byKey.get(item.key) || item.key,
          item.symbol ? h("span.small.muted", null, ` · ${item.symbol}`) : null),
        h("td", null, item.step_label || item.status_label),
        h("td", null, flowLink(item.code, item.flow_available, item.flow_missing_reason)),
        h("td", null, item.strategy_label || "—"), h("td.small.muted", null, item.note)));
      const shortlist = current.items.filter((item) => item.code && data?.screen_list.includes(item.code));
      const items = h("details", { open: planBox.querySelector("details")?.open },
        h("summary", null, `轉換明細（${current.total}）`), h("div.table-wrap.inbox-plan-items", null,
          h("table.grid", null, h("thead", null, h("tr", null, ["想法", "批次狀態", "策略代號", "策略現況", "備註"].map((label) => h("th", null, label)))),
            h("tbody", null, rows))));
      FX.fill(planBox, h("section.panel.inbox-plan", null,
        h("div.inbox-plan-head", null, h("h3", null, active ? "轉換計劃" : "上次轉換計劃"),
          current.id ? h("span.small.mono", { title: "計劃代號" }, current.id) : null,
          h("span.badge", null, { running: "進行中", paused: "已暫停", done: "已結束", cancelled: "已取消" }[current.state]), actions),
        h("progress", { max: String(current.total), value: String(completed), "aria-label": "轉換進度" }),
        h("p.small.muted", null, text),
        current.state === "paused" ? h("p.small.warn", null, `暫停原因：${current.pause_reason_label || "原因未記錄"}` + (current.batch ? `（${current.batch}）` : "")) : null,
        quota, active && current.gate ? h("p.small.muted", null, current.gate) : null,
        active && current.last_error ? FX.errorBox(current.last_error) : null, items,
        shortlist.length ? h("p.small.muted", null, `${shortlist.length} 個已凍結並列入待篩選`) : null));
    }

    const DROP_ACTIONS = {
      moved: "已搬入收件", duplicate: "與收件已有檔重複，已刪除", ignored: "不認識的格式，未動",
      verify_failed: "複製後核對不一致，保留原檔", changed: "檔案仍在變動，稍後再搬", error: "搬移失敗，保留原檔",
      gave_up: "多次未能搬入，已停止重試", scanned: "已重新掃描收件", scan_deferred: "收件正在掃描，稍後再掃",
      planned: "已排進轉換計劃", plan_failed: "排進轉換計劃失敗",
    };
    function dropDetail(row) {
      if (row.action === "moved") return `→ ${row.rel || row.to}`;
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
      if (drop.enabled === false) { FX.clear(dropBox); return; }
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
          h("p.small.muted", null, "把交接包（Word、Markdown、純文字）放進投遞資料夾，會自動搬進收件、刪掉投遞處的原檔，" +
            "重新整理清單，並把能轉換的新想法排進轉換計劃。"),
          drop.last_error ? FX.errorBox(drop.last_error) : null,
          rows.length ? h("div.table-wrap", null, h("table.grid", null,
            h("thead", null, h("tr", null, ["時間", "檔案", "處理", "說明"].map((label) => h("th", null, label)))),
            h("tbody", null, rows))) : h("p.small.muted", null, "還沒有處理紀錄。"))));
    }

    let renderedPlan = "", pollCount = 0;
    loadGen().catch(() => {});
    async function refreshPlan() {
      const read = ++planRead;
      const wasActive = Boolean(plan?.plan);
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
      if (++pollCount % 5 === 0) loadGen().catch(() => {});
      if (pollCount % 3 === 1) refreshDrop().catch(() => {});
      const signature = JSON.stringify(plan);
      if (signature !== renderedPlan) {
        renderedPlan = signature;
        renderPlan();
      }
      syncControls();
      if (!planProblem && (catalogProblem || (wasActive && !plan.plan) || data?.expected?.owner !== plan.expected?.owner)) {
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
