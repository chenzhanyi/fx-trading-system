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
  function flowLink(code, available, reason) {
    return available === true ? strategyLink(code)
      : code ? h("span.small.muted", null, `${code} · ${reason || "生成流程不可用"}`) : "—";
  }

  FX.views.inbox = function (main) {
    if (/^#\/inbox\/external(?:\?|$)/.test(location.hash)) return externalArtifacts(main);
    FX.setTitle("收件庫");
    let data, plan, page = 0, busy = false, alive = true;
    const selected = new Set();
    const heading = h("div.page-head", null,
      h("div", null, h("h2", null, "收件庫"), h("div.sub", null, "從影片交接包挑選要轉成策略的想法。")),
      h("div.toolbar", null, h("a.btn.primary", { href: "#/inbox", "aria-current": "page" }, "收件庫"),
        h("a.btn", { href: "#/inbox/external" }, "外部產物"), h("a.btn", { href: "#/gen" }, "策略生成")));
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
          idea.code ? h("div.small", null, flowLink(idea.code, idea.flow_available, idea.flow_missing_reason)) : null,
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
        h("td", null, flowLink(item.code, item.flow_available, item.flow_missing_reason)),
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
      if (FX.isEditing()) { if (alive) timer = setTimeout(poll, 3000); return; }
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

  // External artifacts are a separate, offline reference workflow. Keep the upload
  // form mounted while list and detail content changes so selected files survive.
  function externalArtifacts(main) {
    FX.setTitle("外部產物");
    let alive = true, busy = false, records = [], uploadMaxKb = null, uploadMaxFiles = null;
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
    const fileInput = h("input", { type: "file", multiple: true, "aria-label": "選擇外部參照檔案" });
    const uploadForm = h("form.panel.external-upload", { onsubmit: (event) => {
      event.preventDefault(); upload();
    } },
      h("div", null, h("h3", null, "匯入外部資料"),
        h("p.small.muted", null, "選取 manifest.json 或 manifest.yaml，以及它宣告的資料檔。資料只會傳送到本機平台。")),
      h("div.toolbar", null, fileInput, h("button.btn.primary", { type: "submit" }, "驗證並匯入")),
      uploadStatus);
    const list = h("section.panel.external-list", null);
    const detail = h("section.panel.external-detail", null, FX.empty("選擇一筆外部參照", "匯入後可在此查看清單與驗證結果。"));
    main.append(heading, refLine, notice, capabilities, uploadForm, list, detail);
    fileInput.addEventListener("change", () => {
      const files = [...(fileInput.files || [])];
      uploadStatus.textContent = files.length ? `${files.length} 個檔案已選取` : "";
      if (uploadMaxFiles && files.length > uploadMaxFiles) uploadStatus.textContent += `（上限 ${uploadMaxFiles} 個）`;
      if (uploadMaxKb && files.some((f) => f.size > uploadMaxKb * 1024)) uploadStatus.textContent += `（單檔上限 ${uploadMaxKb} KB）`;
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
      FX.fill(capabilityContent,
        h("p", null, "本地引擎能力、欄位名、指標簽名與依賴雜湊。"),
        h("label.field", null, h("span", null, "依賴合併 SHA-256"), h("input", { type: "text", readonly: true, "aria-label": "完整依賴合併 SHA-256", value: hash, class: "mono" })),
        h("h4", null, "動作與欄位（保留 Python 欄位名）"),
        rows(Object.entries(actions).map(([name, spec]) => [`${actionLabels[name] || name} (${name})`, arr(spec.fields).join(", ") || "—"])),
        h("p", null, `進場類型：${arr(engine.entry_types).map((x) => `${orderLabels[x] || x} (${x})`).join("、") || "—"}。`),
        h("p", null, `持倉上限：${engine.position_limit ?? "—"}。`),
        h("h4", null, "必要進場欄位"), rows(Object.entries(engine.required_entry_fields || {}).map(([name, fields]) =>
          [`${actionLabels[name] || name} (${name})`, arr(fields).join(", ") || "—"])),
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
        matched: "已對應", unmapped: "尚未對應", unsupported: "尚不支援", "fx-research-trades": "外匯研究交易",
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
      const isInvalidTrade = (r) => /invalid|rejected|error|無效|拒收/i.test(r.status || "");
      const invalidTrades = researchRows.filter(isInvalidTrade);
      const validTradeCount = researchRows.length - invalidTrades.length;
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
      const researchTable = researchRows.length ? h("div.table-wrap", null,
        h("table.grid.external-table", null,
          h("thead", null, h("tr", null, ...["策略代號", "品種", "方向", "進場時間（UTC）", "出場時間（UTC）", "結果（單位 R）", "狀態／原因"].map((x) => h("th", null, x)))),
          h("tbody", null, researchRows.map((r) => h("tr", { class: isInvalidTrade(r) ? "neg" : "" },
            h("td.mono", null, r.strategy_id || "—"), h("td.mono", null, r.symbol || "—"), h("td", null, r.direction || "—"),
            h("td", null, r.entry_time_utc || r.entry_time || "—"), h("td", null, r.exit_time_utc || r.exit_time || "—"),
            h("td.mono", null, r.r ?? "—"), h("td", null, r.reason || r.message || label(r.status || "有效")))))))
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
        h("div.external-categories", null, Object.entries(classCounts).map(([title, count]) =>
          h("div.inbox-stat", null, h("span.small.muted", null, title), h("b.mono", null, count))),
          ...[["RULE_INVALID", invalids.length], ["RULE_ENGINE_GAP", gaps.length]].map(([title, count]) =>
            h("div.inbox-stat", null, h("span.small.muted", null, title), h("b.mono", null, count)))),
        h("div.external-categories", null, ["rule", "notes", "fx-research-trades"].map((type) =>
          h("div.inbox-stat", null, h("span.small.muted", null, label(type)), h("b.mono", null,
            files.filter((f) => type === "fx-research-trades"
              ? ["fx-research-trades", "fx-research-trades v1"].includes(f.type)
              : f.type === type).length)))),
        h("details", null, h("summary", null, `Manifest 與檔案（${files.length}）`),
          h("pre.external-manifest", null, JSON.stringify(manifest, null, 2)),
          files.length ? h("ul", null, files.map((f) => h("li", null, badge(f.type || "未分類"), " ", h("span.mono", null, f.name || f.path || "—"), ` · ${f.stored ? "已保存" : "未保存"}`, f.sha256 ? ` · SHA-256 ${f.sha256}` : ""))) : null),
        d.conflicts_with?.length ? h("p.neg", null, "此版本與既有記錄衝突：", d.conflicts_with.map((id, i) =>
          h("span", null, i ? "、" : "", h("a", { href: `#/inbox/external?id=${encodeURIComponent(id)}` }, id))), "。請檢視兩個版本的差異。") : null,
        h("details", null, h("summary", null, `拒收項目（${rejected.length}）`), rejectionList(rejected)),
        h("details", null, h("summary", null, `忽略旗標（${ignored.length}）`), ignored.length ? h("ul", null, ignored.map((x) => h("li", null, `${x.field || "旗標"}：${JSON.stringify(x.value)}（${x.effect || "已忽略"}）`))) : h("p.small.muted", null, "沒有忽略旗標。")),
        h("h4", null, "欄位映射與驗證分類"), fieldTable,
        h("h4", null, `規則無效（RULE_INVALID · ${invalids.length}）`), rejectionList(invalids),
        h("h4", null, `引擎能力缺口（RULE_ENGINE_GAP · ${gaps.length}）`), rejectionList(gaps),
        rules.some((x) => x.draft) ? h("details", null, h("summary", null, "本地草稿（未批准）"), rules.filter((x) => x.draft).map((x) => h("pre.external-manifest", null, x.draft))) : null,
        h("h4", null, `外部研究交易・單位 R（有效 ${validTradeCount} · 無效 ${invalidTrades.length + rowErrors.length}）`), researchTable,
        rowErrors.length ? h("details", null, h("summary", null, `無效研究列（${rowErrors.length}）`), rejectionList(rowErrors)) : null);
    }
    async function upload() {
      if (busy) return;
      const files = [...(fileInput.files || [])];
      if (!files.length) { notice.textContent = "請先選擇 manifest 與資料檔。"; return; }
      if (uploadMaxFiles && files.length > uploadMaxFiles) { notice.textContent = `檔案數超過上限 ${uploadMaxFiles}。`; return; }
      if (uploadMaxKb && files.some((f) => f.size > uploadMaxKb * 1024)) { notice.textContent = `單檔大小超過上限 ${uploadMaxKb} KB。`; return; }
      busy = true;
      const submit = uploadForm.querySelector('button[type="submit"]'); submit.disabled = true;
      FX.clear(notice); notice.append(FX.loading("正在本機驗證並匯入…"));
      try {
        const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
        const payloadFiles = await Promise.all(files.map(async (file) => ({ name: file.name, text: decoder.decode(await file.arrayBuffer()) })));
        const result = await FX.post("/api/inbox/external", { files: payloadFiles });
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
    refreshList().catch((e) => showError(list, e, refreshList));
    return { destroy() { alive = false; } };
  }
})();
