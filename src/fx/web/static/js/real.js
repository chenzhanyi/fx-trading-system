/* 真倉：選真倉帳戶（工作站上的 MT4），看已掛載的策略並暫停、恢復、卸下；策略頁的「掛載到真倉」面板也在這裡。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const STATE = { active: ["已掛載", "ok"], paused: ["已暫停", "warn"] };
  const ACTION = { mount: "掛載", pause: "暫停", resume: "恢復", unmount: "卸下" };
  const NOTICE = "目前只登記掛載關係，不會對真倉送出任何指令；正式送單要另行開通。";
  const RULES = ["已凍結，且凍結後規則單、實現和系統代碼都沒改", "當前版本通過篩選（舊制通過且已保留舊判也算）",
    "當前版本已在影子運行", "品種可在真倉交易"];
  const ACCOUNT_KEY = "fx.real.account";

  function accountLabel(a) {
    return `${a.workstation_label} · ${a.server || a.id}`;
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
    const select = h("select", { "aria-label": "真倉帳戶", onchange: () => { account = select.value || null; remember(); load(); } });
    const reload = h("button.btn", { type: "button", onclick: () => load() }, "重新整理");
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "真倉"),
      h("div.sub", null, "選擇真倉所在工作站的 MT4，管理掛到這個帳戶的策略。")),
      h("div.toolbar", null, h("label.small.muted", null, "真倉帳戶 "), select, reload)));
    main.append(h("div.warn", { style: { marginBottom: "16px" } }, NOTICE));
    const rulesHost = h("div", null, rulesPanel(null));
    main.append(rulesHost);
    const box = h("div", null, FX.loading());
    main.append(box);

    function remember() { try { if (account) localStorage.setItem(ACCOUNT_KEY, account); } catch (e) { /* 忽略 */ } }

    async function act(m, action) {
      const what = `${m.strategy} v${m.version}`;
      const ask = { pause: `暫停 ${what} 在這個真倉帳戶上的掛載？`, resume: `恢復 ${what} 的掛載？`,
        unmount: `把 ${what} 從這個真倉帳戶卸下？卸下後要重新掛載才會恢復。` }[action];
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
        select.append(h("option", { value: "" }, "沒有真倉帳戶"));
        select.disabled = true;
        FX.fill(box, FX.empty("目前沒有真倉帳戶", "真倉工作站上的 MT4 連上之後，這裡會列出它的帳戶。", null));
        return;
      }
      select.disabled = false;
      for (const a of accounts) select.append(h("option", { value: a.id }, accountLabel(a) + (a.n_mounts ? `（${a.n_mounts}）` : "")));
      select.value = account;
      const acc = accounts.find((a) => a.id === account);
      const tone = acc.state === "online" ? "ok" : acc.state === "unknown" ? "idle" : "warn";
      const summary = h("div.cards", { style: { marginBottom: "16px" } },
        card("工作站", acc.workstation_label), card("券商服務器", acc.server || "—"),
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
        : h("p.muted", null, "這個帳戶還沒有掛載策略。可以在下方或策略頁掛載。");

      const cands = (d.candidates || []).filter((c) => !c.mounted);
      const candPanel = h("section.panel", { style: { marginTop: "16px" } }, h("h3", null, "可掛載的策略"),
        cands.length ? h("table.grid.small", null,
          h("thead", null, h("tr", null, ...["策略", "品種／週期", "影子運行", ""].map((t) => h("th", null, t)))),
          h("tbody", null, ...cands.map((c) => h("tr", null,
            h("td", null, h("a", { href: "#/strategies/" + encodeURIComponent(c.strategy) }, c.strategy), h("span.muted", null, ` v${c.version}`),
              c.name ? h("div.small.muted", null, c.name) : null),
            h("td", null, `${c.symbol || "—"} ${c.timeframe || ""}`),
            h("td.small", null, (c.shadow_pipelines || []).join("、")),
            h("td", null, h("button.btn.primary", { type: "button", disabled: !acc.known, onclick: () => mount(c.strategy) }, "掛載到這個帳戶"))))))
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
    return () => { dead = true; };
  };

  /** 策略詳情頁的「掛載到真倉」面板：列資格檢查、已掛在哪些帳戶，合資格時可選帳戶掛載。 */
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
    const select = h("select", { "aria-label": "真倉帳戶" }, ...free.map((a) => h("option", { value: a.id }, accountLabel(a))));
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
      ? ((d.accounts || []).length ? "已掛在所有真倉帳戶上。" : "目前沒有真倉帳戶。") : NOTICE;
    FX.fill(panel, h("h3", null, "掛載到真倉"), checks, mountedNote,
      h("div.toolbar", null, free.length ? select : null, btn, h("a.btn", { href: "#/real" }, "前往真倉頁")),
      h("p.small.muted", null, why), status);
  };
})();
