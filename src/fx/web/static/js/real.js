/* 真倉：選真倉終端（工作站上的 MT4），看已掛載的策略並暫停、恢復、卸下；策略頁的「掛載到真倉」面板也在這裡。
   下方「策略包」區塊：各工作站的生效版本、各條狀態、最近事件、目標單核對；建立草稿、核准並推送、退回上一版。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const STATE = { active: ["已掛載", "ok"], paused: ["已暫停", "warn"] };
  const ACTION = { mount: "掛載", pause: "暫停", resume: "恢復", unmount: "卸下" };
  const NOTICE = "目前只登記掛載關係，不會對真倉送出任何指令；正式送單要另行開通。";
  const RULES = ["已凍結，且凍結後規則單、實現和系統代碼都沒改", "當前版本通過首輪篩選（舊制通過且已保留舊判也算）",
    "當前版本通過第二輪保留段驗證", "當前版本的影子達到上線資格（跑滿最低月數與平倉筆數、對帳全過、期望值不低於首輪下界）",
    "品種可在真倉交易"];
  const ACCOUNT_KEY = "fx.real.account";

  function accountLabel(a) {
    return [a.workstation_label, a.instance, a.server || a.id].filter(Boolean).join(" · ");
  }
  function stateBadge(s) {
    const [label, tone] = STATE[s] || [s || "未知", "idle"];
    return h("span.badge." + tone, null, label);
  }
  function rulesPanel(tradable) {
    const rules = RULES.map((r, i) => i === RULES.length - 1
      ? r + (tradable && tradable.length ? `（目前是 ${tradable.join("、")}）` : "（目前沒有可交易品種）") : r);
    return h("details.panel", { style: { marginBottom: "16px" } },
      h("summary", { style: { cursor: "pointer" } }, "哪些策略可以掛到真倉"),
      h("ol.small", { style: { margin: "10px 0 0" } }, ...rules.map((r) => h("li", null, r))),
      h("p.small.muted", null, "掛載和恢復時都會重新檢查；不合資格的掛載會標出原因，恢復前要先處理。"));
  }

  FX.views.real = function (main, q) {
    FX.setTitle("真倉");
    let dead = false, account = q.get("account") || null;
    if (!account) { try { account = localStorage.getItem(ACCOUNT_KEY); } catch (e) { /* 無痕模式 */ } }
    const select = h("select", { "aria-label": "真倉終端", onchange: () => { account = select.value || null; remember(); load(); } });
    const reload = h("button.btn", { type: "button", onclick: () => load() }, "重新整理");
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "真倉"),
      h("div.sub", null, "依工作站和 MT4 終端管理掛載。送單另行核對券商伺服器和數字帳號。")),
      h("div.toolbar", null, h("label.small.muted", null, "真倉終端 "), select, reload)));
    main.append(h("div.warn", { style: { marginBottom: "16px" } }, NOTICE));
    const rulesHost = h("div", null, rulesPanel(null));
    main.append(rulesHost);
    const box = h("div", null, FX.loading());
    main.append(box);
    const pkgBox = h("div", { style: { marginTop: "16px" } });
    main.append(pkgBox);
    const pkgPanel = FX.packagePanel(pkgBox);
    const evaluation = h("section#auto-real-preview.panel", { style: { marginTop: "16px" } });
    main.append(evaluation);
    FX.autoRealPreview?.(evaluation);

    function remember() { try { if (account) localStorage.setItem(ACCOUNT_KEY, account); } catch (e) { /* 忽略 */ } }

    async function act(m, action) {
      const what = `${m.strategy} v${m.version}`;
      const ask = { pause: `暫停 ${what} 在這個真倉終端上的掛載？`, resume: `恢復 ${what} 的掛載？`,
        unmount: `把 ${what} 從這個真倉終端卸下？卸下後要重新掛載才會恢復。` }[action];
      if (!window.confirm(ask)) return;
      try { await FX.post(`/api/live-mounts/${encodeURIComponent(m.id)}/${action}`, {}); }
      catch (e) { window.alert(`${ACTION[action]}失敗：${e.message}`); }
      load();
    }
    async function mount(code) {
      if (!window.confirm(`把 ${code} 掛到 ${select.selectedOptions[0]?.textContent || account}？\n${NOTICE}`)) return;
      try { await FX.post("/api/live-mounts/mount", { strategy: code, account }); }
      catch (e) { window.alert("掛載失敗：" + e.message); }
      load();
    }

    function render(d) {
      FX.fill(rulesHost, rulesPanel(d.tradable || []));
      const accounts = d.accounts || [];
      FX.clear(select);
      if (!accounts.length) {
        select.append(h("option", { value: "" }, "沒有真倉終端"));
        select.disabled = true;
        FX.fill(box, FX.empty("目前沒有真倉終端", "收到真倉終端的行情後，這裡會列出工作站和券商伺服器。", null));
        return;
      }
      select.disabled = false;
      for (const a of accounts) select.append(h("option", { value: a.id }, accountLabel(a) + (a.n_mounts ? `（${a.n_mounts}）` : "")));
      select.value = account;
      const acc = accounts.find((a) => a.id === account);
      const tone = acc.state === "online" ? "ok" : acc.state === "unknown" ? "idle" : "warn";
      const summary = h("div.cards", { style: { marginBottom: "16px" } },
        card("工作站", acc.workstation_label), card("券商伺服器", acc.server || "—"),
        card("行情連線", h("span.badge." + tone, null, acc.state_label || "未知")),
        card("已掛載", String((d.mounts || []).filter((m) => m.state === "active").length) + " 條啟用 · "
          + String((d.mounts || []).filter((m) => m.state === "paused").length) + " 條暫停"));

      const mounts = d.mounts || [];
      const table = mounts.length ? h("table.grid.small", null,
        h("thead", null, h("tr", null, ...["策略", "品種／週期", "狀態", "資格", "掛載時間", "操作"].map((t) => h("th", null, t)))),
        h("tbody", null, ...mounts.map((m) => h("tr", { "data-mount": m.id },
          h("td", null, h("a", { href: "#/strategies/" + encodeURIComponent(m.strategy) }, m.strategy), h("span.muted", null, ` v${m.version}`)),
          h("td", null, `${m.symbol || "—"} ${m.timeframe || ""}`),
          h("td", null, stateBadge(m.state)),
          h("td", null, m.eligible_now ? h("span.pos", null, "符合")
            : h("span.neg", { title: (m.issues || []).join("\n") }, "不符合：" + ((m.issues || [])[0] || "原因未知"))),
          h("td.nowrap", null, FX.fmtTime(m.mounted_at)),
          h("td.nowrap", null, h("div.toolbar", null,
            m.state === "active" ? h("button.btn", { type: "button", onclick: () => act(m, "pause") }, "暫停")
              : h("button.btn", { type: "button", disabled: !m.eligible_now, title: m.eligible_now ? "" : "目前不合資格，不能恢復", onclick: () => act(m, "resume") }, "恢復"),
            h("button.btn", { type: "button", onclick: () => act(m, "unmount") }, "卸下")))))))
        : h("p.muted", null, "這個終端還沒有掛載策略。可以在下方或策略頁掛載。");

      const cands = (d.candidates || []).filter((c) => !c.mounted);
      const candPanel = h("section.panel", { style: { marginTop: "16px" } }, h("h3", null, "可掛載的策略"),
        cands.length ? h("table.grid.small", null,
          h("thead", null, h("tr", null, ...["策略", "品種／週期", "影子運行", ""].map((t) => h("th", null, t)))),
          h("tbody", null, ...cands.map((c) => h("tr", null,
            h("td", null, h("a", { href: "#/strategies/" + encodeURIComponent(c.strategy) }, c.strategy), h("span.muted", null, ` v${c.version}`),
              c.name ? h("div.small.muted", null, c.name) : null),
            h("td", null, `${c.symbol || "—"} ${c.timeframe || ""}`),
            h("td.small", null, (c.shadow_pipelines || []).join("、")),
            h("td", null, h("button.btn.primary", { type: "button", disabled: !acc.known, onclick: () => mount(c.strategy) }, "掛載到這個終端"))))))
          : h("p.muted", null, "目前沒有其他合資格的策略。"));

      const hist = d.history || [];
      const histPanel = hist.length ? h("details.panel", { style: { marginTop: "16px" } }, h("summary", { style: { cursor: "pointer" } }, `最近操作（${hist.length}）`),
        h("table.grid.small", null, h("tbody", null, ...hist.map((e) => h("tr", null,
          h("td.nowrap", null, FX.fmtTime(e.at)), h("td", null, ACTION[e.action] || e.action), h("td", null, `${e.strategy} v${e.version}`)))))) : null;

      FX.fill(box, summary, h("section.panel", null, h("h3", null, "已掛載的策略"), table), candPanel, histPanel);
    }
    function card(label, value) {
      return h("div.card", null, h("div.card-label", null, label), h("div.card-value", { style: { fontSize: "var(--fs-md)", fontFamily: "var(--font-sans)" } }, value));
    }

    async function load() {
      try {
        const first = await FX.get("/api/live-mounts" + (account ? "?account=" + encodeURIComponent(account) : ""));
        if (dead) return;
        const ids = (first.accounts || []).map((a) => a.id);
        if (ids.length && !ids.includes(account)) {
          account = ids[0]; remember();
          const d = await FX.get("/api/live-mounts?account=" + encodeURIComponent(account));
          if (!dead) render(d);
          return;
        }
        render(first);
      } catch (e) {
        if (!dead) FX.fill(box, FX.errorBox("讀取真倉掛載失敗：" + e.message, load));
      }
    }
    load();
    return () => { dead = true; pkgPanel.stop(); };
  };

  /* ── 策略包：總台審核後推到工作站的執行清單（按下單時登入的帳戶分帳，切換紙上後仍管理既有實單） ── */
  const PKG_STATE = { active: ["生效中", "ok"], pending: ["待生效", "idle"], retiring: ["退役中", "warn"], retired: ["已退役", "idle"] };
  const PKG_NOTICE = "工作站按登入帳號分開記帳。改為紙上後，新進場只在紙上成交，已有實單仍按原規則管理到出場。領取指令時會再檢查帳戶和交易條件。真倉要另行開啟，未開啟時只算不送。開啟後，策略仍須綁定該伺服器和帳號才能新增風險。";

  function entryLimits(e) {
    const binding = e.account_binding, cap = e.entry_cap;
    const account = binding ? binding.server + " " + binding.logins.join("、") : "未綁定，真倉不開新單";
    const limit = cap ? "整筆最多 " + cap.max_lots + " 手，風險最多為淨值 " + cap.max_risk_pct + "%" : "沿用原風控";
    return (e.mode === "exec" ? "實際執行" : "紙上") + " · " + account + " · " + limit;
  }

  FX.packagePanel = function (host) {
    let dead = false;
    const status = h("p.small.muted");

    async function post(path, body, what) {
      status.textContent = what + "中…";
      try { await FX.post(path, body); status.textContent = what + "完成。"; }
      catch (e) { status.textContent = ""; window.alert(what + "失敗：" + e.message); }
      load();
    }
    function draft(ws) {
      if (!window.confirm(`依目前 ${ws.label} 上已掛載的策略建立策略包草稿？`)) return;
      post("/api/packages/draft", { workstation: ws.id }, "建立草稿");
    }
    function approve(ws, d) {
      let special = null;
      const list = d.entries.map((e) => `${e.strategy_id}（${e.eligible ? "合資格" : "不合資格"}）${entryLimits(e)}`).join("\n") || "（沒有條目）";
      const retire = d.retiring.length ? "\n退役：" + d.retiring.map((r) => r.strategy_id).join("、") : "";
      if (!d.eligible_all) {
        special = window.prompt(`有策略不合資格，必須特批才能推送。\n${list}${retire}\n\n請填寫特批理由：`, "");
        if (special === null) return;
        if (!special.trim()) { window.alert("特批理由不能空白。"); return; }
      } else if (!window.confirm(`核准並推送到 ${ws.label}？\n${list}${retire}\n\n${PKG_NOTICE}`)) return;
      post("/api/packages/approve", { workstation: ws.id, draft: d.id, special }, "核准並推送");
    }
    function rollback(ws) {
      const v = ws.active_version;
      if (!window.confirm(`把 ${ws.label} 從 v${v} 退回上一版？`)) return;
      if (!window.confirm(`再確認一次：退回後 v${v} 新增的策略會進入退役，只把已有持倉管到出場。確定退回？`)) return;
      post("/api/packages/rollback", { workstation: ws.id, confirm: true, from: v }, "退回上一版");
    }
    function badge(st) {
      const [label, tone] = PKG_STATE[st] || [st || "未知", "idle"];
      return h("span.badge." + tone, null, label);
    }
    function card(label, value) {
      return h("div.card", null, h("div.card-label", null, label), h("div.card-value", { style: { fontSize: "var(--fs-md)", fontFamily: "var(--font-sans)" } }, value));
    }
    function grid(heads, rows) {
      return h("table.grid.small", null, h("thead", null, h("tr", null, ...heads.map((t) => h("th", null, t)))), h("tbody", null, ...rows));
    }
    function wsView(ws) {
      const open = (ws.drafts || []).find((d) => !d.approved) || null;
      const ver = (v) => (v ? "v" + v : "—");
      const cards = h("div.cards", { style: { marginBottom: "12px" } },
        card("生效版本", ws.active_version ? ver(ws.active_version) : "尚未生效"),
        card("待生效", ver(ws.staged_version)), card("已推送", ver(ws.pushed_version)),
        card("目標單核對", (ws.checks || []).some((c) => c.mismatch) ? h("span.neg", null, "有不符") : h("span.pos", null, "沒有不符")),
        card("目前登入帳戶", ws.gateway ? `${ws.gateway.trade_label} ${ws.gateway.login}` : "尚未回報"),
        card("送單狀態", ws.gateway ? h("span.badge." + ws.gateway.send_tone, { title: ws.gateway.new_risk_block || "" }, ws.gateway.send_label) : "—"));
      const alerts = (ws.alerts || []).map((a) => h("div.warn", { style: { marginBottom: "8px" } }, a));
      const entries = (ws.entries || []).length ? grid(["策略", "影子管道", "下單編號", "狀態", "版本"], ws.entries.map((e) => h("tr", null,
        h("td", null, e.strategy_id || "—"), h("td.small", null, e.pipeline), h("td", null, e.magic == null ? "—" : String(e.magic)),
        h("td", null, badge(e.status)), h("td", null, ver(e.version)))))
        : h("p.muted", null, "工作站還沒有回報任何策略包條目。");
      const checks = (ws.checks || []).length ? grid(["影子管道", "相符", "不符", "最近一次", "說明"], ws.checks.map((c) => h("tr", null,
        h("td.small", null, c.pipeline), h("td", null, String(c.match)), h("td", null, c.mismatch ? h("span.neg", null, String(c.mismatch)) : "0"),
        h("td", null, c.last_label), h("td.small.muted", null, c.last_reason || "")))) : h("p.small.muted", null, "還沒有收到工作站的目標單。");
      const events = (ws.events || []).length ? h("details", null, h("summary", { style: { cursor: "pointer" } }, `最近事件（${ws.events.length}）`),
        grid(["時間", "事件", "版本", "影子管道", "原因"], ws.events.map((e) => h("tr", null,
          h("td.nowrap", null, FX.fmtTime(e.at)), h("td", null, e.label || e.event), h("td", null, ver(e.version)),
          h("td.small", null, e.pipeline || ""), h("td.small.muted", null, (e.reasons || []).join("；")))))) : null;
      const draftView = open ? h("div", { style: { margin: "10px 0" } },
        h("p.small", null, `草稿（${FX.fmtTime(open.created_at)}，接在 ${ver(open.prev_version) === "—" ? "第一版" : ver(open.prev_version)} 之後）`),
        grid(["策略", "影子管道", "品種／週期", "下單編號", "帳戶與入場限制", "資格"], open.entries.map((e) => h("tr", null,
          h("td", null, e.strategy_id), h("td.small", null, e.pipeline), h("td", null, `${e.symbol} ${e.timeframe}`),
          h("td", null, String(e.magic)), h("td.small", null, entryLimits(e)),
          h("td", null, e.eligible ? h("span.pos", null, "符合") : h("span.neg", { title: (e.reasons || []).join("\n") }, "不符合：" + ((e.reasons || [])[0] || "原因未知")))))),
        open.retiring.length ? h("p.small.muted", null, "這一版移除、進入退役：" + open.retiring.map((r) => r.strategy_id).join("、")) : null) : null;
      const tools = h("div.toolbar", null,
        h("button.btn", { type: "button", onclick: () => draft(ws) }, "建立草稿"),
        h("button.btn.primary", { type: "button", disabled: !open, title: open ? "" : "先建立草稿", onclick: () => approve(ws, open) }, "核准並推送"),
        h("button.btn", { type: "button", disabled: !ws.can_rollback, title: ws.can_rollback ? "" : "目前沒有可退回的版本", onclick: () => rollback(ws) }, "退回上一版"));
      return h("div", { "data-workstation": ws.id, style: { marginTop: "12px" } }, h("h4", null, ws.label), cards, ...alerts,
        entries, h("h4", null, "目標單核對"), checks, events, draftView, tools);
    }
    function render(d) {
      const list = d.workstations || [];
      FX.fill(host, h("section.panel", null, h("h3", null, "策略包"), h("p.small.muted", null, PKG_NOTICE),
        !d.has_key ? h("div.warn", null, "總台還沒有簽名金鑰，暫時不能核准。") : null,
        list.length ? h("div", null, ...list.map(wsView)) : h("p.muted", null, "還沒有工作站在跑影子，暫時不能打包。"), status));
    }
    async function load() {
      try { const d = await FX.get("/api/packages"); if (!dead) render(d); }
      catch (e) { if (!dead) FX.fill(host, h("section.panel", null, h("h3", null, "策略包"), FX.errorBox("讀取策略包失敗：" + e.message, load))); }
    }
    FX.fill(host, h("section.panel", null, h("h3", null, "策略包"), FX.loading()));
    load();
    return { stop: () => { dead = true; }, reload: load };
  };

  /** 策略詳情頁的「掛載到真倉」面板：列資格檢查、已掛在哪些終端，合資格時可選終端掛載。 */
  FX.liveMountPanel = async function (host, code) {
    const panel = h("section.panel.live-mount-panel", { style: { marginBottom: "16px" } },
      h("h3", null, "掛載到真倉"), h("p.small.muted", null, "讀取中…"));
    FX.fill(host, panel);
    let d;
    try { d = await FX.get("/api/live-mounts/strategy/" + encodeURIComponent(code)); }
    catch (e) { FX.fill(panel, h("h3", null, "掛載到真倉"), FX.errorBox("讀取掛載資格失敗：" + e.message, () => FX.liveMountPanel(host, code))); return; }
    const checks = h("ul.small", { style: { margin: "6px 0 10px", paddingLeft: "18px" } }, ...(d.checks || []).map((c) =>
      h("li", null, h("span" + (c.ok ? ".pos" : ".neg"), null, c.ok ? "✓ " : "✗ "), c.label, h("span.muted", null, "：" + c.detail))));
    const mounted = d.mounted_on || [];
    const mountedNote = mounted.length ? h("p.small", null, "已掛在：",
      ...mounted.map((m, i) => [i ? "、" : "", h("a", { href: "#/real?account=" + encodeURIComponent(m.account) }, m.account), ` v${m.version}（${(STATE[m.state] || [m.state])[0]}）`]).flat()) : null;
    const free = (d.accounts || []).filter((a) => a.known && !mounted.some((m) => m.account === a.id));
    const select = h("select", { "aria-label": "真倉終端" }, ...free.map((a) => h("option", { value: a.id }, accountLabel(a))));
    const status = h("p.small.muted");
    const btn = h("button.btn.primary", { type: "button", disabled: !d.eligible || !free.length, onclick: async () => {
      if (!window.confirm(`把 ${code} v${d.version} 掛到 ${select.selectedOptions[0]?.textContent || select.value}？\n${NOTICE}`)) return;
      btn.disabled = true; status.textContent = "掛載中…";
      try {
        await FX.post("/api/live-mounts/mount", { strategy: code, account: select.value });
        FX.liveMountPanel(host, code);
      } catch (e) { status.textContent = "掛載失敗：" + e.message; btn.disabled = false; }
    } }, "掛載到真倉");
    const why = !d.eligible ? "還不合資格，見上方未打勾的條件。" : !free.length
      ? ((d.accounts || []).length ? "已掛在所有真倉終端上。" : "目前沒有真倉終端。") : NOTICE;
    FX.fill(panel, h("h3", null, "掛載到真倉"), checks, mountedNote,
      h("div.toolbar", null, free.length ? select : null, btn, h("a.btn", { href: "#/real" }, "前往真倉頁")),
      h("p.small.muted", null, why), status);
  };
})();
