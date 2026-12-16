(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  let inFlight = 0;
  let rebalance = null;   // 「自動委派」預覽：{ plan } 或 { error }；跨刷新保留，直到套用或取消
  let rerender = null;
  const LABELS = { waiting: "等候行情", current: "已處理", closed: "休市", stale: "行情停更",
    gap: "等待補發", error: "處理失敗" };

  // 卡在「等待補發」時，為何還不能往下走（主／備援兩個行情來源）。
  const GAP_REASONS = {
    invalid_primary_quote: "主來源這一分鐘的報價不完整（缺賣價），備援來源也沒有這一分鐘，暫停等候",
    invalid_backup_quote: "備援來源這一分鐘的報價不完整，主來源也沒有這一分鐘，暫停等候",
    waiting_backup: "主來源已確認這一分鐘券商無報價，正等備援來源一併確認",
    backup_stale: "備援來源已停止回報；主來源也還沒確認這一分鐘券商無報價，等主來源補發",
    waiting_primary: "主來源缺這一分鐘，等主來源補發或確認券商無報價",
    unconfirmed: "暫時無法確認這一分鐘券商是否無報價，等來源補發",
  };

  function gapReasonView(status) {
    if (status.state !== "gap" || !status.gap_reason) return null;
    const text = GAP_REASONS[status.gap_reason] || "等候來源補發";
    return h("div.small.warn.shadow-gap-reason", null, text,
      status.gap_reason === "waiting_backup" && status.gap_wait_until
        ? `；備援來源若仍無回報，約 ${FX.fmtTime(status.gap_wait_until)} 起改憑主來源略過` : "");
  }

  function sourceEvidence(projection, readFailed) {
    if (readFailed) return "來源狀態讀取失敗";
    if (!projection) return "來源狀態未知";
    if (!Object.hasOwn(projection, "last_source") || !Object.hasOwn(projection, "last_qualified_m1_at")) return "來源狀態未知";
    const hasSource = Boolean(projection.last_source), hasTime = Boolean(projection.last_qualified_m1_at);
    if (hasSource && hasTime) return FX.joinText([projection.last_source, FX.fmtTime(projection.last_qualified_m1_at)]);
    return !hasSource && !hasTime ? "尚無合格來源記錄" : "來源狀態未知";
  }

  function table(headers, rows) {
    return h("div.table-wrap", null, h("table.grid", null,
      h("thead", null, h("tr", null, headers.map((label) => h("th", null, label)))),
      h("tbody", null, rows.map((cells) => h("tr", null, cells.map((value) => h("td", null, value ?? "—")))))));
  }

  function statusView(status, sourceOffline = false, pause = null) {
    if (pause) {   // 影子服務明確暫停此管道：顯示真正原因，與菜單欄、系統頁同一句（控制台計劃 P0-4）
      return h("span", { title: pause.detail || "" }, h("span.badge.warn", null, "等待點差樣本"),
        h("div.small.muted", null, pause.summary),
        pause.estimate_utc ? h("div.small.muted", null, "預計 " + FX.fmtTime(pause.estimate_utc) + " 前後湊齊（行情照常到達時）") : null,
        pause.reason ? h("div.small.muted", null, pause.reason) : null);
    }
    const missing = status.gap || status.stale_since;
    const skipped = status.broker_empty;
    return h("span", null, FX.stateBadge(status.state || "unknown", { label: LABELS[status.state] || FX.stateLabel(status.state) }),
      missing ? h("div.small.muted", null, "首根缺棒 " + FX.fmtTime(missing)) : null,
      gapReasonView(status),
      skipped?.minutes ? h("div.small.muted", { title: skipped.last ? "最近一段 " + FX.fmtTime(skipped.last.start) + " 起 " + skipped.last.minutes + " 分鐘" : null },
        `券商無報價，已略過 ${skipped.minutes} 分鐘`,
        skipped.primary_only_minutes ? `（其中 ${skipped.primary_only_minutes} 分鐘因備援來源停止回報，僅憑主來源確認）` : "") : null,
      skipped?.late_count ? h("div.small.neg", null, `略過後又收到 ${skipped.late_count} 根（已採用序列不改寫）`) : null,
      status.network_outage_misses?.count ? h("div.small.warn", {
        title: status.network_outage_misses.last ? "最近一筆 " + FX.fmtTime(status.network_outage_misses.last.signal_time)
          + "（" + ({ long: "做多", short: "做空" }[status.network_outage_misses.last.direction] || "方向未記") + "）" : null },
        `斷網錯過 ${status.network_outage_misses.count} 筆（收盤時斷網，未開倉、未掛單，事後不補）`) : null,
      sourceOffline ? h("div.small.warn", null, "來源長期離線，持倉狀態凍結；停在 ", FX.fmtTime(status.as_of, "sec"), "（", FX.tzLabel(), "）") : null,
      status.error ? h("div.small.neg", null, FX.reasonLabel ? FX.reasonLabel(status.error, status.error) : status.error) : null);
  }

  function summary(rows) {
    if (!rows.length) return h("div.empty", null, h("b", null, "尚未建立影子管道"),
      h("div", null, "自動加入影子前，策略須通過第二輪保留段驗證。手動研究可在策略詳情選擇行情來源。"),
      h("a.btn", { href: "#/strategies" }, "前往策略庫"));
    return table(["管道", "策略", "品種／週期", "配置來源", "目前有效路由", "最後合格來源", "上次賬本記錄狀態", "賬本時間", "已平倉", "模擬權益"],
      rows.map(({ config, status, projection, projectionReadError, auto, newer_version, offnetwork, pause }) => [
        h("span", null, h("a.shadow-pipeline-link", { href: "#/shadow/" + encodeURIComponent(config.id), title: config.id }, config.id),
          auto ? h("span.badge", { title: "通過篩選後由系統自動加入" }, "自動") : null),
        h("span", { title: projection?.strategy_title || config.strategy_title || config.name || config.strategy },
          (projection?.strategy_title || config.strategy_title || config.name || config.strategy) + " v" + config.version,
        newer_version ? h("div.small.muted", null, `舊版本（目前凍結 v${newer_version}）`) : null), FX.joinText([config.symbol, config.timeframe]),
        config.source + (config.simulated ? "（模擬）" : ""), routeView(projection),
        sourceEvidence(projection, projectionReadError),
        h("span", null, h("span.small.muted", null, "上次賬本記錄 · "), statusView(status, offnetwork, pause)), FX.fmtTime(status.as_of),
        status.execution?.n_closed ?? 0, FX.num(status.execution?.equity ?? config.initial_balance, 2),
      ]));
  }

  function routeView(projection) {
    if (!projection) return h("span.small.muted.shadow-active-route", null, "路由狀態未知");
    const route = projection.failover;
    if (!route) return h("span.small.muted.shadow-active-route", null, FX.joinText(["單一來源", "目前來源", projection.current_source || "未知"]));
    const state = route.state || "unknown";
    const label = FX.shadowRouteLabel(state);
    return h("span.shadow-active-route", { title: `主 ${route.primary || "未知"}；備 ${route.backup || "未知"}` },
      FX.stateBadge(state, { label }),
      h("span.small.muted", null, FX.joinText(["目前來源", projection.current_source || route.current_source || "未知"])));
  }

  const WORKER_NAMES = { local: "Mac" };

  function autoPanel(auto) {
    if (!auto) return null;
    const caps = Object.entries(auto.workers || {}).map(([id, w]) =>
      `${WORKER_NAMES[id] || id} ${w.count}` + (w.cap == null ? "" : `／${w.cap}`));
    const pending = auto.pending || [];
    const skipped = auto.skipped || [];
    return h("section.panel.shadow-auto-section", null, h("h3", null, "自動加入"),
      h("p", null, h(auto.enabled ? "span.badge" : "span.badge.warn", null, auto.enabled ? "已開啟" : "已關閉"),
        ` 管道 ${auto.total.count} 條（自動加入上限 ${auto.total.cap}）`,
        caps.length ? " · " + FX.joinText(caps) : "",
        auto.last_scan ? h("span.small.muted", null, FX.joinText(["最近掃描", FX.fmtTime(auto.last_scan)])) : null),
      auto.error ? h("p.small.neg", null, "設定有誤：" + auto.error) : null,
      auto.scan_pending ? h("p.small.muted", null, "影子服務將在下一次輪詢時掃描") : null,
      auto.scan_error ? h("p.small.neg", null, "最近一次掃描失敗：" + auto.scan_error) : null,
      pending.length ? table(["策略", "版本", "品種", "等候原因", "開始等候"], pending.map((p) =>
        [p.strategy, p.version ? "v" + p.version : null, p.symbol, p.reason, FX.fmtTime(p.since)]))
        : h("p.small.muted", null, "沒有等候中的策略。"),
      skipped.length ? h("details", { "data-refresh-key": "shadow-auto-skipped" }, h("summary.small.muted", null, `已篩選但未加入 · ${skipped.length}（原因見表）`),
        table(["策略", "版本", "原因"], skipped.map((p) => [p.strategy, p.version ? "v" + p.version : null, p.reason]))) : null,
      h("p.small.muted", null, "只有通過篩選、且凍結版本與指紋都一致的策略才會自動加入；每個策略版本只建一條管道，優先分配到就緒且記憶體有餘量的 Windows 工作站，其次是 Mac；低用量工作站只放一項。都放不下時留在等候，系統不會自動放寬額度。"));
  }

  const gib = (mib) => FX.num((mib || 0) / 1024, 1);
  const BURST_NAMES = { screen: "篩選", optimize: "調優" };

  function stationName(id, workers) {
    if (id === "local") return "Mac";
    const w = workers.find((x) => x.id === id);
    return w ? w.hostname || w.host || w.id : id;
  }

  function usageText(st) {
    if (!st) return null;
    const parts = [`已用 ${gib(st.used_mib)} / ${gib(st.budget_mib)} GiB`];
    if (st.live_free_mib != null) parts.push(`可用 ${gib(st.live_free_mib)} GiB`);
    parts.push(`影子 ${st.shadow}`);
    const count = st.burst_count ?? (st.burst ? 1 : 0);
    if (st.screen_slots != null) parts.push(`篩選 ${st.burst === "screen" ? count : 0}/${st.screen_slots}`);
    if (st.burst && (st.burst !== "screen" || st.screen_slots == null)) {
      parts.push(`${BURST_NAMES[st.burst] || st.burst} ${count}`);
    }
    if (st.light) parts.push("單一運算位置");
    return FX.joinText(parts);
  }

  function rebalanceView(workers) {
    if (!rebalance) return null;
    const close = () => { rebalance = null; rerender?.(); };
    if (rebalance.error || rebalance.done != null) return h("div.rebalance-preview", null,
      rebalance.error ? h("p.small.neg", null, rebalance.error, rebalance.conflict ? " 請刷新工作站狀態並重新預覽。" : "")
        : h("p.small", null, rebalance.done ? `已改派 ${rebalance.done} 條管道。` : "無需改派。"),
      h("button.btn", { onclick: close }, "關閉"));
    const plan = rebalance.plan;
    const msg = h("span.small.muted");
    const apply = h("button.btn.primary", { disabled: !plan.moves.length, onclick: async () => {
      apply.disabled = true;
      inFlight++;
      msg.textContent = "套用中…";
      try {
        const out = await FX.post("/api/shadow/rebalance", { apply: true, plan_id: plan.plan_id,
          assignment_revision: plan.assignment_revision });
        rebalance = { done: out.moves.length };
      } catch (e) {
        rebalance = { error: e.message, conflict: e.status === 409 };
      } finally {
        inFlight--;
        rerender?.();
      }
    } }, "確認套用");
    const name = (id) => stationName(id, workers);
    return h("div.rebalance-preview", null,
      plan.moves.length ? table(["管道", "原工作站", "改派到", "原因"],
        plan.moves.map((m) => [m.pipeline, name(m.from), name(m.to), m.reason]))
        : h("p.small.muted", null, "目前的指派已經合適，無需改派。"),
      plan.unplaced?.length ? h("p.small.neg", null, "沒有工作站能容納：" +
        plan.unplaced.map((u) => `${u.pipeline}（${u.reason}）`).join("、")) : null,
      plan.note ? h("p.small.muted", null, plan.note) : null,
      h("div.small.muted", null, "套用後各執行位置："),
      h("ul.small", null, plan.stations.map((st) => h("li", null,
        `${name(st.id)}：${usageText(st)}` + (st.before !== st.shadow ? `（原 ${st.before} 條）` : "") +
        (st.usable ? "" : " · 目前不接收新管道")))),
      h("div.toolbar", null, apply, h("button.btn", { onclick: close }, "取消"), msg));
  }

  function workerPanel(payload, rows) {
    const workers = payload?.workers || [];
    const counts = payload.assignments || {};
    const labels = { offline: "離線", ssh_online: "SSH 已連線", ready: "就緒", incompatible: "不相容", checking: "檢查中", disabled: "停用" };
    function install(w) {
      const state = w.deployment?.state;
      if (!w.enabled) return null;
      if (state === "installing") return w.client ? "更新中…" : "安裝中";
      if (w.client && !w.update_available && w.state !== "incompatible") {
        return h("span.small.muted", null, state === "installed" ? "已更新到 Mac 目前的版本"
          : state === "failed" ? "上次更新失敗：" + (w.deployment.error || "") : "已安裝桌面客戶端 · 版本與 Mac 一致");
      }
      if (!w.client && !payload.deploy_supported) return null;
      const msg = h("span.small.muted", null, state === "failed"
        ? (w.client ? "上次更新失敗：" + (w.deployment.error || "") : "上次安裝失敗") : null);
      const button = h("button.btn", { "data-focus-key": "deploy:" + w.id, onclick: async () => {
        if (!window.confirm(w.client ? `把 ${w.id} 的工作程式原地更新到 Mac 目前的版本？約需一到兩分鐘；失敗會自動還原。`
          : `透過 SSH ${w.state === "ready" ? "更新" : "安裝"} ${w.id} 的影子工作程式？`)) return;
        button.disabled = true;
        inFlight++;
        try {
          await FX.post("/api/shadow/deploy", { worker: w.id });
          msg.textContent = w.client ? "已開始更新" : "已開始安裝";
        } catch (err) {
          msg.textContent = err.message;
        } finally {
          button.disabled = false;
          inFlight--;
        }
      } }, w.client ? "遠程更新" : w.state === "ready" ? "更新工作程式" : "安裝工作程式");
      return h("span", null, button, msg);
    }
    function statusClass(state) {
      if (state === "ready") return "ok";
      if (["offline", "incompatible"].includes(state)) return "fault";
      if (["ssh_online", "checking"].includes(state)) return "run";
      return "";
    }
    const pool = Object.fromEntries((payload.pool || []).map((st) => [st.id, st]));
    const mac = pool.local;
    const auto = h("button.btn", { "data-focus-key": "rebalance", onclick: async () => {
      auto.disabled = true;
      inFlight++;
      try {
        rebalance = { plan: await FX.post("/api/shadow/rebalance", { apply: false }) };
      } catch (e) {
        rebalance = { error: e.message, conflict: e.status === 409 };
      } finally {
        inFlight--;
        rerender?.();
      }
    } }, "自動委派");
    return h("div.worker-panel-stack", null,
      h("section.panel.worker-panel", null, h("h3", null, "工作站"),
      workers.length ? h("div.worker-grid", null, workers.map((w) => {
        const assigned = rows.filter(({ config }) => counts[config.id] === w.id);
        const stateLabel = labels[w.state] || w.state || "未知";
        const deploy = install(w);
        return h("article.worker-card", { class: "worker-card " + statusClass(w.state) },
          h("div.worker-card-head", null,
            h("span.worker-monitor", { "aria-hidden": "true" }, h("span", null)),
            h("div.worker-identity", null, h("strong", null, w.hostname || w.host || w.id),
              h("div.small.muted", null, FX.joinText([w.id, w.host && w.host !== w.hostname ? w.host : null])),
              w.client?.accepting === false ? h("div.small.muted", null, "暫停接收研究任務") : null,
              w.resource_profile === "light" || w.resource_profile === "limited" ? h("div.small.muted", null, (w.resource_limits
                ? `單項 CPU ≤${w.resource_limits.cpu_percent}% · 單項記憶體 ≤${w.resource_limits.memory_mib} MiB · `
                : "有資源上限 · ") + (w.resource_profile === "light" ? "單任務" : "影子與研究可並行")) : null),
            h("span.worker-state", null, h("span.dot." + statusClass(w.state), { "aria-hidden": "true" }),
              FX.stateBadge(w.state, { label: stateLabel }))),
          h("div.worker-meta", null, h("span", null, "最近檢查"), h("time", null, FX.fmtTime(w.last_checked))),
          pool[w.id] ? h("div.small.muted.worker-usage", null, usageText(pool[w.id])) : null,
          h("div.worker-assignments", null, h("div.small.muted", null, "指派管道 · " + assigned.length),
            assigned.length ? h("div.worker-links", null, assigned.map(({ config, status }) => {
              const fallback = status.executor === "mac";
              return h("span.worker-pipeline", null, h("a", { href: "#/shadow/" + encodeURIComponent(config.id) }, config.id),
                fallback ? h("span.small.muted", null, "Mac 回退") : null);
            })) : h("span.small.muted", null, "無")),
          deploy ? h("div.worker-deploy", null, deploy) : null);
      })) : h("p.muted", null, "尚未設定 Windows 工作站。"),
      h("p.small.muted", null, "由 Mac 管理的管道在工作站離線時可回到 Mac 計算。已由工作站獨立運行的管道仍由原站負責，恢復連線後 Mac 會補取記錄。"),
      h("div.toolbar", null, FX.connectivityLink("測試全部連線"))),
      h("section.panel.worker-assignment", null, h("h3", null, "管道指派"),
      h("div.toolbar", null, auto, mac ? h("span.small.muted", null, "Mac " + usageText(mac)) : null),
      h("p.small.muted", null, "自動委派會根據記憶體預算和可用空間安排計算，優先保留現有指派。先預覽，確認後才生效。變更計算指派不會搬移工作站獨立運行的影子帳本。"),
      payload.pool_error ? h("p.small.neg", null, "算力設定有誤，暫用預設值：" + payload.pool_error) : null,
      rebalanceView(workers),
      Array.isArray(rows) && rows.length ?
      table(["管道", "期望工作站", "實際執行器", "工作站狀態", "檢查時間", "操作"], rows.map(({config,status}) => {
        const assigned = payload.assignments?.[config.id] || "";
        const select = h("select", { "aria-label": config.id + " 工作站", "data-focus-key": "assign:" + config.id, "data-original": assigned },
          h("option", { value: "" }, "Mac（預設）"), workers.map((w) => h("option", { value: w.id, disabled: !w.enabled },
            FX.joinText([w.hostname || w.host || w.id, labels[w.state] || w.state || "未知"]))));
        select.value = assigned;
        const msg = h("span.small.muted");
        // 只有選了與目前指派不同的工作站才能按「套用」，免得誤按
        const button = h("button.btn", { "data-focus-key": "apply:" + config.id, disabled: true, title: "先在左邊選一個不同的工作站",
          onclick: async () => {
            const worker = select.value || null;
            const expected = select.dataset.original || null;
            button.disabled = select.disabled = true;
            inFlight++;
            msg.textContent = "儲存中…";
            try {
              const saved = await FX.post("/api/shadow/assign", { pipeline: config.id, worker, expected_worker: expected });
              select.dataset.original = saved.worker || "";
              msg.textContent = "已儲存";
            } catch (e) {
              msg.textContent = e.message;
              button.disabled = e.status === 409;
            } finally {
              select.disabled = false;
              inFlight--;
            }
          } }, "套用");
        select.addEventListener("change", () => { button.disabled = select.value === (select.dataset.original || ""); msg.textContent = button.disabled ? "" : "未儲存"; });
        const w = workers.find((x) => x.id === assigned);
        const executor = status.executor === "mac" ? "Mac" : status.executor
          ? (workers.find((worker) => worker.id === status.executor)?.hostname || "Windows 工作站") : "—";
        return [config.id, select, executor,
          w ? labels[w.state] || w.state || "未知" : "Mac（預設）", FX.fmtTime(w?.last_checked), h("span", null, button, msg)];
      })) : h("p.muted", null, "建立影子管道後可設定工作站。")));
  }

  function detail(data) {
    const { config, status } = data;
    const state = status.execution;
    const position = state?.position;
    const order = state?.order;
    const pending = state?.pending;
    const trades = data.trades.slice().reverse().map((trade) =>
      [trade.trade_id, FX.fmtTime(trade.entry_time), FX.fmtTime(trade.exit_time), FX.dirText(trade.direction),
        FX.price(trade.entry_price, config.spec.digits), FX.price(trade.exit_price, config.spec.digits),
        FX.num(trade.pnl_usd, 2), FX.reasonText(trade.exit_reason)]);
    return h("div", null, h("p", null,
      `${data.projection?.strategy_title || config.strategy_title || config.name || config.strategy} v${config.version} · ${config.symbol} ${config.timeframe} · ${config.source}`,
      config.simulated ? "（模擬行情）" : "",
      config.source_run ? h("a.btn", { href: "#/run/" + encodeURIComponent(config.source_run) + "?tab=shadow" }, "查看來源回測") : null),
    h("section.panel", null, h("h3", null, "行情來源狀態"),
      data.projection ? h("p", { class: "shadow-active-route" }, "有效路由：", routeView(data.projection)) : null,
      h("p.shadow-last-source.small.muted", null, "最後合格來源：", sourceEvidence(data.projection, data.projectionReadError))),
    FX.marketFeed?.(data.marketFeed), FX.shadowSourceHistory?.(data.source_evidence),
    statusView(status, Boolean(data.source_offline), data.pause),
    table(["啟用時間", "處理至", "M1 根數", "補發根數", "暖機根數", "模擬餘額", "模擬權益"],
      [[FX.fmtTime(config.start), FX.fmtTime(status.as_of), status.m1_bars ?? 0, status.backfilled ?? 0,
        status.warmup_bars ?? 0, FX.num(state?.balance ?? config.initial_balance, 2),
        FX.num(state?.equity ?? config.initial_balance, 2)]]),
    h("h3", null, "持倉與指令"),
    table(["持倉", "手數", "入場價", "止損", "止盈", "掛單", "待處理指令"],
      [[position ? FX.dirText(position.direction) : "空倉", position?.lots, FX.price(position?.entry_price, config.spec.digits),
        FX.price(position?.stop, config.spec.digits), FX.price(position?.target, config.spec.digits),
        order ? `${FX.ORDER_KIND[order.kind]} ${FX.price(order.price, config.spec.digits)}` : null,
        pending ? FX.KIND[pending.kind] : null]]),
    h("h3", null, "最近平倉"),
    trades.length ? table(["編號", "入場", "平倉", "方向", "入場價", "平倉價", "盈虧（USD）", "原因"], trades)
      : h("p.muted", null, "尚無平倉成交"),
    h("p.small.muted", null, `完整賬本：python -m fx shadow status ${config.id}`),
    h("p.small.muted", null, `逐筆對照：python -m fx shadow compare ${config.id}`));
  }

  FX.views.shadow = function (main, name) {
    const pageTitle = name || (FX.pageLabel ? FX.pageLabel("shadow") : "影子運行");
    FX.setTitle(pageTitle, name ? (FX.pageLabel ? FX.pageLabel("shadow") : "影子運行") : null);
    const box = h("div.shadow-page", null, FX.loading());
    const projectionHost = h("div.projection-slot.shadow-projection");
    const back = name ? h("a.btn", { href: "#/shadow" }, "返回管道列表") : null;
    main.append(h("div.page-head.shadow-page-head", null, h("div", null, h("h2", null, name || (FX.pageLabel ? FX.pageLabel("shadow") : "影子運行")),
      name ? null : h("div.sub", null, "每條影子管道都有獨立模擬帳本，不會向券商下單。只有通過第二輪保留段驗證的策略才會自動加入。可在此改派工作站、部署或重平衡管道。")), back));
    if (!name) {
      main.append(projectionHost, h("section#shadow-overlap", { "aria-label": "影子共同時段比較" }));
      window.loadShadowOverlap?.();
      window.mountShadowPlacement?.(main);
    }
    main.append(box);
    let timer, active = true, busy = false, again = false;
    let lastAuto = null;
    async function refresh() {
      if (busy) { again = true; return; }
      busy = true;
      try {
        const data = await FX.get("/api/shadow" + (name ? "/" + encodeURIComponent(name) : ""));
        if (active) {
          if (!name) {
            const canRender = () => active && inFlight === 0;
            const [workers, auto, projectionResult] = await Promise.all([FX.get("/api/shadow/workers").catch(() => null),
              FX.get("/api/shadow/_auto").then((value) => ({ value })).catch((error) => ({ error })),
              FX.get("/api/projection/shadow").then((value) => ({ value })).catch((error) => ({ error }))]);
            if (canRender()) {
              const projection = projectionResult.value;
              const projectionReadError = projectionResult.error || projection?.panels?.shadow?.error;
              const shadowProjection = projection?.panels?.shadow;
              const openedProjectionKeys = new Set(Array.from(projectionHost.querySelectorAll("details[open][data-projection-key]") || [])
                .map((node) => node.getAttribute("data-projection-key")));
              FX.clear(projectionHost);
              if (shadowProjection) projectionHost.appendChild(FX.projectionPanel(FX.pageLabel ? FX.pageLabel("shadow") : "影子作業狀態", shadowProjection, "#/shadow"));
              Array.from(projectionHost.querySelectorAll("details[data-projection-key]") || []).forEach((node) => {
                if (openedProjectionKeys.has(node.getAttribute("data-projection-key"))) node.open = true;
              });
              const routes = Object.fromEntries((shadowProjection?.pipelines || []).map((row) => [row.id, row]));
              const projectionErrors = new Map((shadowProjection?.errors || []).filter((item) => item.id).map((item) => [item.id, item.reason_code]));
              const discoveryError = (shadowProjection?.errors || []).some((item) =>
                item.reason_code === "SHADOW_JOURNAL_DISCOVERY_ERROR");
              const rows = data.map((row) => {
                const id = row.config?.id, projected = routes[id];
                const rowError = Boolean(projectionReadError || projectionErrors.has(id) || (!projected && discoveryError));
                return { ...row, projection: projected, projectionReadError: rowError };
              });
              const homeOffline = rows.some((row) => row.offnetwork);
              const focused = box.querySelector("[data-focus-key]:focus")?.getAttribute("data-focus-key");
              const dirtySelections = [...box.querySelectorAll("select[data-focus-key]")]
                .filter((select) => select.value !== select.getAttribute("data-original"))
                .map((select) => [select.getAttribute("data-focus-key"), select.value]);
              if (!auto.error) lastAuto = auto.value ? { value: auto.value, stamp: Date.now() / 1000 } : null;
              const autoError = auto.error ? h("div") : null;
              if (autoError) FX.sourceFailure(autoError, lastAuto?.stamp, "自動加入狀態", auto.error);
              FX.refreshDetails(box, h("div", null,
                FX.marketFeed?.(projection?.market_feed),
                homeOffline ? h("section.panel", { style: { marginBottom: "16px", borderColor: "var(--warn)" } },
                  h("b", null, "Mac 目前不在家裡網路"),
                  h("p.small", { style: { margin: "6px 0 0" } }, "Demo 行情或家裡工作站暫不可達；下方逐管道列出有效路由與最近合格來源。")) : null,
                projectionReadError ? h("p.small.neg", { role: "status" }, "來源狀態讀取失敗；管道摘要仍可查看。") : null,
                autoError, autoPanel(lastAuto?.value), workers ? workerPanel(workers, rows) : null,
                h("section.panel.shadow-status-section", null, h("h3", null, "策略運行狀態"),
                  h("p.small.muted", null, "以下列出已建立影子管道的處理狀態、有效路由、最後合格來源與模擬賬本摘要。"), summary(rows)), workers ? null
              : h("p.small.neg", null, "工作站狀態暫時無法取得；管道狀態仍會更新。")));
              for (const [key, value] of dirtySelections) {
                const select = [...box.querySelectorAll("select[data-focus-key]")].find((item) => item.getAttribute("data-focus-key") === key);
                if (select && [...select.options].some((option) => option.value === value)) select.value = value;
              }
              if (focused) box.querySelector(`[data-focus-key="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
            }
          } else {
            const projectionResult = await FX.get("/api/projection/shadow").then((value) => ({ value })).catch((error) => ({ error }));
            if (active) {
              const projection = (projectionResult.value?.panels?.shadow?.pipelines || []).find((row) => row.id === data.config?.id);
              const shadowProjection = projectionResult.value?.panels?.shadow;
              const projectionErrors = shadowProjection?.errors || [];
              const projectionReadError = Boolean(projectionResult.error || shadowProjection?.error ||
                projectionErrors.some((item) => item.id === data.config?.id) ||
                (!projection && projectionErrors.some((item) => item.reason_code === "SHADOW_JOURNAL_DISCOVERY_ERROR")));
              const feeds = projectionResult.value?.market_feed;
              const marketFeed = feeds && { ...feeds, routes: feeds.routes.filter((r) => r.symbol === data.config?.symbol) };
              FX.refreshDetails(box, detail({ ...data, projection, projectionReadError, marketFeed }));
            }
          }
        }
      } catch (e) {
        if (active) {
          if (!name && lastAuto) {
            const fault = h("div");
            FX.sourceFailure(fault, lastAuto.stamp, "影子管道狀態", e);
            FX.refreshDetails(box, fault, autoPanel(lastAuto.value));
          } else FX.fill(box, FX.errorBox(e.message));
        }
      } finally {
        busy = false;
        if (active && again) { again = false; refresh(); }
        else if (active) timer = setTimeout(refresh, 5000);
      }
    }
    rerender = () => { if (active) { clearTimeout(timer); refresh(); } };
    refresh();
    return { destroy() { active = false; clearTimeout(timer); rerender = null; rebalance = null; } };
  };
})();
