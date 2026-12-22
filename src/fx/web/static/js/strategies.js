/* 策略庫依本版研究與運行證據分組。回測、生成、凍結及掛載均須另行明確操作。
   規則單和抽查報告是不可信內容：一律經 FX.md（只產生文本節點）渲染。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const fmtInt = (n) => FX.num(n, 0);

  function lifeBadge(r) {
    const lv = { passed: "ok", eliminated: "idle", frozen: "run", unfrozen: "", sheet_only: "idle", mismatch: "fault", load_error: "fault", builtin: "idle" }[r.lifecycle];
    const meaning = r.lifecycle === "unfrozen" ? "策略程式已寫好，但還沒固定版本；通過檢查後可凍結，再進入策略篩選。"
      : r.lifecycle === "frozen" ? "已有固定版本，尚未進入策略篩選。"
      : r.lifecycle === "sheet_only" ? "目前只有規則單，尚無策略實現。" : "";
    return h("span.badge" + (lv ? "." + lv : ""), { title: r.load_error || meaning },
      h("span.seg-key", { style: { background: `var(${FX.LIFECYCLE_COLOR[r.lifecycle]})`, margin: 0 } }), r.lifecycle_label);
  }
  function freezeBadge(f) {
    const pending = f.deps_changed?.length || f.simulation_unverified;
    const cls = f.status === "frozen" ? (pending ? ".warn" : ".ok") : f.status === "mismatch" ? ".fault" : ".idle";
    return h("span.badge" + cls, { title: f.label }, f.status === "frozen" ? `v${f.version}` + (pending ? " ⚠" : "")
      : f.status === "mismatch" ? `≠ v${f.version}` : f.status === "builtin" ? "內置" : "未凍結");
  }
  function lintCell(l) {
    if (!l) return h("span.muted", null, "—");
    if (l.crashed) return h("span.badge.fault", { title: l.crashed }, "檢查出錯");
    if (!l.ok) return h("span.badge.fault", { title: `${l.n_errors} 個錯誤` }, `${l.n_errors} 錯`);
    return h("span.badge" + (l.freezable ? ".ok" : ""), { title: l.freezable ? "格式檢查通過；凍結前仍須完成實現校驗、抽查等條件" : "格式檢查通過；目前不可凍結：" + (l.reasons || []).join("、") },
      l.freezable ? "通過" : "通過·不可凍結", l.n_warnings ? h("span.muted", null, ` ${l.n_warnings}提醒`) : null);
  }
  const lintPending = (data) => data?.lint_pending === true || data?.strategies?.some((r) => r.lint_pending === true);
  function verifyCell(v) {
    if (!v) return h("span.muted", null, "沒跑過");
    return h("span.nowrap", { title: (v.current ? "與當前文件一致" : "是改動之前的校驗") + (v.time ? "；" + FX.fmtTime(v.time) : "") },
      h("span." + (v.passed ? "pos" : "neg"), null, v.passed ? "通過" : "不通過"), " ", h("span.mono", null, fmtInt(v.n_trades) + "筆"),
      v.passed && v.current && v.n_trades === 0 ? h("span.badge", { style: { marginLeft: "4px" }, title: "校驗通過；此區間沒有觸發成交，不代表執行失敗；沒有成交樣本時，成交行為的抽查覆蓋有限" }, "待優化 · 0 筆成交") : null,
      v.current ? null : h("span.badge.warn", { style: { marginLeft: "4px" } }, "舊"));
  }
  function screenCell(s) {
    if (s.archived) {
      const r = s.archived;
      const verdict = r.passed === true ? "舊制通過" : r.stopped_at != null ? `舊制停在門 ${r.stopped_at}` : "有舊制紀錄";
      return h("span.badge.idle", { title: `凍結 v${r.version} 的封存判定 · ${FX.fmtTime(r.screened_at)}` }, verdict);
    }
    if (s.state === "none") {
      const disposition = { deferred: "已暫緩", review: "待人工複核", closed: "複核已結案",
        qualified: "已補辦資格", preserved: "已保留舊判" }[s.legacy_disposition];
      return h("span.muted", null, disposition ? "最近處置 · " + disposition : "未篩選");
    }
    const stale = s.state === "stale" ? h("span.badge.warn", { title: `記錄是 v${s.version} 的，策略已改過` }, "舊") : null;
    const cohort = { pending_cohort: "待同批裁定", redundant: "同批比較未入選", batch_cancelled: "批次已取消" }[s.cohort_status];
    const outcome = cohort || (s.passed ? (s.ruleset_id === "two_round_v2" ? "首輪合格" : "五道門全過")
      : s.stopped_at != null ? `停在門 ${s.stopped_at}` : "尚無最終判定");
    return h("span.nowrap", null, h("span" + (s.passed && !cohort ? ".pos" : ""), null, outcome), " ", stale);
  }
  function genCell(g) {
    if (!g) return h("span.muted", null, "—");
    const lv = g.state === "running" || g.state === "ai_pending" ? ".run" : ["awaiting_ruling", "freezable", "impl_blocked", "review_mismatch", "review_unclear", "engine_gap"].includes(g.state) ? ".warn"
      : g.state === "frozen" ? ".ok" : "";
    return h("span.badge" + lv, { title: g.label }, g.label);
  }

  const priority = ["live", "shadow", "observing", "screen", "tune"];
  const level = { live: "ok", shadow: "ok", observing: "run", screen: "run", tune: "run", other: "idle" };
  const detailLink = (r) => "#/strategies/" + encodeURIComponent(r.code);
  const focusOf = (r) => r.focus && Object.hasOwn(level, r.focus.group)
    ? r.focus : { group: "other", label: "待確認", reason: "未取得本版判定" };
  function conclusion(r, explain = false) {
    const f = focusOf(r);
    return h("div.catalog-verdict", { title: f.reason || null },
      h("span.catalog-status." + (f.attention ? "warn" : level[f.group]), null, h("i", { "aria-hidden": "true" }), f.label || "待確認"),
      explain && f.reason && f.reason !== f.label ? h("span.catalog-reason", null, f.reason) : null);
  }
  function nextLink(r) {
    const f = focusOf(r);
    const href = /^#\/(?:strategies|screen|shadow|real|gen)(?:[/?]|$)/.test(f.href) ? f.href : detailLink(r);
    const action = f.action || "查看詳情";
    return h("a.catalog-action", { href, "data-focus-key": "next:" + r.code,
      "aria-label": action + " · " + (r.name || r.code) }, action, h("span", { "aria-hidden": "true" }, "→"));
  }
  function nameLink(v, r) {
    const name = (r.name || "").trim();
    const hasName = Boolean(name && name !== v);
    const title = hasName ? name + "（" + v + "）" : v;
    return h("a.mono.strategy-table-link", { href: "#/strategies/" + encodeURIComponent(v), title,
      "aria-label": `打開策略 ${v}${hasName ? "：" + name : ""}`, "data-focus-key": "strategy:" + v, onclick: (e) => e.stopPropagation() },
      h("span.strategy-list-name", null, hasName ? name : v), hasName ? h("span.strategy-list-code", null, v) : null);
  }
  let lastCatalog = "#/strategies";
  const focusTables = { ready: {}, research: {}, other: {} };
  function focusSection(key, title, rows) {
    if (!rows.length) return null;
    const other = key === "other";
    const rank = (r) => priority.indexOf(focusOf(r).group);
    rows.sort((a, b) => rank(a) - rank(b) || (a.name || a.code).localeCompare(b.name || b.code, "zh-Hant"));
    const table = FX.sortableTable([
      { key: "name", label: "策略名稱", get: (r) => r.name || r.code, fmt: (_, r) => nameLink(r.code, r) },
      { key: "symbol", label: "品種／週期", get: (r) => [r.symbol, r.timeframe].filter(Boolean).join(" "),
        fmt: (v) => h("span.mono", null, v || "—") },
      { key: "verdict", label: "目前結論", get: (r) => other ? focusOf(r).label : rank(r),
        fmt: (_, r) => conclusion(r, other || focusOf(r).attention) },
      { key: "action", label: "下一步", sortable: false, fmt: (_, r) => nextLink(r) },
    ], rows, { tableClass: "strategy-list-table", focusScope: "strategies:" + key, state: focusTables[key],
      pageSize: 50, rowKey: "code", onRow: (r) => FX.go(detailLink(r)) });
    return h("section.catalog-section", { "aria-label": title },
      other ? null : h("h3", null, title, h("span", null, rows.length)), table);
  }

  const tableState = {};
  FX.views.strategies = function (main, q) {
    FX.setTitle("策略庫");
    let filter = q?.get("lifecycle") || "";
    const diagnostic = !!filter || q?.get("view") === "diagnostics";
    let other = q?.get("view") === "other";
    let verdict = q?.get("status") || "";
    lastCatalog = location.hash;
    if (tableState.filter !== filter) tableState.page = 0;
    tableState.filter = filter;
    const bar = h("div.strategy-filters");
    const notice = h("div.list-read-status", { role: "status" });
    const box = h("div.catalog-content", { tabindex: "-1" });
    const summary = h("div.catalog-summary");
    const tabs = h("div.strategy-filter-list", { role: "group", "aria-label": "策略清單" });
    const narrow = h("select", { "aria-label": "按目前結論篩選", onchange: () => {
      verdict = narrow.value; updateList();
    } });
    const search = h("input", { type: "search", placeholder: "搜尋名稱、品種或代號", "aria-label": "搜尋策略",
      oninput: () => updateList() });
    search.value = q?.get("q") || "";
    const controls = h("div.catalog-controls", null, tabs, narrow, search);
    const head = h("div.page-head.catalog-head", null, h("div", null, h("h2", null, "策略庫"), summary), notice);
    const fallback = fold("查看原始進度與技術檢查");
    main.append(head, bar, box);
    let data = null;

    function updateList(nextTab) {
      if (nextTab !== undefined) { other = nextTab; verdict = ""; }
      const query = new URLSearchParams();
      if (other) query.set("view", "other");
      if (verdict) query.set("status", verdict);
      if (search.value.trim()) query.set("q", search.value.trim());
      lastCatalog = "#/strategies" + (query.toString() ? "?" + query : "");
      try { history.replaceState(null, "", lastCatalog); } catch (_) { /* 保留本頁狀態 */ }
      for (const state of Object.values(focusTables)) state.page = 0;
      render(data);
      if (nextTab !== undefined) tabs.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
    }

    function render(next) {
      data = next;
      const rows = next.strategies;
      // 保留總覽的舊進度深連結。舊服務沒有本版判定時，只提供查閱入口。
      const unavailable = rows.length && !rows.some((r) => r.focus);
      if (unavailable && !diagnostic && !fallback.parentNode) {
        main.append(fallback);
        fallback.append(bar, box);
      } else if (!unavailable && fallback.parentNode) {
        main.append(bar, box);
        fallback.remove();
      }
      if (diagnostic || unavailable) {
        FX.fill(summary, unavailable ? "本版資格待確認，暫時只能查閱原始進度。" : h("a", { href: "#/strategies" }, "← 返回可推進清單"));
        renderDiagnostics(next);
        return;
      }
      if (!bar.contains(controls)) FX.fill(bar, controls);
      const active = rows.filter((r) => priority.includes(focusOf(r).group));
      const rest = rows.filter((r) => focusOf(r).group === "other");
      const stages = [["live", "可評估實盤"], ["shadow", "可進影子"], ["observing", "正在影子觀察"]]
        .map(([group, text]) => {
          const count = active.filter((r) => r.focus.group === group).length;
          return count && count + " 項" + text;
        }).filter(Boolean);
      FX.fill(summary, other ? "點開舊版、草稿或已淘汰策略，可查看結果或重新生成。"
        : stages.length ? stages.join(" · ") : active.length ? "暫無可進影子或評估實盤的策略。" : "");
      const tab = (isOther, text, n) => h("button.strategy-filter-option" + (other === isOther ? ".on" : ""), {
        type: "button", "aria-pressed": String(other === isOther), "data-focus-key": "catalog:" + isOther,
        onclick: () => updateList(isOther),
      }, text, h("span.strategy-filter-count", null, n));
      FX.refreshDetails(tabs, tab(false, "可推進", active.length), tab(true, "其他策略", rest.length));
      const all = other ? rest : active;
      const options = Array.from(new Set(all.map((r) => focusOf(r).label))).filter(Boolean);
      if (!options.includes(verdict)) verdict = "";
      narrow.hidden = options.length < 2;
      FX.fill(narrow, h("option", { value: "" }, "全部結論"), options.map((label) => h("option", { value: label }, label)));
      narrow.value = verdict;
      const needle = search.value.trim().toLowerCase();
      const matches = (r) => [r.name, r.code, r.symbol, r.timeframe, r.regenerated_from].join(" ").toLowerCase().includes(needle);
      const selected = all.filter((r) => matches(r) && (!verdict || focusOf(r).label === verdict));
      const cross = needle && (other ? active : rest).filter(matches).length;
      const content = [];
      if (!rows.length) content.push(FX.empty("還沒有策略", "可從策略生成導入想法。"));
      else if (!selected.length && (needle || verdict)) content.push(FX.empty("找不到符合條件的策略", "請更換關鍵字或篩選條件。"));
      else if (!selected.length && !other) {
        content.push(h("div.catalog-empty", null, h("h3", null, "目前沒有可推進的策略"),
          h("p", null, "尚無本版符合影子、實盤評估或下一輪研究條件。"),
          h("button.btn", { type: "button", onclick: () => updateList(true) }, "查看其他策略"),
          h("a.btn", { href: "#/gen" }, "策略生成")));
      } else if (!selected.length) content.push(FX.empty("沒有其他策略"));
      else if (other) content.push(focusSection("other", "其他策略", selected));
      else content.push(focusSection("ready", "影子與實盤", selected.filter((r) => priority.indexOf(r.focus.group) < 3)),
        focusSection("research", "待篩選與調優", selected.filter((r) => priority.indexOf(r.focus.group) >= 3)));
      if (cross) content.push(h("button.btn.catalog-switch", { type: "button", onclick: () => updateList(!other) },
        (other ? "可推進" : "其他策略") + "中有 " + cross + " 項相符 →"));
      if (other) content.push(h("a.catalog-diagnostics", { href: "#/strategies?view=diagnostics" }, "查看完整進度與技術檢查"));
      FX.replaceListTable(box, content);
    }

    function renderDiagnostics(next) {
      const counts = Object.fromEntries((next.lifecycle || []).map((x) => [x.key, x.n]));
      const filterButton = (key, label, count) => h("button.strategy-filter-option" + (filter === key ? ".on" : ""), {
        type: "button", "aria-pressed": String(filter === key), "data-filter-key": key || "all",
        "data-focus-key": "filter:" + key, onclick: () => setF(key),
      }, h("span.strategy-filter-label", null, label), h("span.strategy-filter-count", null, count));
      const filters = h("div.strategy-filter-list", { role: "group", "aria-label": "按生命週期過濾" },
        filterButton("", "全部", next.strategies.length),
        (next.lifecycle || []).filter((x) => x.n || x.key === filter).map((x) => filterButton(x.key, x.label, x.n)));
      const rows = next.strategies.filter((r) => !filter || r.lifecycle === filter);
      let content;
      if (!next.strategies.length) content = FX.empty("還沒有策略", "在「策略生成」頁導入思路說明，或照 README 手動建 strategies/<代號>/。");
      else if (!rows.length) content = FX.empty("這一類沒有策略", counts[filter] === 0 ? "換一個過濾條件。" : "");
      else content = [FX.sortableTable([
        { key: "code", label: "策略", title: "依策略代號排序", fmt: nameLink },
        { key: "symbol", label: "品種／週期", get: (r) => (r.symbol || "") + (r.timeframe || ""), fmt: (_, r) => h("span.mono.nowrap", null, r.symbol ? `${r.symbol} ${r.timeframe || ""}` : "—") },
        { key: "lifecycle", label: "策略進度", get: (r) => FX.LIFECYCLE_ORDER.indexOf(r.lifecycle), fmt: (_, r) => lifeBadge(r) },
        { key: "freeze", label: "凍結", get: (r) => r.freeze.status + (r.freeze.version || ""), fmt: (_, r) => freezeBadge(r.freeze) },
        { key: "lint", label: "格式檢查", sortPending: lintPending(next), get: (r) => (r.lint ? (r.lint.ok ? 0 : 1) : 2),
          fmt: (_, r) => r.lint_pending ? h("span.muted", null, "待更新") : lintCell(r.lint), optional: true },
        { key: "verify", label: "校驗", get: (r) => (r.verify ? r.verify.time : null), fmt: (_, r) => verifyCell(r.verify), optional: true },
        { key: "screen", label: "篩選", get: (r) => (r.screen.passed ? 9 : r.screen.stopped_at || 0), fmt: (_, r) => screenCell(r.screen) },
        { key: "gen", label: "生成流程", get: (r) => (r.gen ? r.gen.label : null), fmt: (_, r) => genCell(r.gen), optional: true },
        { key: "last_run", label: "最近回測", get: (r) => (r.last_run ? FX.toSec(r.last_run.ran_at) : null),
          fmt: (_, r) => r.last_run ? h("span.small.nowrap", { title: r.last_run.run_id }, FX.ago(r.last_run.ran_at), h("span.muted", null, `（共 ${r.n_runs}）`)) : h("span.muted", null, "—") },
      ], rows, { sortKey: "code", tableClass: "strategy-list-table", focusScope: "strategies", state: tableState, pageSize: 50, rowKey: "code",
        onRow: (r) => FX.go("#/strategies/" + encodeURIComponent(r.code)) }),
      h("p.small.muted", null, "策略進度：只有規則單 → 有實現未凍結 → 已凍結、尚未篩選 → 篩選通過／停在某道門。凍結會記錄規則與程式版本；凍結後改過內容，須升版本並重新檢查、凍結。")];
      data = next;
      const filterHadFocus = bar.contains(document.activeElement);
      FX.refreshDetails(bar, filters);
      if (filterHadFocus && !bar.contains(document.activeElement)) bar.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
      FX.replaceListTable(box, content);
    }
    function setF(k) {
      filter = k;
      tableState.filter = k;
      tableState.page = 0;
      lastCatalog = "#/strategies" + (k ? "?lifecycle=" + k : "?view=diagnostics");
      try { history.replaceState(null, "", lastCatalog); } catch (e) { /* 忽略 */ }
      renderDiagnostics(data);
      bar.querySelector(`[data-filter-key="${k || "all"}"]`)?.focus({ preventScroll: true });
    }
    return { destroy: diagnostic
      ? FX.mountReadView("/api/strategies", notice, render, { preview: { label: "格式檢查", pending: lintPending } })
      : FX.mountReadView("/api/strategies?view=focus", notice, render) };
  };
  FX.LIFECYCLE_ORDER = ["sheet_only", "load_error", "mismatch", "unfrozen", "frozen", "historical", "pending_cohort",
    "redundant", "batch_cancelled", "undecided", "passed", "eliminated", "builtin"];

  const sha = (s) => (s ? h("span.mono.small", { title: s }, s.slice(0, 10) + "…") : "—");
  const section = (title, ...kids) => h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, title), ...kids);

  function fold(label, ...kids) {
    return h("details.panel.catalog-fold", null, h("summary", null, label), ...kids);
  }
  function lazyFold(label, create) {
    const details = fold(label);
    details.addEventListener("toggle", () => {
      if (details.open && details.isConnected && details.childElementCount === 1) details.appendChild(create());
    });
    return details;
  }

  FX.views.strategy = function (main, code) {
    FX.setTitle(code, "策略庫");
    const head = h("div.page-head.strategy-detail-head", null, h("div", null, h("h2", null, code), h("div.sub", null, "")),
      h("div.toolbar", null, h("a.btn", { href: lastCatalog }, "返回策略庫")));
    const box = h("div.strategy-detail");
    let optimize = null;
    let detailTimer = null, destroyed = false, freezeBusy = false, freezeFlash = "";
    main.append(head, box);
    FX.load(box, "/api/strategies/" + encodeURIComponent(code), renderDetail);
    // 從策略直接跑一次回測：只開放調參段，成本與倉位用平台預設，參數用策略預設；要改參數或成本，到回測列表打開一次回測再重跑
    async function quickRun(d) {
      const old = box.querySelector(".quick-run");
      if (old) { old.remove(); return; }
      let meta = {};
      try { meta = await FX.meta(); } catch (_) { /* 讀不到就用預設區間 */ }
      const tune = (meta.segments && meta.segments.tune) || ["2015-01-01", "2021-01-01"];
      const start = h("input", { type: "date", value: tune[0], min: tune[0], max: tune[1] });
      const end = h("input", { type: "date", value: tune[1], min: tune[0], max: tune[1] });
      const tf = FX.rerunTimeframe(d, meta, d.timeframe);
      // 品種可換：選策略本身以外的品種只是研究用試跑，照所選品種的規格執行，不寫篩選記錄、不改策略進度
      const symbols = Object.keys(meta.symbols || {});
      if (d.symbol && !symbols.includes(d.symbol)) symbols.unshift(d.symbol);
      const sym = h("select", null, symbols.map((x) => h("option", { value: x, selected: x === d.symbol }, x)));
      const symNote = h("p.small.warn");
      const go = h("button.btn.primary", { type: "submit" }, "開始回測");
      const blocks = d.trial_blocks || {};
      const syncSym = () => {
        const other = sym.value && d.symbol && sym.value !== d.symbol;
        const blocked = other ? blocks[sym.value] : null;
        symNote.hidden = !other;
        symNote.textContent = blocked ? `不能在 ${sym.value} 上試跑：${blocked}`
          : other ? `研究用試跑：策略本身是 ${d.symbol}，在 ${sym.value} 上跑一次只供參考，不算篩選，也不改變策略進度。策略裡按 ${d.symbol} 價位設定的距離不會跟著換算，結果可能失真。` : "";
        go.disabled = !!blocked;
      };
      sym.addEventListener("change", syncSym);
      syncSym();
      const msg = h("div");
      const panel = h("section.panel.quick-run", { style: { marginBottom: "16px", padding: "12px 16px" } },
        h("div.plate", null, "跑一次回測"),
        h("p.small.muted", null, `只限調參段（${tune[0]} 至 ${tune[1]}，終點不含），不動用驗證段與保留段。成本用數據自帶點差、每筆風險 1%、初始資金 10,000 美元，參數全用策略預設。`),
        tf.value ? null : h("p.small.warn", null, `策略判定週期 ${d.timeframe || "未知"} 不在可選週期內，請手動選一個。`),
        h("form.rerun", { onsubmit: async (e) => {
          e.preventDefault(); FX.clear(msg);
          if (!(start.value < end.value)) { msg.appendChild(FX.errorBox("起始日期須早於結束日期")); return; }
          if (end.value > tune[1] || start.value < tune[0]) { msg.appendChild(FX.errorBox(`只能在調參段內：${tune[0]} 至 ${tune[1]}`)); return; }
          go.disabled = true;
          try {
            const created = await FX.post("/api/jobs", { strategy: d.code, symbol: sym.value || d.symbol, tf: tf.value, start: start.value, end: end.value,
              cost: "data", slippage: 0, sizing: "risk", risk: 1, balance: 10000, params: {} });
            msg.appendChild(h("p.ok", null, created.deduplicated ? "此要求已受理，已沿用既有任務。 " : "已提交回測。 ",
              h("a", { href: created.run_id ? "#/run/" + encodeURIComponent(created.run_id) : "#/runs?job=" + encodeURIComponent(created.id || created.job_id) },
                created.run_id ? "查看已記錄的條件與結果" : "查看任務狀態")));
            if (created.deduplicated && (created.id || created.job_id)) FX.go("#/runs?job=" + encodeURIComponent(created.id || created.job_id));
          } catch (err) { msg.appendChild(FX.errorBox(err.message)); }
          finally { go.disabled = !!(sym.value !== d.symbol && blocks[sym.value]); }
        } },
          h("label.field", null, h("span", null, "品種"), sym),
          h("label.field", null, h("span", null, "判定週期"), tf),
          h("label.field", null, h("span", null, "起始日期（UTC，含）"), start),
          h("label.field", null, h("span", null, "結束日期（UTC，不含）"), end),
          symNote, h("div.toolbar", null, go)), msg);
      box.prepend(panel);
    }
    function renderDetail(d) {
      if (destroyed) return;
      if (optimize && optimize.destroy) optimize.destroy();
      optimize = null;
      FX.clear(box);
      FX.setTitle(d.name || d.code, "策略庫");
      FX.fill(head.firstChild.firstChild, d.name || d.code);
      const f = focusOf(d);
      const stamp = [d.symbol, d.timeframe, d.freeze.status === "frozen" && "v" + d.freeze.version].filter(Boolean).join(" · ");
      FX.fill(head.firstChild.lastChild, stamp ? h("span.mono", null, stamp) : null, conclusion(d, true));
      const tb = head.lastChild;
      FX.fill(tb,
        d.has_code && !d.load_error ? h("button.btn.primary", { type: "button", onclick: () => quickRun(d) }, "跑一次回測") : null,
        FX.regenerationButton?.(box, d),
        h("a.btn", { href: lastCatalog }, "返回策略庫"));

      if (d.load_error) box.appendChild(h("p.warn", null, "策略載入失敗，暫時不能回測。詳情見進階診斷。"));
      if (d.freeze.status === "mismatch") box.appendChild(h("p.warn", null, "策略已改動，須重新校驗和凍結。"));
      if (d.freeze.trades_conflict) box.appendChild(h("p.warn", null, "同區間重驗的成交與凍結時不同，請升版後重新校驗。"));
      else if (d.freeze.deps_changed?.length) box.appendChild(h("p.warn", null, "系統程式已更新，請先重新校驗。"));
      else if (d.freeze.simulation_unverified) box.appendChild(h("p.warn", null, "舊版未記錄回測結算規則，請用原校驗區間重新核對成交。指令見進階診斷。"));
      const results = FX.strategyResults?.(d);
      if (results) box.appendChild(results);
      const links = h("nav.catalog-tools", { "aria-label": "策略相關操作" });
      const hasLink = (href) => Array.from(results?.querySelectorAll("a") || []).some((a) => a.getAttribute("href") === href);
      if (f.href && f.href !== detailLink(d) && !hasLink(f.href)) links.appendChild(nextLink(d));
      if ((d.screen.state !== "none" || d.screen.archived) && !f.href?.startsWith("#/screen/") && !hasLink("#/screen/" + encodeURIComponent(d.code)))
        links.appendChild(h("a", { href: "#/screen/" + encodeURIComponent(d.code) }, "篩選明細"));
      if (d.gen?.regenerated_from) links.appendChild(h("a", {
        href: "#/strategies/" + encodeURIComponent(d.gen.regenerated_from), title: d.gen.regenerated_from,
      }, "查看原策略"));
      const historyLink = h("a", { href: "#/runs?strategy=" + encodeURIComponent(d.code) }, "查看全部回測");
      if (links.childElementCount) box.appendChild(links);
      const previous = FX.previousSelection?.(d);
      if (previous) box.appendChild(previous);

      // 表單開啟時才查行情或掛載資格，首頁判定只影響排序與呈現。
      const frozen = d.freeze.status === "frozen" && !d.freeze.deps_changed?.length && !d.load_error;
      const pending = freezeBusy || d.gen?.queued_step === "freeze" || d.gen?.step === "freeze";
      const canFreeze = d.freeze_eligibility?.eligible ?? d.gen?.actions?.freeze;
      const diagnostics = fold("進階診斷與生成紀錄");
      diagnostics.appendChild(h("div.toolbar", null, h("code", null, d.code),
        d.gen ? h("a.btn", { href: "#/gen/" + encodeURIComponent(d.code) }, "生成流程") : null));
      if (d.load_error) diagnostics.appendChild(FX.errorBox(d.load_error));
      if (d.freeze.deps_changed?.length) diagnostics.appendChild(h("p.warn", null, d.freeze.deps_changed.join("、")));
      diagnostics.appendChild(h("div.cards", { style: { marginBottom: "16px" } },
        card("策略進度", lifeBadge(d)), card("品種／週期", [d.symbol, d.timeframe].filter(Boolean).join(" ") || "—"),
        card("規則單版本", d.version ? "v" + d.version : "—"), card("凍結", freezeBadge(d.freeze), d.freeze.label),
        card("格式檢查", lintCell(d.lint)), card("最近校驗", verifyCell(d.verify)),
        card("篩選", screenCell(d.screen)), card("生成流程", genCell(d.gen))));
      if (frozen) {
        freezeFlash = "";
        if (f.group === "shadow") box.appendChild(nextAction(d));
        else diagnostics.appendChild(lazyFold("手動建立模擬管道", () => nextAction(d)));
      } else if (!d.builtin) {
        (canFreeze || pending || freezeFlash ? box : diagnostics).appendChild(nextAction(d));
      }
      if (!d.builtin && d.has_code && typeof FX.liveMountPanel === "function") {
        const mount = lazyFold("核對實盤掛載條件", () => {
          const host = h("div.strategy-live-mount");
          FX.liveMountPanel(host, d.code);
          return host;
        });
        (f.group === "live" ? box : diagnostics).appendChild(mount);
      }
      if (frozen && typeof FX.optimizePanel === "function") {
        const explore = lazyFold("探索參數與深度回測", () => {
          optimize = FX.optimizePanel(d.code, d.params);
          return optimize;
        });
        box.appendChild(explore);
        if (new URLSearchParams(location.hash.split("?")[1]).get("view") === "manual-deep") explore.open = true;
      }

      if (d.engines && d.has_code) {
        const fingerprint = (v) => v ? h("code", { style: { overflowWrap: "anywhere" } }, v) : "未記錄";
        diagnostics.appendChild(h("details.panel", { style: { marginBottom: "16px" } },
          h("summary", { style: { cursor: "pointer" } }, "引擎版本（SHA-256）"),
          h("dl.kv", null,
            h("dt", null, "策略程式生成時"), h("dd", null, fingerprint(d.engines.generation)),
            h("dt", null, d.freeze.version ? `凍結 v${d.freeze.version} 時` : "凍結時"), h("dd", null, fingerprint(d.engines.frozen)),
            h("dt", null, d.verify && !d.verify.current ? "最近校驗（舊實現）" : "最近校驗"), h("dd", null, fingerprint(d.engines.verified)))));
      }
      if (d.sheet) diagnostics.appendChild(h("details.panel", { style: { marginBottom: "16px" } },
        h("summary", { style: { cursor: "pointer" } }, h("span.plate", { style: { display: "inline-flex", margin: 0 } }, "規則單（點開預覽）")),
        h("div", { style: { marginTop: "10px" } }, FX.md(d.sheet))));
      else if (!d.builtin) diagnostics.appendChild(section("規則單", h("p.muted", null, "還沒有規則單。")));

      if (d.params.length) diagnostics.appendChild(section("參數表", FX.sortableTable([
        { key: "name", label: "參數", fmt: (v) => h("code", null, v) },
        { key: "default", label: "默認值", fmt: (v) => h("span.mono", null, v) },
        { key: "range", label: "允許範圍", fmt: (v) => h("span.mono", null, v) },
        { key: "meaning", label: "含義" },
        { key: "source", label: "出處", optional: true },
      ], d.params, { tableClass: "small" })));
      if (d.lint_detail && ((d.lint_detail.errors || []).length || (d.lint_detail.warnings || []).length)) {
        const l = d.lint_detail;
        const issues = section("格式檢查的問題",
          (l.errors || []).length ? h("ul.neg", null, l.errors.map((e) => h("li", null, (e.where ? e.where + "：" : "") + e.message))) : null,
          (l.warnings || []).length ? h("details", null, h("summary.small.muted", null, `提醒 ${l.warnings.length} 條`),
            h("ul.small", null, l.warnings.map((e) => h("li", null, (e.where ? e.where + "：" : "") + e.message)))) : null);
        if (d.gen) issues.appendChild(repairControl(d));
        diagnostics.appendChild(issues);
      } else if (d.gen && d.has_sheet) {
        (canFreeze && !frozen ? box : diagnostics).appendChild(repairControl(d));
      }

      const grid = h("div.grid-2", { style: { marginBottom: "16px" } });
      grid.appendChild(h("section.panel", null, h("div.plate", null, "凍結歷史"), d.freeze_history.length ? FX.sortableTable([
        { key: "version", label: "版本", fmt: (v) => h("b.mono", null, "v" + v) },
        { key: "frozen_at", label: "凍結於", get: (r) => FX.toSec(r.frozen_at), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)) },
        { key: "sheet_sha256", label: "規則單指紋", fmt: sha, optional: true },
        { key: "code_sha256", label: "實現指紋", fmt: sha, optional: true },
        { key: "engine_sha256", label: "凍結引擎", fmt: sha, optional: true },
        { key: "deps_confirmed", label: "系統代碼確認", fmt: (v) => v ? FX.fmtTime(v) : "—", optional: true },
      ], d.freeze_history, { sortKey: "version", asc: false, tableClass: "small" }) : h("p.muted", null, d.builtin ? "內置示例不走凍結流程。" : "還沒有凍結過。")));
      const v = d.verify_record;
      const verifyChecks = v ? v.checks.filter((c) => !(v.passed && v.n_trades === 0 && c.name === "試跑有成交")) : [];
      grid.appendChild(h("section.panel", null, h("div.plate", null, "校驗記錄"), !v ? h("p.muted", null, "還沒有校驗記錄。") : h("div", null,
        h("dl.kv", null,
          h("dt", null, "結論"), h("dd", null, h("span." + (v.passed ? "pos" : "neg"), null, v.passed ? "通過" : "不通過"), d.verify && !d.verify.current ? h("span.badge.warn", { style: { marginLeft: "6px" } }, "是改動之前的") : null),
          h("dt", null, "時間"), h("dd", null, FX.fmtTime(v.time)),
          h("dt", null, "區間"), h("dd.mono", null, FX.rangeText(v.range[0], v.range[1])),
          h("dt", null, "成交"), h("dd", null, `${fmtInt(v.n_trades)} 筆（多 ${fmtInt(v.n_long)}、空 ${fmtInt(v.n_short)}）`, v.passed && v.current && v.n_trades === 0 ? h("span.badge", { style: { marginLeft: "4px" }, title: "校驗通過；此區間沒有觸發成交，不代表執行失敗；沒有成交樣本時，成交行為的抽查覆蓋有限" }, "待優化 · 0 筆成交") : null),
          h("dt", null, "出場原因"), h("dd", null, (v.exit_reasons || []).map(FX.reasonText).join("、") || "—"),
          h("dt", null, "截斷點"), h("dd", null, `${v.n_cuts} 個`)),
        verifyChecks.length ? h("ul.small", { style: { paddingLeft: "18px", marginBottom: 0 } }, verifyChecks.map((c) => h("li", { class: c.passed ? "" : "neg" }, (c.passed ? "通過：" : "不通過：") + c.name + (c.detail ? "——" + c.detail : "")))) : null,
        h("p.small.muted", null, "校驗只查對錯，不看成績。"))));
      diagnostics.appendChild(grid);

      const sr = d.screen_record;
      if (sr) diagnostics.appendChild(section("篩選記錄摘要",
        h("div.toolbar", null, screenCell({ ...d.screen, archived: null }),
          h("span.muted.small", null, `v${sr.version} · ${FX.fmtTime(sr.screened_at)}`), d.screen.state === "stale" ? h("span.badge.warn", null, "策略已改過，需要重新篩選") : null,
          h("span.grow"), h("a", { href: "#/screen/" + encodeURIComponent(d.code) }, "看每道門的數字")),
        h("div.toolbar", { style: { marginTop: "10px" } }, sr.gates.map((g) => h("span.badge" + ({ pass: ".ok", fail: ".fault" }[g.status] || ".idle"), null,
          `${g.id === "correlation" ? "相關性" : "門 " + g.id} ` + ({ pass: "通過", fail: "不通過", unchecked: "未查",
            not_reached: "未到此門", not_applicable: "不適用", pending_cohort: "待同批裁定", redundant: "同批比較未入選",
            candidate: "已入選", statistical_fail: "統計未通過", pending: "待處理", batch_cancelled: "批次已取消" }[g.status] || g.status || "未記錄"))))));

      // 抽查報告
      const sbox = h("div");
      if (d.samples.length) {
        for (const s of d.samples) {
          const body = h("div");
          const det = h("details", { style: { borderTop: "1px solid var(--line)", padding: "6px 0" } },
            h("summary", { style: { cursor: "pointer" } }, h("span.mono", null, s.name), h("span.muted.small", null, `　${FX.num(s.size / 1024, 0)} KB · ${FX.fmtTime(s.mtime)}`)), body);
          det.addEventListener("toggle", () => {
            if (!det.open || body.firstChild) return;
            FX.load(body, `/api/strategies/${encodeURIComponent(d.code)}/samples/${encodeURIComponent(s.name)}`, (r) => body.appendChild(FX.md(r.text)));
          });
          sbox.appendChild(det);
        }
      } else sbox.appendChild(h("p.muted", null, "還沒有抽查報告。"));
      diagnostics.appendChild(section(`抽查報告 · ${d.samples.length}`, sbox));

      if (d.runs.length) box.appendChild(fold("歷次回測記錄（含舊版）", historyLink, FX.sortableTable([
        { key: "ran_at", label: "運行於", get: (r) => FX.toSec(r.ran_at),
          fmt: (v, r) => h("a.mono.nowrap.strategy-table-link", { href: "#/run/" + encodeURIComponent(r.run_id), title: r.run_id }, v == null ? "開啟紀錄" : FX.fmtTime(v)) },
        { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
        { key: "start", label: "區間", get: (r) => FX.toSec(r.start), fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)), optional: true },
        { key: "segment", label: "段", get: (r) => r.segment && r.segment.label, fmt: (_, r) => FX.segBadge(r.segment, r.holdout) },
        { key: "freeze", label: "凍結", get: (r) => (r.freeze ? r.freeze.status : ""), fmt: (_, r) => FX.freezeBadge(r.freeze), optional: true },
        { key: "n_trades", label: "筆數", num: true, fmt: fmtInt },
      ], d.runs, { sortKey: "ran_at", asc: false, rowClass: (r) => (r.holdout ? "row-holdout " : ""), onRow: (r) => FX.go("#/run/" + encodeURIComponent(r.run_id)) })));
      else diagnostics.appendChild(historyLink);
      box.appendChild(diagnostics);
      diagnostics.appendChild(section("在終端機運行", h("div.cmds", null, d.commands.map((c) => h("div", null, h("code", null, ".venv/bin/" + c.cmd), h("span", null, c.what)))),
        h("p.small.muted", null, "這些命令都在項目根目錄運行。")));
    }
    return { destroy() { destroyed = true; if (detailTimer) clearTimeout(detailTimer); if (optimize && optimize.destroy) optimize.destroy(); } };

    function nextAction(d) {
      const body = h("div.strategy-next-action");
      const title = h("div.strategy-next-head", null, h("div.plate", null, d.freeze.status === "frozen" ? "影子運行" : "凍結條件"));
      body.appendChild(title);
      const frozen = d.freeze?.status === "frozen" && !(d.freeze.deps_changed || []).length && !d.load_error;
      const mismatched = d.freeze?.status === "mismatch";
      if (frozen) freezeFlash = "";
      else if (freezeFlash) body.appendChild(h("p.warn", { role: "status" }, freezeFlash));
      if (frozen) {
        body.appendChild(h("div", null, h("p", null, h("span.badge.ok", null, `目前固定版本 v${d.freeze.version}`), "　選擇行情來源建立模擬管道。")));
        body.appendChild(h("a.btn", { href: "#/screen/" + encodeURIComponent(d.code) }, d.screen?.state === "current" ? "查看篩選結果" : "前往策略篩選"));
        FX.shadowForm(body, d);
      } else {
        const eligibility = d.freeze_eligibility;
        const genActions = d.gen?.actions || {};
        const canFreeze = eligibility ? eligibility.eligible : Boolean(genActions.freeze);
        const reasons = (eligibility?.reasons || []).filter(Boolean);
        if (mismatched) reasons.unshift("策略文件與已凍結版本不一致，需建立新版本並重新檢查。");
        if (!reasons.length) {
          if (d.load_error) reasons.push("策略實現無法載入：" + d.load_error);
          if (!d.has_sheet && !d.builtin) reasons.push("缺少規則單。");
          if (!d.has_code && !d.builtin) reasons.push("尚無策略實現。");
          if (d.lint && !d.lint.ok) reasons.push("格式檢查未通過。");
          if (d.verify && (!d.verify.passed || !d.verify.current)) reasons.push(d.verify.current ? "實現校驗未通過。" : "目前校驗記錄已過期，需重新校驗。");
          if (d.gen?.state === "review_failed" || d.gen?.state === "review_mismatch" || d.gen?.state === "review_unclear") reasons.push("抽查尚未通過，請到生成流程重新抽查。");
          if (d.gen?.state === "engine_gap") reasons.push("目前有未支援的引擎能力。");
          if (d.gen?.state === "impl_blocked") reasons.push("實現校驗未通過。");
          if (d.gen?.state === "freezable") reasons.push("抽查或凍結條件尚未完成。");
        }
        if (d.gen?.state_note && !reasons.includes(d.gen.state_note)) reasons.unshift(d.gen.state_note);
        const freezeStep = d.gen?.live?.step === "freeze" || d.gen?.step === "freeze" || d.gen?.current_phase === "freeze";
        if ((d.gen?.state === "queued" && (d.gen?.queued_step === "freeze" || d.gen?.step === "freeze")) || (d.gen?.state === "running" && freezeStep)) {
          freezeBusy = true;
          body.appendChild(h("p", { role: "status" }, "凍結任務進行中；完成後此處會自動更新。"));
          if (!detailTimer) detailTimer = setTimeout(refreshDetail, 2500);
        } else if (d.gen?.state === "queued" || d.gen?.state === "running") {
          body.appendChild(h("p", { role: "status" }, "生成流程任務正在排隊或執行；請先完成該步驟，再依最新條件凍結。"));
          if (d.gen?.state === "queued" && !detailTimer) detailTimer = setTimeout(refreshDetail, 4000);
        } else if (canFreeze && !freezeBusy) {
          if (reasons.length) body.appendChild(h("ul.strategy-gate-reasons", null, reasons.map((r) => h("li", null, r))));
          const status = h("p.small.muted", { id: "strategy-freeze-help" }, "凍結會保存當前規則單與實作版本。通過首輪、相關性去重及第二輪保留段驗證後，才會自動加入影子。");
          const genPath = "/api/gen/" + encodeURIComponent(d.code);
          let freezeView = null;
          const button = h("button.btn.primary", { type: "button", "aria-describedby": "strategy-freeze-help", onclick: async () => {
            if (freezeBusy || button.disabled || !button.isConnected) return;
            if (!window.confirm("確認凍結這個版本？凍結會產生固定的版本號，供篩選與影子運行使用；之後再修改規則單或策略，必須重新凍結成新版本。")) return;
            freezeBusy = true; button.disabled = true; button.textContent = "正在排入凍結…";
            let result;
            try { result = d.gen ? await FX.postGeneration(freezeView, genPath + "/freeze", {}, [d.code])
              : await FX.post(`/api/strategies/${encodeURIComponent(d.code)}/freeze`, {}); }
            catch (e) {
              status.textContent = "凍結未能開始：" + e.message;
              button.disabled = !!d.gen && (e.status === 409 || e.status === 503);
              button.textContent = "凍結版本"; freezeBusy = false;
              if (button.disabled) status.append(" ", h("a", { href: "#/gen/" + encodeURIComponent(d.code) }, "核對生成任務"));
              return;
            }
            if (!d.gen && result.freeze) {
              status.textContent = `已凍結 v${result.freeze.version}。正在更新策略狀態…`;
              freezeBusy = false;
              try { const fresh = await FX.get("/api/strategies/" + encodeURIComponent(code)); if (!destroyed) renderDetail(fresh); }
              catch (e) { status.textContent = `已凍結 v${result.freeze.version}，但狀態更新失敗：${e.message}。`; status.appendChild(h("button.btn", { type: "button", onclick: async () => { try { renderDetail(await FX.get("/api/strategies/" + encodeURIComponent(code))); } catch (err) { status.textContent = "更新失敗：" + err.message; } } }, "重新整理")); }
            } else { freezeFlash = "已排入凍結任務，等待後端完成凍結。"; status.textContent = freezeFlash; refreshDetail(); }
          } }, "凍結版本");
          body.append(button, status);
          if (d.gen) {
            button.disabled = true;
            FX.get(genPath).then((view) => {
              if (!button.isConnected) return;
              const reason = FX.generationProblem(view) || (view.code !== d.code || view.state !== d.gen.state ||
                view.updated !== d.gen.updated || !view.actions?.freeze ? "生成任務已變更，請核對後再凍結。" : "");
              if (reason) {
                FX.fill(status, reason, " ", h("a", { href: "#/gen/" + encodeURIComponent(d.code) }, "核對生成任務"));
                return;
              }
              freezeView = view;
              button.disabled = false;
            }).catch((e) => { if (button.isConnected) FX.fill(status, "無法確認生成任務。", FX.errorBox(e.message, refreshDetail)); });
          }
        } else {
          body.appendChild(h("p", null, mismatched ? "目前版本與凍結記錄不一致。" : "尚未符合凍結條件。"));
          if (reasons.length) body.appendChild(h("ul.strategy-gate-reasons", null, reasons.map((r) => h("li", null, r))));
          if (d.gen) body.appendChild(h("a.btn", { href: "#/gen/" + encodeURIComponent(d.code) }, "前往生成流程處理"));
          else if (!d.has_sheet || !d.has_code) body.appendChild(h("a.btn", { href: "#/gen/" + encodeURIComponent(d.code) }, "前往策略生成"));
        }
        if (frozen === false && d.freeze?.status === "frozen" && (d.freeze.deps_changed || []).length)
          body.appendChild(h("p.warn", null, "凍結後相依系統代碼有變更，重新校驗前不能加入影子運行。"));
      }
      return h("section.panel.strategy-next-panel", null, body);
    }

    async function refreshDetail() {
      if (detailTimer) clearTimeout(detailTimer); detailTimer = null;
      if (destroyed) return;
      if (FX.isEditing() || box.querySelector(".strategy-regenerate")) { detailTimer = setTimeout(refreshDetail, 3000); return; }
      try {
        const fresh = await FX.get("/api/strategies/" + encodeURIComponent(code));
        if (destroyed) return;
        if (FX.isEditing() || box.querySelector(".strategy-regenerate")) { detailTimer = setTimeout(refreshDetail, 3000); return; }
        const gen = fresh.gen || {};
        const freezing = gen.step === "freeze" || gen.queued_step === "freeze" || gen.live?.step === "freeze";
        if (freezeBusy && ["queued", "running"].includes(gen.state) && freezing) {
          detailTimer = setTimeout(refreshDetail, 2500);
          return;
        }
        const watchedFreeze = freezeBusy;
        freezeBusy = false;
        if (watchedFreeze && fresh.freeze?.status !== "frozen" && gen.state_note) freezeFlash = "凍結未完成：" + gen.state_note;
        else if (watchedFreeze && fresh.freeze?.status !== "frozen" && freezeFlash) freezeFlash = "凍結任務已結束，但策略仍未凍結；請檢查生成流程後重試。";
        renderDetail(fresh);
      } catch (e) {
        if (!destroyed) {
          const action = box.querySelector(".strategy-next-action");
          if (action && !action.querySelector("[data-freeze-refresh-error]")) { const err = h("p.neg.small", { "data-freeze-refresh-error": "" }, "無法更新凍結狀態：" + e.message + "。", h("button.btn", { type: "button", onclick: refreshDetail }, "重試")); action.appendChild(err); }
        }
      }
    }
  };

  FX.shadowForm = async function shadowForm(panel, d, run = null) {
    const form = h("form.shadow-add-form", { "aria-label": "加入影子運行" });
    panel.appendChild(form);
    const note = h("div.small.muted", { role: "status", "aria-live": "polite" }, "讀取行情來源…");
    form.appendChild(note);
    try {
      const [live, pipelines] = await Promise.all([FX.get("/api/live"), run ? [] : FX.get("/api/shadow")]);
      if (!form.isConnected) return;
      const used = new Set((pipelines || []).map((x) => x.config?.id).filter(Boolean));
      const quoted = (live.sources || []).flatMap((s) => (s.symbols || []).filter((x) => x.symbol === d.symbol && x.last_bar).map((x) => ({ s, x })));
      const precision = run?.quote_precision;
      if (run && !Number.isInteger(precision?.digits)) throw new Error("無法核對回測的報價精度，請重新載入回測。");
      const overrides = new Map(Object.entries(precision?.sources || {}));
      const sourceDigits = (id) => overrides.get(id) ?? precision.default_digits;
      const sources = run ? quoted.filter(({ s }) => sourceDigits(s.id) === precision.digits) : quoted;
      const excluded = run ? quoted.filter(({ s }) => sourceDigits(s.id) !== precision.digits) : [];
      const name = h("input", { type: "text", required: true, maxlength: 48, pattern: "[a-z0-9][a-z0-9_\\-]{0,47}", autocomplete: "off", "aria-label": "影子管道名稱", placeholder: `${String(d.symbol || "strategy").toLowerCase()}_${d.code.slice(0, 16)}` });
      const statusText = (s, x) => {
        const sourceState = { offline: "來源離線", broker_down: "MT4 未連上券商", stopped: "接收端未啟動" }[s.state];
        const state = x.note || (x.session_status === "closed" ? "休市" : sourceState || "行情可用");
        return ` · ${state}`;
      };
      const source = h("select", { required: true, "aria-label": "行情來源" }, sources.map(({ s, x }) =>
        h("option", { value: s.id }, `${s.server || s.id}${s.server && s.server !== s.id ? ` · ${s.id}` : ""} · ${x.symbol}${statusText(s, x)}`)));
      if (run) {
        name.value = run.name;
        if (sources.some(({ s }) => s.id === run.preferred_source)) source.value = run.preferred_source;
        else if (sources.length > 1) {
          source.prepend(h("option", { value: "" }, "選擇行情來源"));
          source.value = "";
        }
      }
      const submit = h("button.btn.primary", { type: "submit" }, "加入影子運行");
      const err = h("div.small.neg", { role: "alert" });
      FX.fill(form, h("div.strategy-shadow-meta", null, h("b", null, `${d.code} v${d.freeze.version}`), h("span.muted", null, ` · ${d.symbol} ${d.timeframe || ""}`)),
        run ? h("p.small.muted", null, precision.recorded ? `這筆回測記錄的報價精度為 ${precision.digits} 位小數。` :
          `舊回測未記錄報價精度，依現行 ${d.symbol} 品種規格的 ${precision.digits} 位小數核對來源。`) : null,
        excluded.length ? h("p.small.warn", null, "報價精度不同的來源：" +
          excluded.map(({ s }) => `${s.id}（${sourceDigits(s.id) ?? "未知"} 位）`).join("、")) : null,
        sources.length ? h("div.strategy-shadow-fields", null,
          run ? null : h("label", null, "管道名稱", name), h("label", null, "行情來源", source))
          : h("p.warn", null, quoted.length ? "目前沒有符合核對精度的行情來源。" :
            `目前沒有含有最近 K 線的 ${d.symbol} 行情來源；請先讓來源收到行情。`),
        h("p.small.muted", null, "僅記錄模擬成交；收到新 K 線後開始處理。休市或停更來源仍可選。"), err,
        sources.length ? submit : null);
      form.addEventListener("submit", async (event) => {
        event.preventDefault(); err.textContent = "";
        if (submit.disabled || !sources.length) return;
        const id = name.value.trim(); name.value = id;
        if (!form.reportValidity()) return;
        if (!run && used.has(id)) { err.textContent = "這個管道名稱已存在，請換一個名稱。"; name.focus(); return; }
        submit.disabled = true; submit.setAttribute("aria-busy", "true");
        try {
          const result = await FX.post("/api/shadow/add", { name: id, strategy: d.code, source: source.value,
            version: d.freeze.version, ...(run ? { run_id: run.id, quote_digits: precision.digits } : {}) });
          FX.fill(form, h("p.ok", { role: "status" }, result.existing ? `已找到影子管道「${result.id}」。` : `影子管道「${result.id || id}」已建立。`),
            h("a.btn.primary", { href: "#/shadow/" + encodeURIComponent(result.id || id) }, "查看影子管道"));
        } catch (e) { err.textContent = e.message; submit.disabled = false; submit.removeAttribute("aria-busy"); }
      });
    } catch (e) {
      note.className = "small neg";
      FX.fill(note, "無法讀取行情來源或管道：" + e.message + " ", h("button.btn", { type: "button", onclick: () => { form.remove(); shadowForm(panel, d, run); } }, "重試"));
    }
  };

  function card(label, value, title) {
    return h("div.card", { title: title || null }, h("div.card-label", null, label), h("div.card-value", { style: { fontSize: "var(--fs-md)", fontFamily: "var(--font-sans)" } }, value));
  }

  function repairControl(d) {
    const path = "/api/gen/" + encodeURIComponent(d.code) + "/repair";
    const wrap = h("div", { style: { marginTop: "12px" } });
    const busy = d.gen && ["queued", "running"].includes(d.gen.state);
    const open = h("button.btn", { type: "button", disabled: busy }, busy ? "生成任務進行中" : "手動修正");
    wrap.appendChild(open);
    if (busy) wrap.appendChild(h("p.small.muted", null, "任務排隊或執行期間不能手動修改；請完成後重試。"));
    let panel = null;
    open.addEventListener("click", async () => {
      if (panel) { panel.hidden = !panel.hidden; return; }
      panel = h("div.panel", { style: { marginTop: "10px" } }, FX.loading("讀取可修正文件…"));
      wrap.appendChild(panel);
      try {
        let state = await FX.get(path);
        let problem = FX.generationProblem(state);
        let frozen = state.frozen_version !== null && state.frozen_version !== undefined;
        let draftStarted = false;
        const editableImpl = () => state.files.impl !== null && state.files.impl !== undefined;
        const firstError = (d.lint_detail && d.lint_detail.errors || [])[0];
        const firstWhere = String(firstError && firstError.where || "");
        const firstFile = /(?:strategy\.py|\.py\b|實現|impl)/i.test(firstWhere) ? "impl" : "sheet";
        let currentFile = frozen ? "sheet" : (firstFile === "impl" && editableImpl() ? "impl" : (state.files.sheet !== null && state.files.sheet !== undefined ? "sheet" : "impl"));
        let text = state.files[currentFile] || "";
        const picker = h("select", { "aria-label": "選擇修正文件" });
        const fillPicker = () => FX.fill(picker, h("option", { value: "sheet" }, "規則單"),
          (!frozen || draftStarted) && editableImpl() ? h("option", { value: "impl" }, "實現文件") : null);
        fillPicker();
        picker.value = currentFile;
        const area = h("textarea", { rows: 16, spellcheck: false, style: { width: "100%", boxSizing: "border-box", fontFamily: "var(--font-mono, monospace)" }, "aria-label": "文件內容" });
        area.value = text;
        const status = h("div.small", { role: "status", style: { marginTop: "8px" } });
        const serviceNotice = h("div");
        const preview = h("pre.small", { style: { whiteSpace: "pre-wrap", overflow: "auto", maxHeight: "240px" } });
        const save = h("button.btn", { type: "button" }, "確認並保存");
        const draftOptIn = frozen ? h("label", { class: "small" }, h("input", { type: "checkbox" }), ` 建立 v${state.frozen_version + 1} 草稿（原凍結版本會保留在歷史中）`) : null;
        const draftCheck = frozen ? draftOptIn.querySelector("input") : null;
        const protectedNote = frozen ? h("p.warn", null, `已有凍結版本 v${state.frozen_version}。先建立規則單草稿，再編輯實現文件。`) : null;
        let saving = false;
        const setPreview = () => {
          const next = area.value;
          const oldLines = text.split("\n"), newLines = next.split("\n");
          let start = 0;
          while (start < oldLines.length && start < newLines.length && oldLines[start] === newLines[start]) start++;
          let endOld = oldLines.length, endNew = newLines.length;
          while (endOld > start && endNew > start && oldLines[endOld - 1] === newLines[endNew - 1]) { endOld--; endNew--; }
          const lines = [];
          if (next === text) lines.push("文件內容尚未修改");
          else lines.push(`差異自第 ${start + 1} 行起`);
          oldLines.slice(start, endOld).forEach((line) => lines.push("- " + line));
          newLines.slice(start, endNew).forEach((line) => lines.push("+ " + line));
          if (frozen && draftCheck.checked) lines.push(`草稿版本：v${state.frozen_version} → v${state.frozen_version + 1}；原凍結版本保留在歷史。`);
          FX.fill(preview, lines.join("\n"));
          const tooLarge = new TextEncoder().encode(next).length > 1000000;
          save.disabled = saving || !!problem || tooLarge || (frozen ? !draftCheck.checked : next === text);
          if (serviceNotice.textContent !== problem) FX.fill(serviceNotice, problem ? h("div.warn", { role: "status" }, problem) : null);
          if (tooLarge) status.textContent = "文件超過 1,000,000 bytes 上限。";
          else if (status.textContent === "文件超過 1,000,000 bytes 上限。") status.textContent = "";
        };
        picker.addEventListener("change", () => {
          if (area.value !== text && !window.confirm("切換文件會捨棄這份文件尚未保存的修改。確定切換？")) {
            picker.value = currentFile;
            return;
          }
          currentFile = picker.value; text = state.files[currentFile] || ""; area.value = text; status.textContent = ""; setPreview();
          focusIssue();
        });
        function focusIssue() {
          const candidates = (d.lint_detail && d.lint_detail.errors || []).concat(d.lint_detail && d.lint_detail.warnings || []);
          const fileHint = currentFile === "sheet" ? /(?:\.md|sheet|規則單)/i : /(?:\.py|impl|strategy)/i;
          const issue = candidates.find((x) => x.where && fileHint.test(x.where));
          const where = String(issue && issue.where || "");
          const match = where.match(/第\s*(\d+)\s*行/) || where.match(/(?:^|[:：])\s*(\d+)(?::\d+)?\s*$/);
          if (!match) return;
          const line = Math.max(1, Number(match[1]));
          const offset = area.value.split("\n").slice(0, line - 1).join("\n").length + (line > 1 ? 1 : 0);
          area.focus(); area.setSelectionRange(offset, offset);
          const lineHeight = parseFloat(getComputedStyle(area).lineHeight) || 20;
          area.scrollTop = Math.max(0, (line - 2) * lineHeight);
        }
        area.addEventListener("input", setPreview);
        save.addEventListener("click", async () => {
          if (save.disabled || !save.isConnected) return;
          saving = true; picker.disabled = true; area.disabled = true; save.disabled = true;
          let saved = false;
          status.className = "small"; status.textContent = "正在保存並重新檢查…";
          try {
            const submittedDraft = frozen && draftCheck.checked;
            const result = await FX.postGeneration(state, path, { revision: state.revision, file: currentFile,
              text: area.value, ...(submittedDraft ? { draft: true } : {}) }, [d.code]);
            saved = true;
            const lintOk = !!(result.lint && result.lint.ok);
            if (lintOk) {
              status.className = "small pos";
              const next = { verify: "平台重新校驗", impl: "寫實現" }[result.next_step];
              status.textContent = `已保存，格式檢查通過${next ? "，已排入" + next : ""}。正在更新策略詳情…`;
              const detail = "#/strategies/" + encodeURIComponent(d.code);
              setTimeout(() => { if (location.hash === detail) FX.go(detail); }, 250);
            } else {
              text = area.value;
              const fresh = await FX.get(path);
              if (fresh.revision !== result.revision || fresh.expected?.owner !== state.expected?.owner) throw new Error("生成任務已更新");
              state = fresh;
              problem = FX.generationProblem(fresh);
              status.className = "small neg";
              status.textContent = `已保存；格式檢查仍有 ${result.lint && result.lint.n_errors !== undefined ? result.lint.n_errors : "一些"} 個問題。可直接在此繼續修改，差異會以剛保存的內容為基準。`;
              if (submittedDraft) {
                frozen = false; draftStarted = true; currentFile = "sheet";
                picker.disabled = false; fillPicker(); picker.value = currentFile;
                area.value = state.files.sheet || ""; text = area.value;
                draftOptIn.hidden = true; protectedNote.hidden = true;
                status.textContent += " 草稿已建立；可切換到實現文件繼續修正。";
              }
              saving = false; picker.disabled = false; area.disabled = false;
              setPreview(); focusIssue();
            }
          } catch (err) {
            if (saved || err.status === 409 || err.status === 503) problem = "請保留目前的修改，重新開啟策略詳情後核對。";
            status.className = "small neg"; status.textContent = (saved ? "已保存，無法確認最新狀態：" : "保存失敗：") + err.message + "。你的修改仍保留在編輯框中。";
            saving = false; picker.disabled = false; area.disabled = false; setPreview();
          }
        });
        FX.fill(panel, h("div.toolbar", null, h("label", null, "文件　", picker), h("span.grow"), save),
          serviceNotice, protectedNote, draftOptIn, h("p.small.muted", null, "修正內容會在保存前顯示差異；遇到版本衝突時可保留編輯後重試。"), area,
          h("div.small.muted", null, "保存前差異預覽"), preview, status);
        setPreview(); focusIssue();
        if (draftCheck) draftCheck.addEventListener("change", setPreview);
      } catch (err) {
        FX.fill(panel, FX.errorBox("無法讀取修正文件：" + err.message, () => { panel.remove(); panel = null; open.click(); }));
      }
    });
    return wrap;
  }
})();
