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
    passed: "--ok", eliminated: "--idle", builtin: "--line-strong",
  };
  const SEG = { tune: "調參", validate: "驗證", holdout: "保留" };
  const plate = (text, link) => h("div.plate", null, text, link ? h("a", { href: link[0] }, link[1]) : null);
  const fmtInt = (n) => FX.num(n, 0);

  function annunciator(items) {
    const box = h("div.annunciator");
    if (!items.length) {
      box.appendChild(h("div.ann.clear", null, FX.dot("ok"), h("div", null, h("b", null, "沒有要你處理的事"), h("span", null, "隊列、策略、數據都沒有異常。"))));
      return box;
    }
    for (const a of items) {
      box.appendChild(h("a.ann." + a.level, { href: a.href }, FX.dot(a.level === "info" ? "idle" : a.level),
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
    const rows = Object.entries(data);
    if (!rows.length) return FX.empty("還沒有數據", "先在終端機導入歷史包。", "python -m fx import-archive");
    return h("div", null, rows.map(([sym, d]) => {
      const tot = Object.values(d.segments).reduce((a, b) => a + b, 0) || 1;
      const age = d.last_age_seconds;
      const ageLevel = age === null ? "idle" : age > 7 * 86400 ? "warn" : "ok";
      return h("div.datarow", null, h("div.sym", null, sym),
        h("div", null,
          h("div.segbar", { title: "按三段的 M1 根數" }, ["tune", "validate", "holdout"].map((k) => h("i." + k, { style: { width: ((d.segments[k] || 0) / tot * 100) + "%" } }))),
          h("div.seg-nums", null, ["tune", "validate", "holdout"].map((k) => h("span", null,
            h("span.seg-key", { style: { background: `var(--seg-${k})` } }), SEG[k] + " ", h("b", null, fmtInt(d.segments[k] || 0))))),
          h("div.seg-nums", null,
            h("span", null, "M1 ", h("b", null, FX.fmtTime(d.first, "date")), " → ", h("b", null, FX.fmtTime(d.last))),
            h("span", { title: "最後一根 M1 的時間距今" }, FX.dot(ageLevel), " 最後一根 ", h("b", null, FX.ago(d.last))),
            d.derived_ok ? null : h("span.neg", null, "缺少合成週期"))));
    }), h("p.small.muted", { style: { margin: "8px 0 0" } }, "三段：" + Object.entries(segs).map(([k, [a, b]]) => `${SEG[k]} ${a} 至 ${b || "今"}`).join("；") + "。補數據：到數據頁按「更新行情與 COT」，或系統頁「執行補齊」。"));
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
    const line = (title, x, fmt) => h("div", { style: { marginBottom: "10px" } },
      h("div", { style: { display: "flex", alignItems: "baseline", gap: "10px" } },
        h("span.mono", { style: { fontSize: "var(--fs-xxl)", fontWeight: 600 } }, fmtInt(x.count)), h("span", null, title)),
      h("div.small.muted", null, x.last ? "最近一次 " + fmt(x.last) : "從未動用"));
    return h("div", null,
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
    const refreshLine = h("div.sub.muted", null, "讀取總覽狀態…");
    const head = h("div.page-head", null, h("div", null, h("h2", null, "總覽"),
      h("div.sub", null, "整套系統現在的狀態。此頁只讀；建立或調整作業請前往對應頁面。"), refreshLine));
    const box = h("div.overview-page");
    const projections = h("div.projection-grid", { "aria-label": "作業狀態" });
    main.append(head, projections, box);
    let timer = null, dead = false;
    function render(o) {
      FX.clear(box);
      FX.clear(refreshLine).append(`更新於 ${FX.fmtTime(o.now, "sec")}（${FX.tzLabel()}）· 每 30 秒自動刷新`);
      const stopped = o.offnetwork?.stopped_pipelines || [];
      const stopSummary = stopped.map((p) => `${p.id}：${p.as_of ? FX.fmtTime(p.as_of, "sec") : "尚無處理時間"}`).join("；");
      const vpnNotice = o.offnetwork?.worker_connection === "vpn" ? h("section.panel", { style: { marginBottom: "16px" } },
        h("b", null, "家裡工作站透過 VPN 可達"),
        h("p.small", { style: { margin: "6px 0 0" } }, "目前連線使用已配置的 Tailscale 路徑；研究派工仍按工作站用途與資源限制判斷。")) : null;
      const networkNotice = o.offnetwork?.offnetwork ? h("section.panel", { style: { marginBottom: "16px", borderColor: "var(--warn)" } },
        h("b", null, "Mac 目前不在家裡網路"),
        h("p.small", { style: { margin: "6px 0 0" } }, "Demo 行情或家裡工作站暫不可達；影響範圍以各影子管道的路由與最近合格來源為準。"),
        stopped.length ? h("p.small.muted", { style: { margin: "4px 0 0" } }, "影子停在（", FX.tzLabel(), "）：", stopSummary) : null) : null;
      box.append(
        ...(networkNotice ? [networkNotice] : []), ...(vpnNotice ? [vpnNotice] : []),
        h("section.panel", { style: { marginBottom: "16px" } }, plate(o.attention.length ? `需要你處理或知道 · ${o.attention.length} 項` : "需要你處理"), annunciator(o.attention)),
        h("section.panel", { style: { marginBottom: "16px" } }, plate("開發階段", ["#/system", "系統信息"]), track(o.roadmap)),
        h("section.panel", { style: { marginBottom: "16px" } }, plate("實時數據（MT4）", ["#/live", "打開實時數據"]),
          FX.livePanel(o.live || { running: false, sources: [], start_cmd: "python -m fx bridge" })),
        h("div.grid-2", { style: { marginBottom: "16px" } },
          h("section.panel", null, plate("數據", ["#/data", "查看數據"]), dataPanel(o.data, o.segments)),
          h("section.panel", null, plate("策略", ["#/strategies", "打開策略庫"]), strategyPanel(o.strategies))),
        h("div.grid-2", { style: { marginBottom: "16px" } },
          h("section.panel", null, plate("生成隊列", ["#/gen", "打開策略生成"]), genPanel(o.gen)),
          h("section.panel", null, plate("保留段與驗證段"), usagePanel(o.usage))),
        h("div.grid-3", null, recentPanels(o.recent)),
      );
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
    function load(first) {
      if (dead) return;
      if (FX.isEditing()) { clearTimeout(timer); timer = setTimeout(() => load(false), 3000); return; }
      if (first) FX.clear(box).appendChild(FX.loading());
      FX.get("/api/projection/overview").then((p) => {
        if (dead) return;
        const opened = new Set(Array.from(projections.querySelectorAll?.("details[open][data-projection-key]") || []).map((node) => node.getAttribute("data-projection-key")));
        FX.clear(projections);
        const panels = p.panels || {};
        const links = { gen: "#/gen", screen: "#/screen", pregate: "#/screen", scheduler: "#/system", admission: "#/system", shadow: "#/shadow" };
        Object.entries(panels).forEach(([name, panel]) => {
          const title = FX.pageLabel(name);
          try { projections.appendChild(FX.projectionPanel(title, panel, links[name] || null, { compact: true })); }
          catch (e) { projections.appendChild(FX.projectionPanel(title, { error: { message: e.message } })); }
        });
        Array.from(projections.querySelectorAll?.("details[data-projection-key]") || []).forEach((node) => {
          if (opened.has(node.getAttribute("data-projection-key"))) node.open = true;
        });
        projections.hidden = !projections.childElementCount;
      }).catch((e) => {
        if (dead) return;
        FX.clear(projections).appendChild(FX.projectionPanel("標準化狀態", { error: { message: e.message } }));
      });
      FX.get("/api/overview").then((o) => { if (!dead) render(o); }).catch((e) => { if (!dead && (first || !box.firstChild || box.querySelector(".loading"))) FX.clear(box).appendChild(FX.errorBox(e.message, () => load(true))); })
        .finally(() => { if (!dead) { clearTimeout(timer); timer = setTimeout(() => load(false), 30000); } });
    }
    load(true);
    const onTz = () => load(false);
    document.addEventListener("fx-tz", onTz);
    return { destroy() { dead = true; clearTimeout(timer); document.removeEventListener("fx-tz", onTz); } };
  };
})();
