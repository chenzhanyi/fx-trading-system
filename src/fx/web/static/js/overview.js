/* 總覽（首頁）：要你處理的事、開發階段、數據、策略、生成隊列、最近活動、保留段與驗證段的使用。全部來自 /api/overview。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const GATE_STATUS_LABELS = {
    pass: "通過", fail: "未通過", not_reached: "未到此門", not_applicable: "不適用", unchecked: "尚未檢查",
    pending_cohort: "等待同批比較", pending: "待處理", redundant: "已去重淘汰",
    candidate: "已入選", statistical_fail: "統計檢查未通過", unknown: "未知",
  };
  const gateStatusLabel = (status) => Object.hasOwn(GATE_STATUS_LABELS, status)
    ? GATE_STATUS_LABELS[status] : (status == null || status === "" ? "未知" : String(status));

  FX.LIFECYCLE_COLOR = {
    sheet_only: "--faint", load_error: "--fault", mismatch: "--fault", unfrozen: "--accent", frozen: "--run",
    historical: "--faint", pending_cohort: "--warn", redundant: "--idle", batch_cancelled: "--idle",
    undecided: "--warn", passed: "--ok", eliminated: "--idle", builtin: "--line-strong",
  };
  const SEG = { tune: "調參", validate: "驗證", holdout: "保留" };
  const SEG_KEYS = ["tune", "validate", "holdout"];
  const plate = (text, link) => h("h3.plate", null, h("span", null, text), link ? h("a", { href: link[0] }, link[1]) : null);
  const fmtInt = (n) => FX.num(n, 0);
  function keyFocusTargets(root) {
    const counts = new Map();
    Array.from(root.querySelectorAll?.("a[href],button") || []).forEach((node) => {
      if (node.getAttribute("data-focus-key")) return;
      const parent = node.parentElement;
      const base = node.tagName.toLowerCase() === "a"
        ? `link:${node.getAttribute("href") || ""}`
        : `button:${parent?.className || "overview"}:${node.getAttribute("type") || "button"}`;
      const n = counts.get(base) || 0;
      counts.set(base, n + 1);
      node.setAttribute("data-focus-key", `${base}:${n}`);
    });
  }

  function annunciator(items) {
    const box = h("div.annunciator");
    if (!items.length) {
      box.appendChild(h("div.ann.clear", null, h("span.ann-level", null, "正常"), h("div", null, h("b", null, "沒有要你處理的事"), h("span", null, "隊列、策略、數據都沒有異常。"))));
      return box;
    }
    for (const a of items) {
      box.appendChild(h("a.ann." + a.level, { href: a.href }, h("span.ann-level", null, ({ fault: "錯誤", warn: "注意", info: "資訊" })[a.level] || "提醒"),
        h("div", null, h("b", null, a.text), a.detail ? h("span", null, a.detail) : null)));
    }
    return box;
  }

  function track(road) {
    const box = h("div");
    if (road.errors && road.errors.length) box.appendChild(FX.errorBox("config/roadmap.yaml 格式不對：" + road.errors.join("；")));
    if (!road.stages.length) return box;
    box.appendChild(h("div.track", { role: "list" }, road.stages.map((s) => h("div.station." + s.status, { role: "listitem", title: `階段 ${s.stage}：${s.name}（${s.status_label}）\n${s.note}` },
      h("span.node", null, s.status === "done" ? "✓" : String(s.stage)),
      h("div.s-name", null, s.name), h("div.s-state", null, s.status_label)))));
    const active = road.stages.filter((s) => s.status === "in_progress");
    const done = road.stages.filter((s) => s.status === "done").length;
    box.appendChild(h("div.stage-note", null, h("span.mono", null, `${done}/${road.stages.length}`), " 個階段已完成。",
      ...active.map((s) => h("div", { style: { marginTop: "4px" } }, h("b", null, `進行中 · 階段 ${s.stage} ${s.name}：`), s.note))));
    return box;
  }

  function dataPanel(data, segs) {
    const rows = Object.entries(data || {});
    if (!rows.length) return FX.empty("還沒有數據", "先在終端機導入歷史包。", "python -m fx import-archive");
    return h("div", null, rows.map(([sym, d]) => {
      const segments = d.segments || {};
      const values = SEG_KEYS.map((key) => Number(segments[key]) || 0);
      const tot = values.reduce((a, b) => a + b, 0);
      const age = d.last_age_seconds;
      const ageLevel = age == null ? "idle" : age > 7 * 86400 ? "warn" : "ok";
      const bar = h("div.m1-coverage-bar", { role: "img", title: "分段寬度按實際 M1 根數比例；細線表示 25% 間隔", "aria-label": `${sym} 三段 M1 根數比例：` + SEG_KEYS.map((k, i) => `${SEG[k]} ${tot ? (values[i] / tot * 100).toFixed(1) : "0.0"}%`).join("，") },
        SEG_KEYS.map((k, i) => h("i." + k, { style: { width: (tot ? values[i] / tot * 100 : 0) + "%" } })));
      return h("article.m1-coverage-row", null,
        h("div.m1-coverage-head", null, h("span.m1-symbol", null, sym), h("span.m1-rows", null,
          h("span", null, "M1 根數 "), h("b", null, d.rows == null ? "—" : fmtInt(d.rows)))),
        bar,
        h("div.m1-segment-values", null, SEG_KEYS.map((k, i) => h("div.m1-segment-value." + k, null,
          h("span.m1-segment-label", null, SEG[k]), h("b", null, fmtInt(values[i]))))),
        h("div.m1-freshness", null, FX.dot(ageLevel), " 最後資料 ", h("b", { title: d.last ? FX.fmtTime(d.last, "sec") : "時間未知" }, d.last ? FX.ago(d.last) : "時間未知"),
          age > 7 * 86400 ? h("span.m1-data-stale", null, " · 資料過舊") : null,
          d.derived_ok ? null : h("span.m1-derived-missing", null, " · 缺少合成週期")),
        h("div.m1-range-inline", null, "範圍 ", h("b", null, FX.fmtTime(d.first, "date"), " → ", FX.fmtTime(d.last, "sec"))));
    }), h("details.m1-coverage-notes", { "data-refresh-key": "periods" }, h("summary", null, "數據分段與補數據說明"),
      h("p.m1-segment-periods", null, "三段：" + Object.entries(segs || {}).map(([k, period]) => `${SEG[k] || k} ${period?.[0] || "—"} 至 ${period?.[1] || "今"}`).join("；")),
      h("p.m1-data-action", null, "需要補數據？到數據頁按「更新行情與 COT」，或系統頁「執行補齊」。")));
  }

  function attentionPanel(items) {
    const all = Array.isArray(items) ? items : [];
    const front = all.filter((item) => item.level === "fault");
    const visible = all.slice(0, 4);
    front.forEach((item) => { if (!visible.includes(item)) visible.push(item); });
    const rest = all.filter((item) => !visible.includes(item));
    return h("div.attention-content", null, annunciator(visible), rest.length ?
      h("details.attention-more", { "data-refresh-key": "attention-more" }, h("summary", null, `其餘 ${rest.length} 項待處理事項`), annunciator(rest)) : null);
  }

  function projectionClues(panels) {
    let faults = 0, sourceErrors = 0, stale = 0, unknown = 0;
    const names = [];
    Object.entries(panels || {}).forEach(([name, panel]) => {
      if (panel?.error) { faults++; names.push(FX.pageLabel(name) + "讀取失敗"); }
      const errors = panel?.source_errors && typeof panel.source_errors === "object" ? Object.entries(panel.source_errors) : [];
      sourceErrors += errors.length;
      errors.slice(0, 2).forEach(([source]) => names.push(FX.pageLabel(source) + "來源錯誤"));
      const cards = Array.isArray(panel?.cards) ? panel.cards : [];
      faults += cards.filter((card) => card.state === "fault").length;
      unknown += cards.filter((card) => card.state === "unknown").length;
      stale += cards.filter((card) => card.stale || card.state === "stale").length;
    });
    return { count: Object.keys(panels || {}).length, faults, sourceErrors, stale, unknown, names: [...new Set(names)].slice(0, 3) };
  }

  function strategyPanel(st) {
    const tot = st.total || 1;
    const lc = st.lifecycle;
    return h("div", null,
      h("div.readouts", { style: { marginBottom: "10px" } },
        h("a.readout", { href: "#/strategies" }, h("div.v", null, fmtInt(st.total)), h("div.l", null, "策略總數")),
        ...["passed", "eliminated", "frozen"].map((k) => {
          const x = lc.find((y) => y.key === k);
          return h("a.readout" + (x.n ? "" : ".dim"), { href: "#/strategies?lifecycle=" + k }, h("div.v", null, fmtInt(x.n)), h("div.l", null, x.label));
        })),
      h("div.dist", { title: "按生命週期的分佈" }, lc.filter((x) => x.n).map((x) => h("i", { title: `${x.label} ${x.n}`, style: { width: (x.n / tot * 100) + "%", background: `var(${FX.LIFECYCLE_COLOR[x.key]})` } }))),
      h("div.dist-legend", null, lc.map((x) => h("a" + (x.n ? "" : ".zero"), { href: "#/strategies?lifecycle=" + x.key },
        h("span.seg-key", { style: { background: `var(${FX.LIFECYCLE_COLOR[x.key]})` } }), x.label, h("span.n", null, fmtInt(x.n))))));
  }

  function genPanel(g) {
    if (!g.enabled) return FX.empty("策略生成沒有啟用");
    const r = (n, label, level, title) => h("a.readout" + (n ? "" : ".dim"), { href: "#/gen", title },
      h("div.v", null, fmtInt(n)), h("div.l", null, FX.dot(n ? level : "idle"), label));
    return h("div", null,
      g.paused ? h("a.ann.fault", { href: "#/gen", style: { marginBottom: "10px" } }, FX.dot("fault"),
        h("div", null, h("b", null, "隊列已暫停"), h("span", null, g.pause_reason || "額度用盡；到策略生成頁點「恢復隊列」"))) : null,
      h("div.readouts", null,
        r(g.running, "運行中", "run", "正在調用 AI 的任務"),
        r(g.queued, "排隊", "idle", `同時最多 ${g.max_parallel} 條在跑，其餘排隊`),
        r(g.awaiting, "等裁定", "warn", `共 ${g.awaiting_questions} 題，其中必答 ${g.awaiting_required} 題`),
        r(g.failed, "失敗／中斷", "fault", "可在詳情頁重跑那一步")),
      h("p.small.muted", { style: { margin: "8px 0 0" } }, `共 ${g.total} 條任務；`,
        g.awaiting ? `等裁定 ${g.awaiting} 條（${g.awaiting_questions} 題，其中必答 ${g.awaiting_required}）；` : "",
        g.freezable ? `可凍結 ${g.freezable} 條；` : "", `已凍結 ${g.frozen} 條。`));
  }

  function usagePanel(u) {
    const line = (title, x, fmt) => h("div.overview-usage-metric", null,
      h("div.overview-usage-count", null,
        h("span.mono.overview-usage-number", null, fmtInt(x.count)), h("span", null, title)),
      h("div.small.muted", null, x.last ? "最近一次 " + fmt(x.last) : "從未動用"));
    return h("div.overview-usage", null,
      line("次動用保留段", u.holdout, (r) => FX.joinText([FX.fmtTime(r.time), FX.joinText([r.strategy, r.symbol, r.timeframe], " ")])),
      line("次動用驗證段", u.validation, (r) => FX.joinText([FX.fmtTime(r.time), FX.joinText([r.strategy, r.version], " "),
        r.result])),
      h("p.small.muted", { style: { margin: 0 } }, "保留段到最後才用一次；驗證段每多看一次，參考價值就少一分。完整記錄在", h("a", { href: "#/system" }, "系統頁"), "。"));
  }

  function feed(items, empty, fn) {
    if (!items.length) return h("p.muted.small", null, empty);
    return h("ul.feed", null, items.map(fn));
  }

  FX.views.overview = function (main) {
    FX.setTitle("總覽");
    const refreshLine = h("div.overview-refresh-state.list-read-status", { role: "status", "aria-live": "polite" });
    const head = h("div.page-head.overview-head", null, h("div", null, h("h2", null, "總覽"), refreshLine));
    const box = h("div.overview-page");
    const lowerBox = h("div.overview-page.overview-lower");
    const projectionBody = h("div.overview-projection-body");
    const projectionStatus = h("span.overview-projection-clue", { role: "status" }, "讀取作業狀態…");
    const projectionRetry = h("button.btn.overview-inline-retry", { type: "button", hidden: true, onclick: () => projectionPoll.refresh() }, "重試");
    const projectionDetails = h("details.overview-projection", { "data-refresh-key": "projection" },
      h("summary", null, h("b", null, "完整作業狀態"), projectionStatus), projectionBody);
    const projectionSummary = projectionDetails.firstElementChild;
    main.append(head, box, projectionDetails, projectionRetry, lowerBox);
    let lastProjectionAt = null;
    function render(o) {
      const topContent = h("div");
      const lowerContent = h("div.overview-lower");
      const stopped = o.offnetwork?.stopped_pipelines || [];
      const stopSummary = stopped.map((p) => `${p.id}：${p.as_of ? FX.fmtTime(p.as_of, "sec") : "尚無處理時間"}`).join("；");
      const vpnNotice = o.offnetwork?.worker_connection === "vpn" ? h("div.overview-vpn-notice", null,
        h("b", null, "家裡工作站透過 VPN 可達"),
        h("span.small", null, "目前連線使用已配置的 Tailscale 路徑；研究派工仍按工作站用途與資源限制判斷。")) : null;
      const networkNotice = o.offnetwork?.offnetwork ? h("section.panel", { style: { marginBottom: "16px", borderColor: "var(--warn)" } },
        h("b", null, "Mac 目前不在家裡網路"),
        h("p.small", { style: { margin: "6px 0 0" } }, "Demo 行情或家裡工作站暫不可達；影響範圍以各影子管道的路由與最近合格來源為準。"),
        stopped.length ? h("p.small.muted", { style: { margin: "4px 0 0" } }, "影子停在（", FX.tzLabel(), "）：", stopSummary) : null) : null;
      topContent.append(
        ...(networkNotice ? [networkNotice] : []),
        h("div.overview-primary-grid", null,
          h("section.panel.overview-data-panel", null, plate("歷史行情", ["#/data", "查看數據"]), dataPanel(o.data, o.segments)),
          h("section.panel.overview-attention-panel", null, plate(o.attention.length ? `待處理事項 · ${o.attention.length} 項` : "待處理事項"), attentionPanel(o.attention || []))),
        h("div.grid-2.overview-key-grid", null,
          h("section.panel", null, plate("策略庫", ["#/strategies", "打開策略庫"]), strategyPanel(o.strategies)),
          h("div.overview-queue-stack", null,
            h("section.panel", null, plate("生成隊列", ["#/gen", "打開策略生成"]), genPanel(o.gen)),
            h("section.panel", null, plate("保留段與驗證段"), usagePanel(o.usage)))),
      );
      lowerContent.append(
        h("section.panel.overview-section", null, plate("開發階段", ["#/system", "系統信息"]), track(o.roadmap)),
        h("section.panel.overview-section", null, plate("實時數據（MT4）", ["#/live", "打開實時數據"]), vpnNotice,
          FX.livePanel(o.live || { running: false, sources: [], start_cmd: "python -m fx bridge" })),
        h("div.grid-3.overview-recent", null, recentPanels(o.recent)),
      );
      keyFocusTargets(topContent);
      keyFocusTargets(lowerContent);
      FX.refreshDetails(box, ...Array.from(topContent.childNodes));
      FX.refreshDetails(lowerBox, ...Array.from(lowerContent.childNodes));
    }

    function recentPanels(recent) {
      const runRows = feed(recent.runs, "還沒有回測。", (r) => h("li", null,
        h("a.t", { href: "#/run/" + encodeURIComponent(r.run_id), title: r.strategy_title || r.strategy_key || r.run_id }, r.strategy_title || r.strategy_key || r.run_id),
        h("span.w", null, FX.ago(r.ran_at)),
        h("div.d", null, FX.joinText([r.symbol, r.timeframe], " "), FX.segBadge(r.segment, r.holdout),
          r.n_trades !== null && r.n_trades !== undefined ? h("span.mono", null, fmtInt(r.n_trades) + " 筆") : null)));
      const screenRows = feed(recent.screens, "還沒有篩選過。篩選在終端機運行。", (r) => h("li", null,
        h("a.t", { href: "#/screen/" + encodeURIComponent(r.code), title: r.name || r.code }, r.name || r.code), h("span.w", null, FX.ago(r.screened_at)),
        h("div.d", null, h("span.mono", null, r.code),
              r.ruleset_id ? h("span.badge", { title: r.ruleset_id }, FX.rulesetLabel(r.ruleset_id, "規則版本未知")) : h("span.badge", null, "規則版本未知"),
          h("span.badge", null, r.version == null ? "策略版本未知" : `策略 v${r.version}`),
          r.rules_revision == null ? null : h("span.badge", null, `修訂 ${r.rules_revision}`),
          r.state === "stale" ? FX.stateBadge("stale", { label: "篩選記錄已過期" }) : null,
          screenGates(r))));
      const genRows = feed(recent.gen, "還沒有生成任務。", (r) => {
        const trimmedLabel = typeof r.state_label === "string" ? r.state_label.trim() : "";
        return h("li", null,
          h("a.t", { href: "#/gen/" + encodeURIComponent(r.code), title: r.name || r.code }, r.name || r.code), h("span.w", null, FX.ago(r.updated)),
          h("div.d", null, h("span.mono", null, r.code), FX.stateBadge(r.state, {
            label: trimmedLabel && !/^[a-z0-9_]+$/i.test(trimmedLabel) ? r.state_label : undefined,
          })));
      });
      return [
        h("section.panel", null, plate("最近的回測", ["#/runs", "全部"]), runRows),
        h("section.panel", null, plate("最近的篩選", ["#/screen", "全部"]), screenRows),
        h("section.panel", null, plate("最近的生成活動", ["#/gen", "全部"]), genRows),
      ];
    }

    function screenGates(record) {
      const gates = Object.entries(record.gates || {});
      const gateName = ([id, gate]) => gate.name || `門 ${id}`;
      const gateResult = (gate) => gate.status || (gate.passed === true ? "pass" : gate.passed === false ? "fail" : "unknown");
      const stop = record.stopped_at == null ? null : String(record.stopped_at);
      const stopLabel = stop ? gateName([stop, record.gates?.[stop] || {}]) : null;
      const stopBadge = stopLabel ? h("span.badge.warn", { title: stop }, "停止於：" + stopLabel) : null;
      if (!gates.length) return h("span.overview-screen-gate", null, FX.stateBadge("unknown", { label: "門結果未知" }), stopBadge);
      const passed = gates.filter(([, gate]) => gateResult(gate) === "pass").map(gateName);
      const failed = gates.filter(([, gate]) => gateResult(gate) === "fail").map(gateName);
      const other = gates.filter(([, gate]) => !["pass", "fail"].includes(gateResult(gate)))
        .map((entry) => `${gateName(entry)}（${gateStatusLabel(gateResult(entry[1]))}）`);
      return h("span.overview-screen-gate", null,
        passed.length ? h("span.small.pos", null, "通過：", FX.joinText(passed, "、")) : null,
        failed.length ? h("span.small.neg", null, "未通過：", FX.joinText(failed, "、")) : null,
        other.length ? h("span.small.muted", null, FX.joinText(other, "、")) : null, stopBadge);
    }
    const projectionPoll = FX.visiblePoll(async (signal) => {
      if (FX.isEditing()) return 3000;
      if (!projectionBody.firstChild) projectionStatus.textContent = "正在更新…";
      try {
        const p = await FX.get("/api/projection/overview", { signal });
        if (signal.aborted) return;
        const content = h("div");
        const panels = p.panels || {}, clue = projectionClues(panels);
        Object.entries(panels).forEach(([name, panel]) => {
          const title = FX.pageLabel(name);
          try { content.appendChild(FX.projectionPanel(title, panel, ({ gen: "#/gen", screen: "#/screen", pregate: "#/screen", scheduler: "#/system", admission: "#/system", shadow: "#/shadow" })[name] || null, { compact: true })); }
          catch (e) { clue.faults++; clue.names.push(title + "渲染失敗"); content.appendChild(FX.projectionPanel(title, { error: { message: e.message } })); }
        });
        if (!clue.count) content.appendChild(FX.empty("目前沒有作業狀態面板"));
        keyFocusTargets(content);
        FX.refreshDetails(projectionBody, ...Array.from(content.childNodes));
        const retryHadFocus = document.activeElement === projectionRetry;
        projectionRetry.hidden = true;
        if (retryHadFocus) projectionSummary?.focus?.({ preventScroll: true });
        projectionStatus.textContent = !clue.count ? "0 個面板 · 尚無資料" : [
          `${clue.count} 個面板`, clue.faults ? `故障 ${clue.faults} 項` : "", clue.sourceErrors ? `來源錯誤 ${clue.sourceErrors} 項` : "",
          clue.stale ? `過期 ${clue.stale} 項` : "", clue.unknown ? `未知 ${clue.unknown} 項` : "",
        ].filter(Boolean).join(" · ") + (clue.names.length ? ` · ${[...new Set(clue.names)].slice(0, 3).join("、")}` : "");
        lastProjectionAt = p.as_of || new Date().toISOString();
      } catch (e) {
        if (signal.aborted) return;
        if (!lastProjectionAt) FX.refreshDetails(projectionBody, FX.projectionPanel("標準化狀態", { error: { message: e.message } }));
        FX.fill(projectionStatus, lastProjectionAt ? ["上次成功讀取 ", FX.timeNode(lastProjectionAt, "sec"), ` · 更新失敗：${e.message}`] : `作業狀態讀取失敗：${e.message}`);
        projectionRetry.hidden = false;
      }
      return 30000;
    });
    const stopOverview = FX.mountReadView("/api/overview", refreshLine, render, { interval: 30000 });
    projectionPoll.refresh();
    return { destroy() { stopOverview(); projectionPoll.destroy(); } };
  };
})();
