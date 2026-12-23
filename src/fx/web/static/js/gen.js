/* 策略生成：導入思路說明，批量交給 AI 寫規則單、寫實現、抽查；看進度、答未決問題、凍結。
   導入的內容是別人寫的，一律當文本顯示（規則單、報告用簡單的 Markdown 渲染，全部經文本節點，不插入任何 HTML）。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const STEP = { sheet: "寫規則單", ruling: "併入裁定", impl: "寫實現", verify: "重新校驗", review: "抽查", freeze: "凍結" };
  const PROVIDER = { claude: "Claude Code CLI", codex: "Codex CLI" };
  const OUTCOME = { ok: "完成", error: "出錯", timeout: "超時", too_big: "輸出過大", cancelled: "已取消", quota: "額度用盡", no_start: "沒有啟動" };
  const BAD = new Set(["sheet_failed", "engine_gap", "impl_blocked", "impl_failed", "review_mismatch", "review_unclear", "review_failed", "interrupted", "cancelled", "quota", "error"]);
  const GOOD = new Set(["freezable", "frozen"]);
  const TFS = ["", "M1", "M5", "M15", "H1", "H4", "D1"];
  const NEEDS = new Set(["awaiting_ruling", "impl_blocked", "review_mismatch", "review_unclear", "engine_gap", "freezable"]);
  const FAILED = new Set(["sheet_failed", "impl_failed", "review_failed", "tunable_failed", "error", "interrupted", "quota", "state_corrupt"]);
  const isFailed = (r) => FAILED.has(r.state) || lastFreezeFailed(r);
  const needsAttention = (r) => r.state !== "superseded" &&
    (isFailed(r) || NEEDS.has(r.state) || r.sizing_review_candidate || r.recovery_hold || r.report_issue || !r.state);
  const active = (r) => ["queued", "running", "ai_pending"].includes(r.state);
  const TABS = [
    ["needs", "需要你處理", needsAttention],
    ["working", "進行中", active],
    ["imported", "待啟動", (r) => r.state === "imported"],
    ["all", "全部", (r) => r.state !== "superseded"],
  ];
  const FILTERS = [
    ["failed", "失敗或中斷", isFailed],
    ["regen", "可重新生成", (r) => /可重新生成/.test(r.state_label || "")],
    ["frozen", "已凍結", (r) => r.state === "frozen"],
    ["eliminated", "已淘汰", (r) => r.state === "eliminated"],
  ];

  function lastFreezeFailed(r) {
    return r.state === "freezable" && r.actions?.freeze &&
      (r.steps?.at(-1)?.step === "freeze" || r.last_step_label === STEP.freeze);
  }
  function stateCell(r, withReviewLink = false) {
    // 黃色只給「需要你處理」（與側欄徽章同一口徑）；失敗或中斷用紅色，免得看起來比徽章數字多
    const freezeFailed = lastFreezeFailed(r);
    const freezeQueued = r.state === "queued" && r.expected?.tasks?.[r.code]?.step === "freeze";
    const cls = freezeFailed || r.recovery_hold || (NEEDS.has(r.state) && r.state !== "freezable") ? "span.badge.warn" : GOOD.has(r.state) ? "span.badge.frozen"
      : FAILED.has(r.state) ? "span.badge.fault" : r.state === "running" ? "span.badge.run" : "span.badge";
    const phase = r.state === "running" ? r.current_phase : null;
    const label = freezeFailed ? "凍結未完成" : freezeQueued ? "凍結排隊中" : phaseLabel(phase) || r.state_label;
    const reportIssue = withReviewLink && (r.report_issue || (!r.state && "作業狀態待確認"));
    const kids = [h(reportIssue ? "span.badge.warn" : cls, { title: r.state === "frozen" ? "" : r.state_note || "" }, reportIssue || label)];
    if (r.recovery_hold) kids.push(h("small", null, "　上次工作中斷，請核對已有產物後再繼續。"));
    if (phase && !reportIssue) kids.push(" ", h("span.small.muted", { title: `開始於 ${FX.fmtTime(r.current_phase_started)}` }, secs(phaseElapsed(r))));
    if (withReviewLink && r.sizing_review_candidate) kids.push(" ", h("a.strategy-table-link", {
      href: "#/gen/" + encodeURIComponent(r.code) + "?review=sizing", onclick: (e) => e.stopPropagation(),
    }, "人工複審倉位"));
    return h("span", null, kids);
  }
  const secs = (s) => (s === null || s === undefined ? "—" : s < 90 ? FX.num(s, 0) + " 秒" : FX.durationText(s));
  const phaseLabel = (phase) => ({ verify: "平台校驗", verify_lint: "檢查規則單", verify_prepare: "準備校驗",
    verify_parameters: "檢查參數", verify_full_run_1: "首次完整回測", verify_cut_points: "準備截斷點",
    verify_full_run_2: "第二次完整回測", verify_truncation: "截斷驗證", verify_write_record: "寫入校驗記錄",
    sample: "平台抽樣", review_prepare: "準備核算腳本", review_calc: "平台核算", review_conclusion: "生成抽查結論" }[phase] || "");
  const phaseElapsed = (r) => r.current_phase_started ? Math.max(0, (Date.now() - Date.parse(r.current_phase_started)) / 1000) : null;

  // ── 簡單的 Markdown 渲染（只產生 DOM 節點，不經 innerHTML）──────────
  function inline(text) {
    const out = [];
    const re = /(\*\*[^*]+\*\*|`[^`]+`)/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) out.push(text.slice(last, m.index));
      const t = m[0];
      out.push(t.startsWith("**") ? h("strong", null, t.slice(2, -2)) : h("code", null, t.slice(1, -1)));
      last = m.index + t.length;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }
  FX.md = function (src) {
    const root = h("div.md");
    const lines = String(src || "").replace(/\r\n/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (/^\s*```/.test(line)) {
        const buf = [];
        i++;
        while (i < lines.length && !/^\s*```/.test(lines[i])) buf.push(lines[i++]);
        i++;
        root.appendChild(h("pre.code", null, buf.join("\n")));
        continue;
      }
      const hm = line.match(/^(#{1,6})\s+(.*)$/);
      if (hm) { root.appendChild(h("h" + Math.min(6, hm[1].length + 2), null, inline(hm[2]))); i++; continue; }
      if (/^\s*\|/.test(line)) {
        const rows = [];
        while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
        const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        const body = rows.filter((r) => !/^\s*\|?\s*:?-{2,}/.test(r));
        const head = body.shift();
        root.appendChild(h("div.table-wrap", null, h("table.grid.small", null,
          head ? h("thead", null, h("tr", null, cells(head).map((c) => h("th", null, inline(c))))) : null,
          h("tbody", null, body.map((r) => h("tr", null, cells(r).map((c) => h("td", null, inline(c)))))))));
        continue;
      }
      if (/^\s*([-*]|\d+\.)\s+/.test(line)) {
        const ul = h("ul");
        while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
          const lm = lines[i].match(/^(\s*)([-*]|\d+\.)\s+(.*)$/);
          const depth = Math.min(4, Math.floor(lm[1].replace(/\t/g, "  ").length / 2));
          const numbered = /^\d+\.$/.test(lm[2]);          // 編號列表保留原文的編號（不重新數）
          ul.appendChild(h("li", { style: { marginLeft: depth ? depth * 18 + "px" : null, listStyleType: numbered ? "none" : null } },
            numbered ? h("span.muted", null, lm[2] + " ") : null, inline(lm[3])));
          i++;
        }
        root.appendChild(ul);
        continue;
      }
      if (/^\s*>/.test(line)) {
        const buf = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
        root.appendChild(h("blockquote", null, buf.join("\n")));
        continue;
      }
      if (!line.trim()) { i++; continue; }
      const buf = [];
      while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s|\s*```|\s*\||\s*([-*]|\d+\.)\s+|\s*>)/.test(lines[i])) buf.push(lines[i++]);
      root.appendChild(h("p", null, inline(buf.join(" "))));
    }
    return root;
  };

  // ── 列表 ────────────────────────────────────────────
  FX.views.genList = function (main) {
    FX.setTitle("策略生成");
    let data = null, sel = new Set(), switchingProvider = false, dead = false, confirmed = false;
    let genTab = "needs", genQuery = "", showSuperseded = false;
    const msg = h("div");
    const banner = h("div");
    const provider = h("select", { id: "gen-provider" }, Object.entries(PROVIDER).map(([value, name]) =>
      h("option", { value }, name)));
    const roles = ["sheet", "impl", "review"];
    const roleNames = { sheet: "規則單 Agent", impl: "實現 Agent", review: "抽查 Agent" };
    const roleSelects = Object.fromEntries(roles.map((role) => [role, h("select", { "aria-label": roleNames[role] })]));
    const roleSignatures = {};
    let agentsSupported = false;
    let savingRoles = false;
    roles.forEach((role) => roleSelects[role].addEventListener("change", async () => {
      savingRoles = true;
      roles.forEach((r) => { roleSelects[r].disabled = true; });
      await act("/api/gen/agents", { roles: Object.fromEntries(roles.map((r) => [r, roleSelects[r].value || null])) }, "已更新角色 Agent");
      savingRoles = false;
      render();
    }));
    provider.disabled = true;
    provider.addEventListener("change", async () => {
      switchingProvider = true;
      provider.disabled = true;
      await act("/api/gen/provider", { provider: provider.value }, "已切換策略生成工具");
      switchingProvider = false;
      provider.value = data.settings.provider;
      provider.disabled = !confirmed;
    });
    const listBox = h("div.gen-worklist", null, FX.loading());
    const importBox = h("div");
    const readNotice = h("div");
    const summary = h("div.gen-conclusion", { "aria-live": "polite" });
    const settingsNote = h("p.small.muted");
    let editor = null;
    const roleToolbar = h("div.gen-role-toolbar", null,
      h("label", { for: "gen-provider" }, "策略生成工具", provider),
      ...roles.map((role) => h("label", null, roleNames[role], roleSelects[role])));
    const settings = h("div.panel.gen-settings#gen-settings", { hidden: true }, roleToolbar, settingsNote);
    const settingsButton = h("button.btn", { type: "button", "aria-controls": settings.id, "aria-expanded": "false",
      onclick: () => {
        settings.hidden = !settings.hidden;
        settingsButton.setAttribute("aria-expanded", String(!settings.hidden));
      } }, "生成設定");
    const importButton = h("button.btn.primary", { type: "button", disabled: true, "aria-controls": "gen-import",
      "aria-expanded": "false", onclick: () => {
        if (!editor) return;
        editor.element.open = !editor.element.open;
        importButton.setAttribute("aria-expanded", String(editor.element.open));
      } }, "導入思路說明");
    main.append(h("div.page-head.gen-heading", null, h("div", null, h("h2", null, "策略生成"), summary),
      h("div.toolbar", null, settingsButton, importButton)), readNotice, banner, msg, settings, importBox, listBox);

    let lastReadAt = null;
    function setConfirmed(value) {
      confirmed = value;
      if (!value) FX.clear(summary);
      // 草稿、搜尋和勾選可繼續使用；操作等重新讀到當前任務才開放。
      for (const group of [bar, importBox.querySelector(".gen-import-submit")]) {
        if (group) group.inert = !value;
      }
      provider.disabled = !value || switchingProvider;
      roles.forEach((role) => { roleSelects[role].disabled = !value || savingRoles; });
      const resume = banner.querySelector("button");
      if (resume) resume.disabled = !value;
      editor?.updateControls();
      syncAll();
    }
    const poll = FX.visiblePoll(async (signal) => {
      try {
        const d = await FX.get("/api/gen", { signal });
        if (signal.aborted) return;
        if (!Array.isArray(d?.tasks) || !d.queue || !d.settings) throw new Error("生成任務資料不完整，請重新整理。");
        const problem = FX.generationProblem(d);
        if (!problem || !data) {
          // 保留勾選只適用於同一個任務步驟。同代號已換任務或服務時須重新選取。
          const changed = [...sel].filter((code) => data?.expected && d.expected &&
            (data.expected.owner !== d.expected.owner ||
              JSON.stringify(data.expected.tasks?.[code]) !== JSON.stringify(d.expected.tasks?.[code])));
          changed.forEach((code) => sel.delete(code));
          if (changed.length) FX.fill(msg, h("div.warn", { role: "status" }, changed.join("、") + " 的任務已更新，請核對後重新勾選。"));
          data = d;
        }
        confirmed = !problem;
        render();
        lastReadAt = new Date().toISOString();
        FX.fill(readNotice, problem ? h("div.warn", { role: "status" }, problem) : null);
        setConfirmed(!problem);
        return data.tasks.some(active) ? 3000 : 15000;
      } catch (e) {
        if (signal.aborted) return;
        setConfirmed(false);
        if (lastReadAt) FX.sourceFailure(readNotice, lastReadAt, "生成任務", e);
        else FX.fill(listBox, FX.errorBox(e.message, refresh));
        return 15000;
      }
    }, () => {
      setConfirmed(false);
      if (data) FX.fill(readNotice, h("p.small.muted", { role: "status" }, "正在更新生成任務…"));
    });
    function refresh() { return poll.refresh(true); }
    function act(path, body, okText) {
      if (dead || !confirmed) return Promise.resolve();
      FX.clear(msg);
      return FX.postGeneration(data, path, body, body.codes).then((r) => {
        // An accepted step is expected to change its revision on the next read.
        for (const code of body.codes || []) if (r.results?.[code]?.ok) sel.delete(code);
        const errs = Object.entries(r.results || {}).filter(([, v]) => !v.ok).map(([k, v]) => `${k}：${v.error}`);
        if (errs.length) msg.appendChild(FX.errorBox(errs.join("\n")));
        else if (okText) msg.appendChild(h("div.ok", null, okText));
        return refresh();
      }).catch((e) => {
        msg.appendChild(FX.errorBox(e.message));
        if (e.status === 409 || e.status === 503) { setConfirmed(false); return refresh(); }
      });
    }
    // 列表的 DOM 節點保持穩定：工具列只建一次；每行按代號建一次，刷新時只改內容變了的格子，
    // 正要點的按鈕和勾選框不會因為每幾秒的刷新而被換掉。
    let bar = null, tabBar = null, table = null, tbody = null, emptyBox = null, sortKey = "updated", asc = false, allCb = null;
    let startSelected = null, cancelSelected = null, selectedNotice = null, search = null, otherFilter = null;
    const rowEls = new Map();        // code → {tr, cells: {key: {td, sig}}, cb}
    const cols = [
      { key: "sel", label: "", sortable: false },
      { key: "name", label: "策略", get: (r) => r.name || r.code, sig: (r) => [r.code, r.name].join("|"),
        fmt: (r) => h("a.strategy-table-link", { href: "#/gen/" + encodeURIComponent(r.code), title: r.name || r.code,
          onclick: (e) => e.stopPropagation() }, r.name || r.code) },
      { key: "code", label: "代號", optional: true, get: (r) => r.code, sig: (r) => r.code, fmt: (r) => h("code", { title: r.code }, r.code) },
      { key: "symbol", label: "品種", optional: true, get: (r) => r.symbol || "", sig: (r) => r.symbol || "", fmt: (r) => r.symbol || "—" },
      { key: "state_label", label: "狀態", get: (r) => r.state_label, sig: (r) => [r.state, r.state_label, r.state_note, r.report_issue, r.recovery_hold, r.sizing_review_candidate, lastFreezeFailed(r), r.current_phase, r.current_phase_started, Math.floor(phaseElapsed(r) || 0)].join("|"), fmt: (r) => stateCell(r, true) },
      { key: "last_step_seconds", label: "最近一步耗時", num: true, optional: true, get: (r) => r.last_step_seconds,
        sig: (r) => `${r.last_step_label}|${r.last_step_seconds}`, fmt: (r) => r.last_step_seconds === null || r.last_step_seconds === undefined ? "—" : `${r.last_step_label} ${secs(r.last_step_seconds)}` },
      { key: "updated", label: "更新時間", optional: true, get: (r) => FX.toSec(r.updated), sig: (r) => `${r.updated}`, fmt: (r) => FX.timeNode(r.updated) },
      { key: "action", label: "", sortable: false, sig: (r) => [r.state, r.report_issue, r.actions?.freeze, lastFreezeFailed(r)].join("|"),
        fmt: (r) => h("a.gen-open", { href: "#/gen/" + encodeURIComponent(r.code), onclick: (e) => e.stopPropagation() },
          r.report_issue ? "核對進度" : r.state === "awaiting_ruling" ? "去裁定" : isFailed(r) ? "查看原因"
            : r.state === "freezable" && r.actions?.freeze ? "確認凍結" : active(r) ? "查看進度" : "查看詳情") },
    ];
    function buildTable() {
      const ths = cols.map((c) => {
        const th = h("th", { scope: "col", class: (c.num ? "num " : "") + (c.optional ? "hide-narrow " : "") + (c.sortable === false ? "" : "sortable") });
        if (c.sortable !== false) th.appendChild(h("button.grid-sort", { type: "button", "data-focus-key": `gen-sort-${c.key}`,
          onclick: () => { if (sortKey === c.key) asc = !asc; else { sortKey = c.key; asc = !c.num; } order(); },
        }, c.label));
        else th.textContent = c.label;
        if (c.key === "sel") {
          // 全選只作用於當前分頁＋搜尋下看得見的行
          allCb = h("input", { type: "checkbox", title: "全選目前列出的策略", "aria-label": "全選目前列出的策略",
            onchange: (e) => {
              for (const ent of rowEls.values()) {
                if (ent.tr.hidden) continue;
                ent.cb.checked = e.target.checked;
                if (e.target.checked) sel.add(ent.row.code); else sel.delete(ent.row.code);
              }
              syncAll();
            } });
          th.appendChild(allCb);
        }
        c.th = th;
        th.dataset.field = c.key;
        return th;
      });
      tbody = h("tbody");
      table = h("div.table-wrap", null, h("table.grid.gen-table", null, h("thead", null, h("tr", null, ths)), tbody));
    }
    function makeRow(r) {
      const cb = h("input", { type: "checkbox", "aria-label": "選取 " + r.code, onclick: (e) => e.stopPropagation(),
        onchange: (e) => { if (e.target.checked) sel.add(r.code); else sel.delete(r.code); syncAll(); } });
      const tr = h("tr.clickable");
      const cells = {};
      for (const c of cols) {
        const td = h("td", { class: (c.num ? "num " : "") + (c.optional ? "hide-narrow " : "") });
        td.dataset.field = c.key;
        if (c.key === "sel") td.appendChild(cb);
        cells[c.key] = { td, sig: null };
        tr.appendChild(td);
      }
      const ent = { tr, cells, cb, row: r };
      tr.addEventListener("click", () => FX.go("#/gen/" + encodeURIComponent(ent.row.code)));
      return ent;
    }
    function updateRow(ent, r) {
      ent.row = r;
      ent.cb.checked = sel.has(r.code);
      for (const c of cols) {
        if (c.key === "sel") continue;
        const sig = c.sig(r);
        const cell = ent.cells[c.key];
        if (cell.sig === sig) continue;
        cell.sig = sig;
        FX.fill(cell.td, c.fmt(r));
      }
    }
    const supLabel = h("span");
    const supToggle = h("label.small.muted", { title: "被新版本取代的舊策略，只留作記錄" },
      h("input", { type: "checkbox", onchange: (e) => { showSuperseded = e.target.checked; applyFilter(); } }), " ", supLabel);
    supToggle.label = supLabel;
    function syncAll() {
      if (!allCb) return;
      const vis = [...rowEls.values()].filter((ent) => !ent.tr.hidden);
      const n = vis.filter((ent) => sel.has(ent.row.code)).length;
      allCb.checked = vis.length > 0 && n === vis.length;
      allCb.indeterminate = n > 0 && n < vis.length;
      allCb.disabled = vis.length === 0;
      const selectedTasks = (data?.tasks || []).filter((t) => sel.has(t.code));
      const cancellable = selectedTasks.filter((t) => ["queued", "running"].includes(t.state));
      if (bar) bar.hidden = !selectedTasks.length;
      if (startSelected) startSelected.disabled = !confirmed || !selectedTasks.length;
      if (cancelSelected) cancelSelected.disabled = !confirmed || !cancellable.length;
      if (selectedNotice) selectedNotice.textContent = selectedTasks.length && !cancellable.length
        ? "所選任務目前沒有可取消的排隊或執行中項目。" : selectedTasks.length ? `已選 ${selectedTasks.length} 項；可取消 ${cancellable.length} 項。` : "請先選取任務。";
    }
    function switchTab(key) {
      genTab = key;
      showSuperseded = false;
      supToggle.querySelector("input").checked = false;
      applyFilter();
    }
    function applyFilter() {
      if (!tabBar) return;
      const test = [...TABS, ...FILTERS].find(([k]) => k === genTab)[2];
      const counts = Object.fromEntries(TABS.map(([k, , f]) => [k, data.tasks.filter(f).length]));
      for (const b of tabBar.querySelectorAll("button[data-tab]")) {
        const [, label] = TABS.find(([k]) => k === b.dataset.tab);
        const count = counts[b.dataset.tab];
        b.hidden = b.dataset.tab === "imported" && !count && genTab !== "imported";
        FX.fill(b, label, b.dataset.tab !== "all" && count ? h("span.n", null, String(count)) : null);
        b.classList.toggle("on", b.dataset.tab === genTab);
        b.setAttribute("aria-pressed", b.dataset.tab === genTab ? "true" : "false");
      }
      const nSup = data.tasks.filter((r) => r.state === "superseded").length;
      otherFilter.value = FILTERS.some(([k]) => k === genTab) ? genTab : "";
      supToggle.hidden = !nSup || genTab !== "all";
      FX.fill(supToggle.label, `顯示已被取代（${nSup}）`);
      let visible = 0;
      for (const ent of rowEls.values()) {
        const r = ent.row;
        const hit = !genQuery || `${r.code} ${r.name || ""}`.toLowerCase().includes(genQuery);
        ent.tr.hidden = !((test(r) || (genTab === "all" && showSuperseded && r.state === "superseded")) && hit);
        if (!ent.tr.hidden) visible++;
        // 換分頁或搜尋後，看不見的行取消勾選，免得「啟動／取消所選」動到畫面外的策略
        if (ent.tr.hidden && sel.has(r.code)) { sel.delete(r.code); ent.cb.checked = false; }
      }
      table.hidden = !visible;
      table.classList.toggle("gen-brief", genTab === "needs");
      if (visible || !confirmed) FX.clear(emptyBox);
      else if (genQuery) FX.fill(emptyBox, FX.empty("這個分類沒有符合的策略",
        genTab === "all" ? "請換個名稱或代號搜尋。" : "可切換到「全部」搜尋其他作業。"));
      else if (genTab !== "needs") FX.fill(emptyBox, FX.empty("目前沒有這類作業"));
      else FX.clear(emptyBox);
      syncAll();
    }
    function order() {
      const focused = tbody?.contains(document.activeElement) ? document.activeElement : null;
      const c = cols.find((x) => x.key === sortKey);
      for (const x of cols) if (x.th) {
        x.th.className = (x.num ? "num " : "") + (x.optional ? "hide-narrow " : "") + (x.sortable === false ? "" : "sortable") + (x.key === sortKey ? (asc ? " asc" : " desc") : "");
        if (x.sortable !== false) {
          if (x.key === sortKey) x.th.setAttribute("aria-sort", asc ? "ascending" : "descending");
          else x.th.removeAttribute("aria-sort");
        }
      }
      const ents = [...rowEls.values()];
      if (c) ents.sort((a, b) => {
        const x = c.get(a.row), y = c.get(b.row);
        if (x === y) return 0;
        if (x === null || x === undefined) return 1;
        if (y === null || y === undefined) return -1;
        return (x < y ? -1 : 1) * (asc ? 1 : -1);
      });
      // 只在順序真的變了時才移動節點（移動不會換掉節點本身）
      const cur = [...tbody.children];
      if (ents.length !== cur.length || ents.some((e, i) => e.tr !== cur[i])) for (const e of ents) tbody.appendChild(e.tr);
      if (focused?.isConnected && !focused.closest("tr")?.hidden) focused.focus({ preventScroll: true });
    }
    function render() {
      FX.clear(banner);
      if (data.queue.paused) banner.appendChild(h("div.warn", null, "隊列已暫停：" + (data.queue.reason || "額度用盡") + "　",
        h("button.btn", { disabled: !confirmed, onclick: () => act("/api/gen/resume", {}, "隊列已恢復") }, "恢復隊列")));
      const st = data.settings;
      if (!switchingProvider && document.activeElement !== provider) {
        provider.value = st.provider;
        provider.disabled = !confirmed;
      }
      const agents = st.agents || {};
      agentsSupported = Object.prototype.hasOwnProperty.call(st, "agents") && Object.prototype.hasOwnProperty.call(st, "agent_roles");
      roles.forEach((role) => roleSelects[role].parentElement && (roleSelects[role].parentElement.hidden = !agentsSupported));
      if (!savingRoles && agentsSupported) roles.forEach((role) => {
        const select = roleSelects[role], chosen = (st.agent_roles || {})[role] || "";
        const bound = chosen && agents[chosen];
        const signature = JSON.stringify([Object.entries(agents), chosen, bound ? null : chosen ? "unavailable" : "fallback"]);
        if (roleSignatures[role] !== signature) {
          const choices = FX.genTool.agentOptions(agents, chosen);
          // 短名稱足以辨認時，把工具與模型代號留在提示裡。同名和不可用的選項保留完整說明。
          const names = choices.map((option) => agents[option.value]?.name);
          choices.forEach((option, i) => {
            const name = names[i];
            if (name && !option.disabled && names.indexOf(name) === names.lastIndexOf(name)) {
              option.title = option.textContent;
              option.label = name;
            }
          });
          select.title = choices.find((option) => option.value === chosen)?.textContent || "";
          select.replaceChildren(...choices);
          roleSignatures[role] = signature;
        }
        if (document.activeElement !== select && select.value !== chosen) select.value = chosen;
        select.disabled = !confirmed || savingRoles;
      });
      if (!editor && st.upload_max_kb && data.symbols?.length) {
        editor = importForm(data, (added) => {
          if (added) {
            search.value = genQuery = "";
            switchTab("imported");
          }
          return refresh();
        }, () => confirmed && !dead ? data : null);
        importBox.appendChild(editor.element);
        importButton.disabled = false;
        importButton.setAttribute("aria-expanded", String(editor.element.open));
        editor.element.addEventListener("toggle", () => importButton.setAttribute("aria-expanded", String(editor.element.open)));
      }
      sel = new Set([...sel].filter((c) => data.tasks.some((t) => t.code === c)));
      if (confirmed && genTab === "imported" && !data.tasks.some((t) => t.state === "imported")) {
        genTab = data.tasks.some(active) ? "working" : "needs";
      }
      if (!bar) {
        FX.clear(listBox);
        selectedNotice = h("span.small.muted", { role: "status" }, "請先選取任務。");
        startSelected = h("button.btn.primary", { disabled: true, onclick: () => {
          const codes = [...sel].filter((code) => data.tasks.some((t) => t.code === code));
          if (!codes.length) { selectedNotice.textContent = "請先選取任務，再啟動或繼續。"; return; }
          act("/api/gen/start", { codes }, "已加入隊列");
        } }, "啟動／繼續所選");
        cancelSelected = h("button.btn", { disabled: true, onclick: () => {
          const codes = data.tasks.filter((t) => sel.has(t.code) && ["queued", "running"].includes(t.state)).map((t) => t.code);
          if (!codes.length) { selectedNotice.textContent = "所選任務沒有可取消的排隊或執行中項目，未送出取消請求。"; return; }
          if (!window.confirm(`確認取消 ${codes.length} 項生成任務？範圍：${codes.join("、")}。只取消目前排隊或執行中的項目。`)) return;
          act("/api/gen/cancel", { codes }, "已取消");
        } }, "取消所選");
        bar = h("div.toolbar.gen-actions", null, startSelected, cancelSelected, selectedNotice);
        search = h("input", { type: "search", "aria-label": "搜尋代號或名稱", placeholder: "搜尋代號或名稱", value: genQuery,
          oninput: (e) => { genQuery = e.target.value.trim().toLowerCase(); applyFilter(); } });
        otherFilter = h("select", { "aria-label": "其他分類", onchange: (e) => switchTab(e.target.value || "needs") },
          h("option", { value: "" }, "其他分類"), FILTERS.map(([key, label]) => h("option", { value: key }, label)));
        tabBar = h("div.toolbar.gen-tabs", null, h("span.seg-btns", null, TABS.map(([key, label]) => {
          const b = h("button", { type: "button", onclick: () => switchTab(key) }, label);
          b.dataset.tab = key;
          return b;
        })), otherFilter, supToggle, search);
        buildTable();
        emptyBox = h("div");
        listBox.append(tabBar, bar, emptyBox, table);
      }
      const noteText = st.timeout_minutes == null ? "尚未取得生成工具設定。" :
        `預設模型 ${st.model || "CLI 預設"} · 推理強度 ${st.effort} · 生成上限 ${st.timeout_minutes} 分鐘 · 校驗上限 ${st.verify_timeout_minutes || 60} 分鐘 · 最多同時執行 ${data.queue.max_parallel} 項`;
      if (settingsNote.textContent !== noteText) settingsNote.textContent = noteText;
      if (confirmed) {
        const n = data.tasks.filter(needsAttention).length;
        const failed = data.tasks.some((r) => needsAttention(r) && isFailed(r));
        const level = failed ? "fault" : n || data.queue.paused ? "warn" : "ok";
        const text = n ? `${n} 項作業需要你處理` : data.queue.paused ? "生成已暫停" : "目前沒有需要處理的作業";
        if (summary.textContent !== text || summary.dataset.level !== level) {
          summary.dataset.level = level;
          FX.fill(summary, h("span.dot." + level, { "aria-hidden": "true" }), text);
        }
      }
      const codes = new Set(data.tasks.map((t) => t.code));
      for (const [code, ent] of rowEls) if (!codes.has(code)) { ent.tr.remove(); rowEls.delete(code); }
      for (const t of data.tasks) {
        let ent = rowEls.get(t.code);
        if (!ent) { ent = makeRow(t); rowEls.set(t.code, ent); }
        updateRow(ent, t);
      }
      order();
      applyFilter();
    }
    setConfirmed(false);
    refresh();
    return { preserveOnThemeChange: true, destroy() { dead = true; poll.destroy(); } };
  };

  function importForm(data, after, currentView) {
    const st = data.settings, maxBytes = st.upload_max_kb * 1024;
    const items = [];
    const hasControlChars = (text) => /[\u0000-\u0008\u000B\u000C\u000E-\u001F]/.test(text);
    const textError = (text) => hasControlChars(text)
      ? "內容不是純文本（含控制字符）" : !String(text || "").trim() ? "內容是空的" : null;
    const rows = h("div");
    const out = h("div");
    const auto = h("input", { type: "checkbox", "aria-describedby": "gen-freeze-hint" });
    const symSel = (v) => h("select", null, data.symbols.map((s) => h("option", { value: s, selected: s === v }, s)));
    const tfSel = () => h("select", null, TFS.map((t) => h("option", { value: t }, t || "交給 AI 按原文定")));
    function addItem(filename, text, err) {
      err = err || textError(text);
      const code = h("input", { placeholder: "留空自動生成",
        title: "用小寫英文字母開頭，只能用小寫英文、數字和底線，最多 48 字，不能重複。" });
      const bytes = new Blob([text]).size;
      const size = bytes < 1024 ? `${bytes} B` : FX.num(bytes / 1024, 1) + " KB";
      items.push({ filename, text, err, size, code, sym: symSel("EURUSD"), tf: tfSel() });
      draw();
    }
    function draw() {
      FX.clear(rows);
      items.forEach((it, i) => rows.appendChild(h("div.gen-item", null,
        h("div.gen-file", { title: it.err ? null : it.size }, it.filename || "貼上的文字"),
        it.err ? h("span.neg", null, it.err) : [h("label", null, "代號 ", it.code), h("label", null, "品種 ", it.sym), h("label", null, "判定週期 ", it.tf)],
        h("button.btn", { onclick: () => { items.splice(i, 1); draw(); } }, "移除"))));
      updateImportControls();
    }
    function takeFiles(files) {
      for (const f of files) {
        if (!/\.(md|markdown|txt)$/i.test(f.name)) { addItem(f.name, "", "只收 .md / .markdown / .txt 文本文件"); continue; }
        if (f.size > maxBytes) { addItem(f.name, "", `超過 ${st.upload_max_kb} KB 上限`); continue; }
        const rd = new FileReader();
        rd.onload = () => {
          const t = String(rd.result || "");
          addItem(f.name, t, null);
        };
        rd.readAsText(f, "utf-8");
      }
    }
    const fileInput = h("input", { type: "file", hidden: true, multiple: true, accept: ".md,.markdown,.txt,text/markdown,text/plain", onchange: (e) => { takeFiles(e.target.files); e.target.value = ""; } });
    const drop = h("div.gen-drop", {
      ondragover: (e) => { e.preventDefault(); drop.classList.add("over"); },
      ondragleave: () => drop.classList.remove("over"),
      ondrop: (e) => { e.preventDefault(); drop.classList.remove("over"); takeFiles(e.dataTransfer.files); },
    }, fileInput, h("div.toolbar", null, "拖放檔案到這裡，或",
      h("button.btn", { type: "button", onclick: () => fileInput.click(), "aria-describedby": "gen-file-hint" }, "選擇檔案")),
      h("span.small.muted#gen-file-hint", null, `.md、.markdown、.txt · 每份最多 ${st.upload_max_kb} KB · 一次最多 ${st.upload_max_files} 份`));
    const paste = h("textarea", { rows: 3, "aria-label": "貼上策略思路", placeholder: "也可以在這裡貼上策略思路…" });
    const importStatus = h("p.small.muted", { "aria-live": "polite" });
    let goButton, importPending = false, importPendingCount = 0;
    const addPaste = h("button.btn", { disabled: true, onclick: () => {
      const t = paste.value;
      if (!t.trim() && !hasControlChars(t)) { importStatus.textContent = "請先貼上非空白文字，再加入內容。"; return; }
      if (new Blob([t]).size > maxBytes) { out.replaceChildren(FX.errorBox(`超過 ${st.upload_max_kb} KB 上限`)); return; }
      addItem("", t, null); paste.value = ""; updateImportControls();
    } }, "加入粘貼的文字");
    paste.addEventListener("input", updateImportControls);
    function updateImportControls() {
      const valid = items.filter((x) => !x.err);
      addPaste.disabled = !paste.value.trim() && !hasControlChars(paste.value);
      if (goButton) goButton.disabled = importPending || !valid.length || !currentView();
      importStatus.textContent = importPending ? `正在送出 ${importPendingCount} 份內容…`
        : valid.length ? `已準備 ${valid.length} 份有效內容`
        : items.length ? "沒有有效內容，請檢查上方提示。"
          : "尚無可導入內容";
    }
    const go = h("button.btn.primary", { disabled: true,
      onclick: () => {
        const view = currentView();
        if (importPending || !view) return;
        const ok = items.filter((x) => !x.err);
        if (!ok.length) { importStatus.textContent = "沒有有效內容，未送出導入請求。"; updateImportControls(); return; }
        const submitted = new Set(ok);
        importPending = true;
        importPendingCount = ok.length;
        updateImportControls();
        FX.postGeneration(view, "/api/gen/import", { auto_freeze: auto.checked, items: ok.map((x) => ({ filename: x.filename, text: x.text, code: x.code.value.trim(), symbol: x.sym.value, tf_hint: x.tf.value || null })) })
          .then((r) => {
            const bad = r.results.filter((x) => !x.ok), good = r.results.filter((x) => x.ok);
            out.replaceChildren(...(good.length ? [h("div.ok", null, "已導入：" + good.map((x) => x.code).join("、") + "。在下面的列表裡勾選後點「啟動／繼續所選」。")] : []),
              ...(bad.length ? [FX.errorBox(bad.map((x) => `${x.filename || "粘貼的文本"}：${x.error}`).join("\n"))] : []));
            for (let i = items.length - 1; i >= 0; i--) if (submitted.has(items[i])) items.splice(i, 1);
            draw();
            after(good.length);
          }).catch((e) => {
            out.replaceChildren(FX.errorBox(e.message));
            if (e.status === 409 || e.status === 503) after();
          }).finally(() => { importPending = false; importPendingCount = 0; updateImportControls(); });
      },
    }, "導入");
    goButton = go;
    updateImportControls();
    const element = h("details.panel.gen-import#gen-import", { open: !data.tasks.length },
      h("summary", null, "導入策略思路", h("span.small.muted", null, "每份建立一項任務，導入後再啟動。")),
      h("div.gen-sources", null, drop, h("div.gen-paste", null, paste, addPaste)), rows,
      h("div.gen-import-submit", null,
        h("div.gen-freeze", null, h("label", null, auto, "抽查通過後自動凍結"),
          h("span.small.muted#gen-freeze-hint", null, "未勾選時由你手動凍結。校驗通過且零成交時可略過抽查。")),
        importStatus, go), out);
    return { element, updateControls: updateImportControls };
  }

  // ── 詳情 ────────────────────────────────────────────
  function formalProgress(code, progress, regenerate) {
    const tones = { tune: "run", screen: "run", observing: "run", shadow: "ok", live: "ok", other: "idle" };
    const result = Number.isInteger(progress?.version) && progress.version > 0 &&
      Object.hasOwn(tones, progress.group) && progress.label ? progress : null;
    const pending = !result || (result.group === "other" &&
      !["淘汰", "待重調", "擱置", "示例與驗收"].includes(result.subgroup));
    const label = pending ? "正式進度待確認" : result.subgroup === "淘汰" ? "已淘汰 · " + result.label : result.label;
    const reason = [pending && result?.label !== label ? result?.label : "", result?.reason].filter(Boolean).join("。")
      || (pending ? "尚未核實當前版本的調優或篩選紀錄。" : "");
    const stopped = result?.group === "other" && ["淘汰", "待重調"].includes(result.subgroup);
    const canExplore = stopped && result.can_explore === true;
    const tone = pending || result.attention ? "warn" : tones[result.group];
    const href = /^#\/(strategies|screen|shadow|real|gen)(?:[/?]|$)/.test(result?.href) ? result.href : "";
    const catalog = "#/strategies/" + encodeURIComponent(code);
    const record = href === "#/gen/" + encodeURIComponent(code) ? null
      : h(stopped ? "a.gen-record" : "a.btn.primary", { href: href || catalog },
        href && result.action ? result.action : "核對策略紀錄");
    return h("section.panel.gen-verdict.gen-screen-next", null,
      h("div.gen-result", null,
        h("h3", { role: "status" }, FX.dot(tone), " ", result ? `v${result.version} · ` : "", label),
        reason ? h("p", null, reason) : null),
      h("div.toolbar.gen-options", null,
        canExplore ? h("a.btn.primary", { href: catalog + "?view=manual-deep&version=" + result.version }, "手動調優") : null,
        stopped ? regenerate : null, record),
      canExplore ? h("p.gen-explain", null, "手動調優只在調參段比較參數，保留本版判定。重新生成會另建策略。") : null);
  }

  FX.views.gen = function (main, code) {
    FX.setTitle(code, "策略生成");
    let timer = null, dead = false;
    const title = h("h2", null, code), stamp = h("div.sub.mono");
    const decision = h("div"), newTask = h("div");
    const regenerate = FX.regenerationButton?.(newTask, { code });
    const box = h("div", null, FX.loading());
    const msg = h("div");
    const readNotice = h("div");
    let freezeSubmitting = false;
    const freezeError = h("div", { role: "status" });
    const freezeButton = h("button.btn.primary", { type: "button", "aria-describedby": "freeze-help", onclick: submitFreeze }, "凍結");
    main.appendChild(h("div.gen-detail", null,
      h("div.page-head.gen-heading", null, h("div", null, title, stamp),
        h("div.toolbar", null, h("a.btn", { href: "#/strategies/" + encodeURIComponent(code) }, "在策略庫打開"),
          h("a.btn", { href: "#/gen" }, "返回列表"))),
      msg, readNotice, decision, newTask, box));
    function send(d, path, body, okText) {
      if (dead || d !== writableDetail) return;
      FX.clear(msg);
      return FX.postGeneration(d, path, body, [code]).then((r) => {
        const errs = Object.entries((r && r.results) || {}).filter(([, v]) => !v.ok).map(([k, v]) => v.error);
        if (errs.length) msg.appendChild(FX.errorBox(errs.join("\n")));
        else if (okText) msg.appendChild(h("div.ok", null, okText));
        load();
      }).catch((e) => {
        msg.appendChild(FX.errorBox(e.message));
        if (e.status === 409 || e.status === 503) load();
      });
    }
    let readGeneration = 0, lastReadAt = null, lastDetail = null, writableDetail = null, sizingPending = false;
    async function submitFreeze() {
      const d = writableDetail;
      if (dead || !d?.actions.freeze || freezeSubmitting || freezeButton.disabled || !freezeButton.isConnected) return;
      if (!window.confirm("確認凍結這個版本？凍結會產生固定的版本號，供篩選與影子運行使用。之後若修改規則單或策略，須重新凍結成新版本。")) return;
      freezeSubmitting = true;
      freezeButton.disabled = true;
      freezeButton.textContent = "正在送出凍結…";
      FX.clear(msg);
      FX.clear(freezeError);
      try {
        await FX.postGeneration(d, `/api/gen/${encodeURIComponent(code)}/freeze`, {}, [code]);
      } catch (e) {
        if (!dead) FX.fill(freezeError, FX.errorBox(e.message));
      } finally {
        freezeSubmitting = false;
        if (!dead) {
          freezeButton.textContent = "正在確認凍結狀態…";
          load();
        }
      }
    }
    async function submitSizing(d, revision) {
      if (sizingPending || dead || d !== writableDetail) return;
      sizingPending = true;
      FX.clear(msg);
      try {
        await FX.postGeneration(d, `/api/gen/${encodeURIComponent(code)}/rerun`, { step: "verify", review_revision: revision }, [code]);
        if (!dead) msg.appendChild(h("div.ok", null, "這條策略已排入重新校驗。"));
      } catch (e) {
        if (!dead) msg.appendChild(FX.errorBox(e.message));
      } finally {
        sizingPending = false;
        if (!dead) load();
      }
    }
    function showEvidence(selector) {
      const target = box.querySelector(selector);
      if (!target) return;
      for (let node = target; node && node !== box; node = node.parentElement) {
        if (node.tagName === "DETAILS") node.open = true;
      }
      target.scrollIntoView({ block: "center" });
    }
    function load() {
      if (dead) return;
      if (timer) clearTimeout(timer);
      const generation = ++readGeneration;
      FX.get("/api/gen/" + encodeURIComponent(code)).then((d) => {
        if (dead || generation !== readGeneration) return;
        if (d.code !== code) throw new Error("策略代號不符，請重新整理。");
        const problem = FX.generationProblem(d);
        const active = ["running", "queued"].includes(d.state);
        FX.fill(readNotice, problem ? h("div.warn", { role: "status" }, problem) : null);
        // 待人工決定時保留正在填寫或確認的表單。任務已換步驟時不能沿用舊答案。
        const unchanged = !problem && !active && writableDetail?.expected && d.state === writableDetail.state &&
          d.state_label === writableDetail.state_label && d.state_note === writableDetail.state_note &&
          JSON.stringify(d.actions) === JSON.stringify(writableDetail.actions) && d.auto_freeze === writableDetail.auto_freeze &&
          d.name === writableDetail.name && d.symbol === writableDetail.symbol && d.tf_hint === writableDetail.tf_hint &&
          JSON.stringify(d.formal_progress) === JSON.stringify(writableDetail.formal_progress) &&
          JSON.stringify(writableDetail.expected) === JSON.stringify(d.expected);
        if (!unchanged) {
          const previous = lastDetail;
          if (!problem || !lastDetail) lastDetail = d;
          writableDetail = problem ? null : lastDetail;
          const sameTask = !previous?.expected || !lastDetail.expected || (previous.expected.owner === lastDetail.expected.owner &&
            JSON.stringify(previous.expected.tasks?.[code]) === JSON.stringify(lastDetail.expected.tasks?.[code]));
          render(lastDetail, sameTask);
        }
        if (!problem && !d.actions.freeze) FX.clear(freezeError);
        freezeButton.disabled = freezeSubmitting || !writableDetail?.actions.freeze;
        if (!freezeSubmitting) freezeButton.textContent = "凍結";
        lastReadAt = new Date().toISOString();
        timer = setTimeout(load, active ? 3000 : 15000);
      })
        .catch((e) => { if (dead || generation !== readGeneration) return;
          if (lastDetail) {
            writableDetail = null;
            render(lastDetail, true);
            if (!freezeSubmitting) freezeButton.textContent = "凍結";
            FX.sourceFailure(readNotice, lastReadAt, "生成詳情", e);
            if (e.status === 503) readNotice.appendChild(h("div.warn", { role: "status" }, e.message));
          }
          else FX.clear(box).appendChild(FX.errorBox(e.message, load));
          if (!dead) timer = setTimeout(load, lastDetail && ["running", "queued"].includes(lastDetail.state) ? 3000 : 15000);
        });
    }
    function render(d, sameTask) {
      const fields = Array.from(box.querySelectorAll("[data-focus-key]"));
      if (!sameTask) {
        const notes = fields.flatMap((el) => {
          if (el.tagName === "TEXTAREA" && el.value.trim()) return [h("pre.gen-log", null, el.value)];
          return el.checked ? [h("p", null, el.parentElement.textContent)] : [];
        });
        if (notes.length) FX.fill(msg, h("div.warn", { role: "status" }, "生成任務已更新，請核對目前步驟後再裁定。",
          h("details", null, h("summary", null, "上次未提交的裁定"), notes)));
      }
      const draft = new Map(Array.from(sameTask ? fields : [], (el) => [el.getAttribute("data-focus-key"),
        { value: el.value, checked: el.checked }]));
      const enabled = d === writableDetail;
      const post = (path, body, okText) => send(d, path, body, okText);
      const focusedKey = box.contains(document.activeElement) ? document.activeElement.getAttribute("data-focus-key") : null;
      const rendered = h("div");
      const a = d.actions;
      const freezeFailed = lastFreezeFailed(d);
      const freezeSetting = d.auto_freeze === true ? "自動凍結已開啟" : d.auto_freeze === false
        ? (a.freeze && !freezeFailed ? "自動凍結已關閉，等待手動凍結" : "自動凍結已關閉") : "自動凍結設定待確認";
      const frozen = d.state === "frozen";
      const progress = frozen && enabled ? d.formal_progress : null;
      const name = d.name || code;
      title.textContent = name;
      FX.setTitle(name, "策略生成");
      stamp.textContent = [progress?.symbol || d.symbol, frozen ? progress?.timeframe : d.tf_hint && "建議 " + d.tf_hint]
        .filter(Boolean).join(" · ");
      // The source form owns its own revision. Keep in-progress input outside the polling subtree.
      FX.fill(decision, frozen ? formalProgress(code, progress, regenerate) : null);
      newTask.hidden = !regenerate || !decision.contains(regenerate);
      if (enabled && (!sameTask || newTask.hidden)) {
        FX.clear(newTask);
        regenerate?.setAttribute("aria-expanded", "false");
      }
      const btns = [];
      if (a.start) btns.push(h("button.btn.primary", { onclick: () => post("/api/gen/start", { codes: [code] }, "已加入隊列") }, "繼續：" + a.start_label));
      if (a.cancel) btns.push(h("button.btn", { onclick: () => { if (window.confirm(`確認取消 ${code} 的生成任務？只取消目前排隊或執行中的步驟。`)) post("/api/gen/cancel", { codes: [code] }, "已取消"); } }, "取消"));
      if (a.freeze) btns.push(freezeButton);
      for (const s of a.rerun || []) btns.push(h("button.btn", { onclick: () => {
        if (confirm(`重新「${STEP[s]}」？之前這一步的產出會被覆蓋。`)) post(`/api/gen/${code}/rerun`, { step: s }, "已加入隊列");
      } }, "重新" + STEP[s]));
      btns.forEach((b) => { b.disabled = !enabled; });
      if (!frozen) {
        const reason = a.freeze_issue || d.state_note;
        rendered.appendChild(h("section.panel.gen-verdict", null,
          h("div.gen-result", null, h("div.gen-state", { "aria-live": "polite" }, stateCell(d)),
            reason ? h(freezeFailed || BAD.has(d.state) ? "p.neg" : "p", null, reason) : null,
            d.state === "freezable" ? h("p.small.muted", { id: "freeze-help" }, freezeSetting) : null,
            d.live && ["running", "queued"].includes(d.state) ? h("p.small.muted", null, "開始於 ",
              FX.timeNode(d.current_phase_started || d.live.since)) : null),
          btns.length ? h("div.toolbar.gen-options", null, btns) : null,
          a.freeze ? freezeError : null));
      }
      if (d.sizing_review) rendered.appendChild(sizingReviewPanel(d, (revision) => submitSizing(d, revision), showEvidence, enabled));
      if (d.questions && d.questions.length && a.rule) rendered.appendChild(rulingForm(d, post, enabled));
      if (a.supplement) rendered.appendChild(supplementForm(d, post, enabled));
      rendered.appendChild(generationRecords(d, freezeSetting));
      FX.refreshDetails(box, ...Array.from(rendered.childNodes));
      for (const el of box.querySelectorAll("[data-focus-key]")) {
        const old = draft.get(el.getAttribute("data-focus-key"));
        if (old) { if ("value" in el) el.value = old.value; if (el.type === "radio" || el.type === "checkbox") el.checked = old.checked; }
        if (old && el.dispatchEvent && typeof Event !== "undefined") el.dispatchEvent(new Event(el.type === "radio" ? "change" : "input", { bubbles: true }));
      }
      if (focusedKey) box.querySelector(`[data-focus-key="${CSS.escape(focusedKey)}"]`)?.focus({ preventScroll: true });
    }
    load();
    return { destroy() { dead = true; readGeneration++; if (timer) clearTimeout(timer); } };
  };

  function generationRecords(d, freezeSetting) {
    const fold = (key, label, ...content) => h("details", { "data-refresh-key": key }, h("summary", null, label), content);
    const frozen = d.state === "frozen";
    const live = d.live && ["running", "queued"].includes(d.state) ? d.live : null;
    return h("div.panel.gen-records", null,
      d.sheet ? fold("gen-sheet", "規則單", FX.md(d.sheet)) : null,
      d.review?.verdicts || d.verify || d.lint ? fold("gen-checks", "校驗、抽查與格式檢查",
        d.verify ? verifyBlock(d.verify) : null,
        d.review?.verdicts ? reviewBlock(d) : null,
        d.lint ? lintBlock(d.lint) : null) : null,
      fold(frozen ? "gen-frozen-steps" : "gen-steps", "歷次生成步驟",
        h("div.gen-meta", null, h("code", null, d.code), frozen ? h("span", null, "已凍結") : null,
          d.state !== "freezable" ? h("span", null, freezeSetting) : null,
          d.updated ? FX.timeNode(d.updated, "min", "生成紀錄更新於 ") : null),
        frozen && d.state_note ? h("p.muted", null, "當時備註　", h("span", null, d.state_note)) : null,
        live ? h("div", null, h("p.muted", null, [STEP[live.step], PROVIDER[live.provider] || live.provider,
          live.agent, live.model].filter(Boolean).join(" · ")), h("pre.gen-log", null, live.progress_tail || "等待輸出…")) : null,
        timeline(d.steps, frozen)));
  }

  function sizingReviewPanel(d, submit, showEvidence, enabled) {
    const review = d.sizing_review;
    const actual = review.actual;
    const value = actual ? (actual.mode === "risk" ? `每筆風險 ${actual.risk_pct}%` : `固定 ${actual.lots} 手`) : "未知";
    const requested = review.requirement.startsWith("risk_pct=") ? "每筆風險 " + review.requirement.slice(9) + "%"
      : review.requirement.startsWith("fixed_lots=") ? "固定 " + review.requirement.slice(11) + " 手" : review.requirement;
    const open = new URLSearchParams(location.hash.split("?")[1] || "").get("review") === "sizing";
    const card = h("details.group", { "data-refresh-key": "gen-sizing-review", open: open || null },
      h("summary", null, h("h3", { style: { display: "inline" } }, "人工複審倉位")),
      h("p", null, h("strong", null, "規則單要求　"), requested, h("span.muted", null, "　" + review.source)),
      h("p", null, h("strong", null, "上次實際校驗　"), value, h("span.muted", null, "　" + review.evidence)));
    if (review.rules.length) {
      const rules = review.rules.map((r) => h("li", null, `${r.id}〔${r.source || "出處未標明"}〕${r.text}`,
        r.params.length ? h("ul", null, r.params.map((p) => h("li", null, `${p.name} = ${p.value}　${p.source || "出處未標明"}`))) : null));
      card.appendChild(h("details", null, h("summary", null, "倉位規則與參數出處"), h("ul", null, rules)));
    }
    card.appendChild(h("details", null, h("summary", null, "查看導入原文"),
      review.source_text ? h("pre.gen-log", null, review.source_text) : h("p.muted", null, "此案沒有可讀取的導入原文。")));
    const links = h("div.toolbar");
    if (d.sheet) links.appendChild(h("button.btn", { type: "button", onclick: () => showEvidence('[data-refresh-key="gen-sheet"]') }, "查看完整規則單"));
    if (d.review && d.review.verdicts) links.appendChild(h("button.btn", { type: "button", onclick: () => showEvidence('[data-sizing-review-evidence]') }, "查看既有抽查"));
    if (d.actions.supplement) links.appendChild(h("button.btn", { type: "button", onclick: () => showEvidence('[data-sizing-supplement]') }, "補充裁定"));
    links.appendChild(h("a.btn", { href: "#/strategies/" + encodeURIComponent(d.code), title: "在策略庫中點「手動修正」" }, "前往策略庫手動修正"));
    card.appendChild(links);
    if (!review.revision) {
      card.appendChild(h("p.warn", null, review.error || "目前無法重新校驗。"));
      return card;
    }
    const after = d.auto_freeze ? "通過後依本任務設定自動凍結。" : "通過後留待人工凍結。";
    const help = `只重驗 ${d.code}，沿用現有規則單與程式及原期間 ${review.range.join(" 至 ")}。校驗通過且有成交時重新抽查，零成交時略過抽查。${after}`;
    const status = h("p.small.muted", { role: "status" }, help);
    const controls = h("div.toolbar");
    let armed = false;
    const start = h("button.btn", { type: "button", disabled: !enabled, onclick: () => {
      if (armed || !start.isConnected) return;
      armed = true;
      controls.replaceChildren(confirmButton, cancel);
      status.textContent = help + " 確認排入這次校驗？";
    } }, "按原規則單重新校驗");
    const cancel = h("button.btn", { type: "button", onclick: () => {
      armed = false;
      controls.replaceChildren(start);
      status.textContent = help;
    } }, "取消");
    const confirmButton = h("button.btn.primary", { type: "button", onclick: () => {
      if (!armed || !confirmButton.isConnected || confirmButton.disabled) return;
      armed = false;
      confirmButton.disabled = true;
      cancel.disabled = true;
      status.textContent = "正在送出這條策略的校驗要求…";
      submit(review.revision);
    } }, "確認重新校驗");
    controls.appendChild(start);
    card.append(status, controls);
    return card;
  }

  function rulingForm(d, post, enabled) {
    const qs = d.questions;
    const req = qs.filter((q) => q.required).length;
    const inputs = {};
    const form = h("div.gen-questions", { "data-user-editing": "true" });
    for (const q of qs) {
      const name = "q-" + q.id;
      const radios = [];
      const radio = (value, text) => {
        const r = h("input", { type: "radio", name, value, "data-focus-key": `gen-choice-${q.id}-${value}` });
        radios.push(r);
        return h("label.gen-opt", null, r, " ", text);
      };
      const ta = h("textarea", { rows: 2, "data-focus-key": `gen-answer-${q.id}`, placeholder: "可以補充說明，或不選選項、直接寫你的答案（原話會逐字保存）", style: { width: "100%" } });
      inputs[q.id] = { radios, ta, q };
      form.appendChild(h("fieldset", null, h("legend", null, `${q.id}　`, q.required ? h("span.neg", null, "必答") : h("span.muted", null, "可照現狀"),
        q.engine_gap ? h("span.badge.unfrozen-warn", { style: { marginLeft: "6px" } }, "引擎目前做不到") : null),
        h("p", null, q.text),
        q.quote ? h("p.small", null, h("span.muted", null, "原話："), q.quote) : null,
        q.current ? h("p.small", null, h("span.muted", null, "規則單現在暫時這樣寫："), q.current) : null,
        q.options.map((o) => radio(o.key, `(${o.key}) ${o.text}`)),
        radio("keep", "照現狀"),
        q.engine_gap ? radio("gap_keep", "保留這條要求，等引擎以後支持（這條任務會停在「引擎做不到」）") : null,
        ta));
      radios.forEach((r) => r.addEventListener("change", updateRulingState));
      ta.addEventListener("input", updateRulingState);
    }
    const keepAll = h("button.btn", { onclick: () => { for (const k in inputs) if (!inputs[k].q.required) { const r = inputs[k].radios.find((x) => x.value === "keep"); if (r) r.checked = true; } updateRulingState(); } }, "可照現狀的全部照現狀");
    const rulingStatus = h("p.small.muted", { role: "status" });
    const submit = h("button.btn.primary", {
      onclick: () => {
        const answers = {};
        for (const [id, x] of Object.entries(inputs)) {
          const r = x.radios.find((y) => y.checked);
          const text = x.ta.value;
          if (!r && !text.trim()) continue;
          answers[id] = { choice: r ? r.value : "free", text };
        }
        if (!Object.keys(answers).length || Object.entries(inputs).some(([id, x]) => x.q.required && !answers[id])) {
          updateRulingState(); return;
        }
        post(`/api/gen/${d.code}/ruling`, { answers }, "答案已保存，AI 會把它併入規則單");
      },
    }, "提交裁定");
    function updateRulingState() {
      let answered = 0, requiredAnswered = 0;
      for (const x of Object.values(inputs)) {
        const hasAnswer = x.radios.some((r) => r.checked) || Boolean(x.ta.value.trim());
        if (hasAnswer) { answered++; if (x.q.required) requiredAnswered++; }
      }
      submit.disabled = !enabled || !answered || requiredAnswered < req;
      rulingStatus.textContent = `將套用答案 ${answered}/${qs.length} 題；必答 ${requiredAnswered}/${req} 題。` +
        (!enabled ? "" : submit.disabled ? (requiredAnswered < req ? "請先回答所有必答題。" : "請至少回答一題再提交。") : "可以提交裁定。");
    }
    updateRulingState();
    return h("div.group", null, h("h3", null, `未決問題（${qs.length} 題，其中必答 ${req}）`),
      h("p.small.muted", null, "每題選一個選項，或在下面的框裡寫你自己的答案。你寫的文字會逐字保存在策略的來源材料裡。必答題必須回答；可照現狀的不答等於暫不裁定。"),
      form, rulingStatus, h("div.toolbar", null, keepAll, submit));
  }

  function supplementForm(d, post, enabled) {
    const ta = h("textarea", { rows: 4, "data-focus-key": "gen-supplement", style: { width: "100%" }, placeholder: "針對上面的問題寫你的裁定或補充說明（原話會逐字保存），AI 會據此修改規則單，再重新寫實現" });
    const issues = d.blocked_issues || [];
    const supplementStatus = h("p.small.muted", { role: "status" }, "請輸入非空白補充內容後提交。");
    const submit = h("button.btn.primary", { disabled: true, onclick: () => {
      if (!ta.value.trim()) return;
      post(`/api/gen/${d.code}/ruling`, { supplement: ta.value }, "已保存，AI 會據此修改規則單");
    } }, "提交補充裁定");
    ta.addEventListener("input", () => {
      submit.disabled = !enabled || !ta.value.trim();
      supplementStatus.textContent = !ta.value.trim() ? "請輸入非空白補充內容後提交。" : enabled ? "內容已填寫，可以提交補充裁定。" : "已保留補充內容。";
    });
    return h("div.group", { "data-user-editing": "true", "data-sizing-supplement": "true" }, h("h3", null, d.state === "impl_blocked" ? "寫實現時停下來的問題" : d.state === "review_unclear" ? "抽查發現規則含糊" : "補充裁定"),
      issues.length ? h("ol", null, issues.map((x) => h("li", null, x))) : null,
      d.state === "engine_gap" ? h("p.small.muted", null, "有要求引擎目前做不到：" + (d.gap_questions || []).join("、") + "。如果改主意（例如去掉這條要求），在這裡寫明。") : null,
      ta, supplementStatus, h("div.toolbar", null, submit));
  }

  function lintBlock(l) {
    return h("div.group", null, h("h3", null, "規則單與實現的格式檢查：", l.ok ? h("span.pos", null, "通過") : h("span.neg", null, `${l.errors.length} 個錯誤`)),
      l.errors.length ? h("ul.neg", null, l.errors.map((e) => h("li", null, e))) : null,
      l.n_warnings ? h("details", { "data-refresh-key": "gen-lint-warnings" }, h("summary.small.muted", null, `提醒 ${l.n_warnings} 條`), h("ul.small", null, (l.warnings || []).map((e) => h("li", null, e)))) : null);
  }
  function verifyBlock(v) {
    const checks = (v.checks || []).filter((c) => !(v.passed && v.n_trades === 0 && c.name === "試跑有成交"));
    return h("div.group", null, h("h3", null, "校驗（只查對錯，不看成績）：", v.passed ? h("span.pos", null, "通過") : h("span.neg", null, "不通過"),
      v.n_trades !== null && v.n_trades !== undefined ? h("span.muted", null, `　${v.n_trades} 筆成交` + (v.range ? `，${v.range[0]} 至 ${v.range[1]}` : "")) : null),
      checks.length ? h("ul", null, checks.map((c) => h("li", { class: c.passed ? "" : "neg" }, (c.passed ? "通過：" : "不通過：") + c.name + "——" + c.detail))) : h("pre.gen-log", null, v.text || ""));
  }
  function reviewBlock(d) {
    const r = d.review;
    const V = { 符合: "pos", 不符合: "neg", 算不出來: "muted" };
    // 「算不出來」的原因：規則含糊（條款＋建議補完）或證據不足（缺什麼）
    const rows = (r.verdicts || []).map((v) => Object.assign({}, v, { cause_text: v.cause === "規則含糊"
      ? `規則含糊：${v.clause || ""}；建議補完：${v.suggestion || ""}`
      : v.cause ? `${v.cause}${v.missing ? "：" + v.missing : ""}` : "" }));
    const hasCause = rows.some((v) => v.cause_text);
    return h("div.group", { "data-sizing-review-evidence": "true" }, h("h3", null, "抽查"), r.overall ? h("p", null, r.overall) : null,
      rows.length ? FX.sortableTable([
        { key: "trade", label: "成交" },
        { key: "verdict", label: "結論", fmt: (v) => h("span." + (V[v] || "muted"), null, v) },
        { key: "reason", label: "理由" },
        ...(hasCause ? [{ key: "cause_text", label: "算不出來的原因" }] : []),
      ], rows) : null,
      d.report ? h("details", { "data-refresh-key": "gen-review-report" }, h("summary", null, "抽查報告全文"), FX.md(d.report)) : null);
  }
  function timeline(steps, frozen) {
    const rows = (steps || []).slice().reverse().map((s) => {
      const u = s.usage || {};
      const tok = (u.input_tokens || 0) + (u.output_tokens || 0) + (u.cache_read_input_tokens || 0) + (u.cache_creation_input_tokens || 0);
      const stateClass = s.outcome === "ok" ? "st-done" : s.outcome ? "st-failed" : s.finished ? "" : "st-running";
      return h("div.job", { class: "job " + stateClass },
        h("div.job-head", null, h("span.job-status", null, `${s.n}. ${STEP[s.step] || s.step}`), h("span.muted", null, FX.timeNode(s.started, "min", "", "span")),
          [s.provider && (PROVIDER[s.provider] || s.provider), s.agent, s.model].filter(Boolean).length ? h("span.muted", null, [s.provider && (PROVIDER[s.provider] || s.provider), s.agent, s.model].filter(Boolean).join(" · ")) : null,
          h("span", null, secs(s.seconds)), s.outcome && s.outcome !== "ok" ? h("span.neg", null, OUTCOME[s.outcome] || s.outcome) : null),
        h("div.job-desc", null, s.message || ""),
        tok || s.cost_usd ? h("div.small.muted", null, `用量：約 ${FX.num(tok, 0)} 個詞元` + (s.cost_usd ? `，折合約 ${FX.num(s.cost_usd, 2)} 美元` : "") + (s.num_turns ? `，${s.num_turns} 輪` : "") + (s.denials ? `，${s.denials} 次操作被拒絕` : "")) : null,
        s.progress_tail ? h("details", { "data-refresh-key": `gen-step-${s.n}-progress` }, h("summary.small", null, "進度記錄"), h("pre.gen-log", null, s.progress_tail)) : null,
        s.stderr_tail ? h("details", { "data-refresh-key": `gen-step-${s.n}-stderr` }, h("summary.small", null, "錯誤輸出的末尾"), h("pre.gen-log", null, s.stderr_tail)) : null);
    });
    return rows.length ? rows : h("p.muted", null, frozen ? "沒有生成步驟記錄。" : "還沒有開始。");
  }
})();
