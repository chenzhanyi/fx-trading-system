(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const PAGE_SIZE = 30;
  const TYPES = { main: "主策略", variant: "變體", sub: "子策略", unknown: "未分類" };
  const PLAN_COUNTS = { pending: "未開始", running: "轉換中", done: "完成", waiting: "待處理",
    failed: "失敗", skipped: "跳過", cancelled: "已取消" };

  const CONVERSION = { incomplete: "未完成轉換（未轉換＋失敗）", none: "未轉換", failed: "轉換失敗",
    running: "轉換中", done: "已轉換成功", all: "全部" };
  const CONVERSION_KEY = "fx.inbox.conversion";

  // 想法的轉換類別：none＝沒送去生成，或生成任務已不存在；其餘取後端給的 conversion.outcome
  function stage(idea) {
    if (!idea.code) return "none";
    const outcome = idea.conversion && idea.conversion.outcome;
    return outcome === "done" || outcome === "failed" || outcome === "running" ? outcome : "none";
  }
  function conversionMatch(value, idea) {
    const st = stage(idea);
    return value === "all" || (value === "incomplete" ? st === "none" || st === "failed" : st === value);
  }
  function conversionBadge(idea) {
    const c = idea.conversion;
    if (!idea.code || !c) return null;
    if (c.outcome === "done") return h("span.badge.frozen", null, "已凍結（在策略庫）");
    if (c.outcome === "failed") return h("span.badge.warn", null, `轉換失敗：${c.label}`);
    if (c.outcome === "running") return h("span.badge.run", null, `轉換中：${c.label}`);
    return h("span.badge", null, "生成任務已不存在");
  }
  function lockReason(idea) {
    const st = stage(idea);
    return idea.blocked ? (idea.dependency?.label || "需外部數據（COT），暫不可生成")
      : st === "done" ? "已凍結在策略庫，不需要再轉換" : st === "running" ? "正在轉換中"
      : st === "failed" ? "轉換失敗的請到策略生成頁重跑；批量轉換不會重複導入" : "";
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

  FX.views.inbox = function (main) {
    FX.setTitle("收件庫");
    let data, plan, page = 0, busy = false, alive = true;
    const selected = new Set();
    const heading = h("div.page-head", null,
      h("div", null, h("h2", null, "收件庫"), h("div.sub", null, "從影片交接包挑選要轉成策略的想法。")),
      h("a.btn", { href: "#/gen" }, "策略生成"));
    const summary = h("section.panel.inbox-summary", { "aria-label": "收件統計" });
    const scanStatus = h("span.small.muted");
    const toolLine = h("span.small.muted.inbox-tool-line");
    let genState = null;
    const scanButton = h("button.btn", { onclick: () => act(async () => {
      data = await FX.post("/api/inbox/scan", {});
      page = 0;
      renderCatalog();
      return "收件掃描完成";
    }) }, "掃描收件");
    const notice = h("div", { role: "status", "aria-live": "polite" });
    const planBox = h("div");
    const catalog = h("section.panel.inbox-catalog");
    const preview = h("dialog.inbox-dialog", { "aria-label": "策略想法詳情" });
    main.append(heading, summary, h("div.toolbar.inbox-scan", null, scanButton, scanStatus, toolLine), notice, planBox, catalog, preview);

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
      if (busy) return;
      busy = true;
      scanButton.disabled = true;
      try {
        FX.clear(notice);
        const message = await action();
        if (message) notice.append(h("div.ok", null, message));
      } catch (e) {
        notice.append(FX.errorBox(e.message));
      } finally {
        busy = false;
        scanButton.disabled = false;
      }
    }

    async function refreshCatalog() {
      data = await FX.get("/api/inbox");
      if (alive) renderCatalog();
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
      const tally = { none: 0, failed: 0, running: 0, done: 0 };
      for (const idea of data.ideas) tally[stage(idea)] += 1;
      const countOf = { incomplete: tally.none + tally.failed, all: data.ideas.length, ...tally };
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
      clearButton.disabled = markButton.disabled = !selected.size;
      configure.disabled = !selected.size || Boolean(plan?.plan);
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
          idea.code && !(idea.conversion && idea.conversion.outcome === "missing") ? h("div.small", null, strategyLink(idea.code)) : null,
          conversionBadge(idea) ? h("div.small", null, conversionBadge(idea)) : null,
          idea.changed ? h("div.small.neg", null, "來源有更新") : null));
    }

    async function setMarks(keys, value) {
      await act(async () => {
        const r = await FX.post("/api/inbox/mark", { keys, mark: value === "clear" ? null : value });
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
      genState = r.settings || null;
      if (alive) toolLine.textContent = FX.genTool.summary(genState);
      return genState;
    }

    function toolPicker() {
      const G = FX.genTool;
      const provider = h("select", { "aria-label": "生成工具" }, Object.entries(G.PROVIDER).map(([value, name]) =>
        h("option", { value }, name)));
      const roleSelects = Object.fromEntries(G.ROLES.map((role) => [role, h("select", { "aria-label": `${G.ROLE_LABEL[role]}用的工具` })]));
      const all = [provider, ...Object.values(roleSelects)];
      const status = h("div");
      const box = h("div.inbox-tool", null,
        h("div.inbox-fields", null, h("label", null, "生成工具", provider),
          ...G.ROLES.map((role) => h("label", null, G.ROLE_LABEL[role], roleSelects[role]))),
        status,
        h("p.small.muted", null, "與策略生成頁共用；更改後，之後開始的步驟都用新的選擇，進行中的步驟不受影響。"));

      function fillValues() {
        const st = genState || {};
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
      function setDisabled(value) { all.forEach((field) => { field.disabled = value; }); }
      async function save(path, body, okText) {
        setDisabled(true);
        await act(async () => {
          await FX.post(path, body);
          await loadGen();
          return okText;
        });
        fillValues();
        setDisabled(false);
      }
      provider.addEventListener("change", () => save("/api/gen/provider", { provider: provider.value }, "已切換生成工具"));
      G.ROLES.forEach((role) => roleSelects[role].addEventListener("change", () =>
        save("/api/gen/agents", { roles: Object.fromEntries(G.ROLES.map((r) => [r, roleSelects[r].value || null])) }, "已更新各步驟用的工具")));

      setDisabled(true);
      status.append(FX.loading());
      loadGen().then(() => { FX.clear(status); fillValues(); setDisabled(false); }).catch((e) => {
        FX.fill(status, FX.errorBox(`讀不到生成工具設定：${e.message}（不影響提交計劃）`));
      });
      return box;
    }

    function showSettings() {
      const parallel = h("input", { type: "number", min: "1", max: String(data.max_parallel), value: String(data.max_parallel), required: true });
      const hours = h("input", { type: "text", placeholder: "例如 22:00-06:00" });
      const limit = h("input", { type: "number", min: "1", max: "1000", placeholder: "不限" });
      const windowHours = h("input", { type: "number", min: "1", max: "48", value: "5", required: true });
      const ruling = options({ ai: "AI 補完", manual: "由我裁定" }, "ai", "未決問題");
      const autoFreeze = h("input", { type: "checkbox", checked: true });
      const autoResume = h("input", { type: "checkbox", checked: true });
      const form = h("form.inbox-settings", { onsubmit: (event) => {
        event.preventDefault();
        act(async () => {
          const keys = [...selected];
          if (!keys.length) throw new Error("請先選擇想法");
          await FX.post("/api/inbox/plan", { keys, settings: {
            parallel: parallel.valueAsNumber, hours: hours.value.trim() || null,
            window_limit: limit.value ? limit.valueAsNumber : null, window_hours: windowHours.valueAsNumber,
            ruling_mode: ruling.value, auto_freeze: autoFreeze.checked, auto_resume: autoResume.checked,
          } });
          selected.clear();
          FX.clear(settingsBox);
          await refreshCatalog();
          await refreshPlan();
          return `已提交 ${keys.length} 個想法`;
        });
      } },
      h("div.inbox-fields", null, h("label", null, "同時轉換數", parallel), h("label", null, "未決問題", ruling),
        h("label", null, "允許啟動時段（本機時間）", hours), h("label", null, "每窗口啟動上限", limit),
        h("label", null, "窗口時長（小時）", windowHours)),
      toolPicker(),
      h("div.toolbar", null, h("label", null, autoFreeze, " 通過後自動凍結"),
        h("label", null, autoResume, " 額度恢復後自動繼續")),
      h("div.toolbar", null, h("button.btn.primary", { type: "submit" }, "開始轉換"),
        h("button.btn", { type: "button", onclick: () => FX.clear(settingsBox) }, "關閉設定")));
      FX.fill(settingsBox, form);
      parallel.focus();
    }

    function planAction(action) {
      act(async () => {
        await FX.post(`/api/inbox/plan/${action}`, {});
        await refreshPlan();
        return { pause: "已暫停排入新任務", resume: "已繼續轉換計劃", cancel: "已取消轉換計劃" }[action];
      });
    }

    function renderPlan() {
      const current = plan.plan || plan.last;
      if (!current) return;
      const active = Boolean(plan.plan);
      const completed = current.total - (current.counts.pending || 0) - (current.counts.running || 0);
      const byKey = new Map((data?.ideas || []).map((idea) => [idea.key, idea.name || idea.title]));
      const text = Object.entries(PLAN_COUNTS).filter(([key]) => current.counts[key])
        .map(([key, label]) => `${label} ${current.counts[key]}`).join(" · ");
      const actions = active ? h("div.toolbar", null, current.state === "paused" || current.quota?.active
        ? h("button.btn", { onclick: () => planAction("resume") }, "繼續計劃")
        : h("button.btn", { onclick: () => planAction("pause") }, "暫停排入"),
      h("button.btn", { onclick: () => {
        if (window.confirm("取消計劃並停止仍在轉換的任務？")) planAction("cancel");
      } }, "取消計劃")) : null;
      const quota = active && current.quota?.active ? h("div.warn", null, current.quota.reason,
        current.settings.auto_resume && current.state === "running" && !current.quota.suspended && current.quota.resume_at
          ? ` · 預計 ${FX.fmtTime(current.quota.resume_at)} 恢復` : null) : null;
      const rows = current.items.map((item) => h("tr", null, h("td", null, byKey.get(item.key) || item.key),
        h("td", null, item.step_label || item.status_label),
        h("td", null, item.code ? strategyLink(item.code) : "—"),
        h("td", null, item.strategy_label || "—"), h("td.small.muted", null, item.note)));
      const shortlist = current.items.filter((item) => item.code && data?.screen_list.includes(item.code));
      const items = h("details", { open: planBox.querySelector("details")?.open },
        h("summary", null, `轉換明細（${current.total}）`), h("div.table-wrap.inbox-plan-items", null,
          h("table.grid", null, h("thead", null, h("tr", null, ["想法", "批次狀態", "策略代號", "策略現況", "備註"].map((label) => h("th", null, label)))),
            h("tbody", null, rows))));
      FX.fill(planBox, h("section.panel.inbox-plan", null,
        h("div.inbox-plan-head", null, h("h3", null, active ? "轉換計劃" : "上次轉換計劃"),
          h("span.badge", null, { running: "進行中", paused: "已暫停", done: "已結束", cancelled: "已取消" }[current.state]), actions),
        h("progress", { max: String(current.total), value: String(completed), "aria-label": "轉換進度" }),
        h("p.small.muted", null, text),
        current.state === "paused" ? h("p.small.warn", null, `暫停原因：${current.pause_reason_label || "原因未記錄"}` + (current.batch ? `（${current.batch}）` : "")) : null,
        quota, active && current.gate ? h("p.small.muted", null, current.gate) : null,
        active && current.last_error ? FX.errorBox(current.last_error) : null, items,
        shortlist.length ? h("p.small.muted", null, `${shortlist.length} 個已凍結並列入待篩選`) : null));
    }

    let renderedPlan = "", pollCount = 0;
    loadGen().catch(() => {});
    async function refreshPlan() {
      const wasActive = Boolean(plan?.plan);
      plan = await FX.get("/api/inbox/plan");
      if (!alive) return;
      configure.disabled = !selected.size || Boolean(plan.plan);
      if (++pollCount % 5 === 0) loadGen().catch(() => {});
      if (wasActive && !plan.plan) await refreshCatalog();
      const signature = JSON.stringify(plan);
      if (signature !== renderedPlan) {
        renderedPlan = signature;
        renderPlan();
      }
    }

    let timer;
    async function poll() {
      try {
        await refreshPlan();
      } catch (e) {
        if (alive) FX.fill(planBox, FX.errorBox(e.message));
        renderedPlan = "";
      } finally {
        if (alive) timer = setTimeout(poll, 4000);
      }
    }
    refreshCatalog().catch((e) => { if (alive) FX.fill(result, FX.errorBox(e.message, refreshCatalog)); }).finally(() => {
      if (alive) poll();
    });
    return { destroy() { alive = false; clearTimeout(timer); } };
  };
})();
