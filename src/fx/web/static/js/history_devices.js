/* 歷史數據的設備列表。行情連線與研究行情核對各自取證，具體傳輸交給研究服務。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const deviceName = (id) => FX.workstationLabel(id) || id;
  const states = {
    normal: ["ok", "正常"], error: ["fault", "連線異常"], partial: ["warn", "部分異常"],
    dispatch_retry: ["warn", "在線", "派工重連中"], unstable: ["warn", "連線不穩"], reconnecting: ["warn", "正在重連"],
    unauthorized: ["fault", "授權失敗"], mt4_stopped: ["warn", "MT4 未啟動"], receiver_stopped: ["fault", "接收器未回報"],
    link_down: ["fault", "回傳中斷"], waiting_ea: ["idle", "等待行情"], paused: ["idle", "演練暫停"],
    closed: ["idle", "休市"], unknown: ["idle", "待確認"],
  };
  function indicator(state, prefix) {
    const [tone, ...labels] = states[state] || states.unknown;
    return h("span.history-connection", { role: "cell" }, FX.dot(tone), prefix, labels.map((label) => h("b." + tone, null, label)));
  }

  function stationIndicator({ station, feed, interfaces, pull_connected }) {
    if (station === "normal") return indicator(station);
    if (feed === "reconnecting") return indicator("unstable");
    // 回傳通道、接收器或終端任一仍有同機回報即可證實設備在線。對齊資格仍看原派工結果。
    const reporting = pull_connected === true || ["mt4_stopped", "receiver_stopped", "waiting_ea"].includes(feed)
      || interfaces?.some((i) => i.reason === "online" || i.reason === "broker_down");
    if (!reporting) return indicator(station);
    return indicator(station === "error" ? "dispatch_retry" : "normal");
  }

  function alignmentDetails(id, view) {
    const { active, stationTone: tone, stationLabel, results, following } = view;
    const label = active ? (active.state === "queued" ? "排隊中" : "對齊中") : tone === "ok" ? "已對齊" : stationLabel;
    const current = active?.symbols?.length === 1 && results.some(({ result }) => result.active) ? active.symbols[0] : "";
    const detailKey = "history-alignment-" + id;
    return h("details.history-alignment", { "data-refresh-key": detailKey },
      h("summary", { "data-focus-key": detailKey, title: "查看" + deviceName(id) + "各品種對齊情況" },
        h("span.history-alignment-caption.muted", null, "研究行情"),
        h("span.history-connection", null, FX.dot(tone), h("b." + tone, null, label),
          current ? h("span.mono.small", null, current) : null)),
      h("div.history-alignment-info", null,
        results.map(({ item, result }) => {
          const when = FX.marketSync.jobTime(result.timeJob);
          return h("div.history-alignment-symbol", null,
            h("strong.mono", null, item.symbol), h("span." + result.tone, null, result.label),
            when && result.timeLabel ? FX.timeNode(when, "min", result.timeLabel + " ") : null);
        }),
        h("p.small.muted", null, following ? "跟隨自動更新品種" : "這台工作站只手動對齊",
          "，只補正式研究行情，不傳保留段。")));
  }

  FX.historyDevices = function () {
    const root = h("div"), sync = FX.marketSync;
    const sending = new Set(), issues = new Map();
    let devices = [], tracking, changing = false, selected, snapshot, failed = false, disposed = false;

    function problem() {
      if (failed || snapshot?.auto_error || snapshot?.config_error) return "對齊狀態待確認";
      if (changing || !snapshot) return "核對中";
      const symbols = snapshot.auto_symbols;
      if (selected.length !== symbols.length || selected.some((s) => !symbols.includes(s))) return "品種清單待確認";
      return null;
    }

    function requestFor(id) {
      if (disposed || !tracking || problem() || devices.find((d) => d.id === id)?.station === "error") return null;
      return sync.subscriptionRequest(snapshot, id);
    }

    async function align(id) {
      if (sending.has(id) || !requestFor(id)) return;
      sending.add(id);
      issues.delete(id);
      render();
      try {
        // 送出前重讀目前訂閱、可用版本與工作站忙碌狀態，避免另一頁剛移除品種或已派工。
        await poll.refresh();
        const request = requestFor(id);
        if (!request) return;
        const response = await sync.submit(request);
        if (!disposed && snapshot) snapshot = sync.withJobs(snapshot, response.jobs);
      } catch (error) {
        issues.set(id, error.status === 409 ? "狀態已變更，請重新核對。" : "未能確認送出，請稍後重試。");
      } finally {
        sending.delete(id);
        if (!disposed) {
          render();
          poll.refresh(true);
        }
      }
    }

    function alignment(id) {
      const pending = problem();
      const allowed = sync.eligible(snapshot).includes(id);
      const reason = pending || (!allowed ? "未啟用研究同步" : !selected.length ? "尚無自動更新品種" : "");
      const view = !reason && sync.station(snapshot, id, { subscribedOnly: true });
      const unavailable = pending && pending !== "核對中";
      if (view?.active) issues.delete(id);
      return h("div.history-alignment-cell", { role: "cell" },
        view ? alignmentDetails(id, view) : h("span.history-connection", null,
          h("span.history-alignment-caption.muted", null, "研究行情"), FX.dot(unavailable ? "warn" : "idle"), h("b", null, reason)),
        allowed ? h("button.btn.history-align", {
          type: "button", "aria-label": deviceName(id) + " 立即對齊", "data-focus-key": "align-" + id,
          title: "核對自動更新品種，只傳缺少或已變更的正式研究行情",
          disabled: sending.has(id) || !requestFor(id), onclick: () => align(id),
        }, sending.has(id) ? "送出中…" : "立即對齊") : null,
        issues.has(id) ? h("span.small.warn", { role: "alert" }, issues.get(id)) : null);
    }

    function render() {
      if (disposed || !tracking) return;
      const rows = new Map(devices.map((d) => [d.id, d]));
      for (const id of sync.eligible(snapshot)) if (!rows.has(id)) rows.set(id, { id });
      for (const id of ["local", "auto"]) rows.delete(id);
      const oanda = tracking.oanda_auth_failed ? "unauthorized" : tracking.oanda;
      FX.refreshDetails(root, h("section.history-links", { role: "table", "aria-label": "設備連線與研究行情對齊" },
        h("div.history-link-head", { role: "row" }, ["設備", "設備連線", "行情接口", "研究行情對齊"].map((title) =>
          h("span", { role: "columnheader" }, title))),
        [...rows.values()].map((device) => h("div.history-device", { role: "row", "data-worker": device.id },
          h("span", { role: "rowheader" }, deviceName(device.id)), stationIndicator(device), indicator(device.feed), alignment(device.id))),
        h("div.history-device", { role: "row" }, h("span", { role: "rowheader" }, "本機主控"),
          indicator("normal"), indicator(oanda, "OANDA"), h("span.history-reference.muted", { role: "cell" }, "對齊基準"))),
      failed || snapshot?.auto_error || snapshot?.config_error ? h("div.history-sync-retry", { role: "status" },
        "暫時無法核對工作站資料。", h("button.history-link", { type: "button", onclick: () => poll.refresh() }, "重新檢查")) : null);
    }

    const poll = FX.visiblePoll(async (signal) => {
      if (!tracking || changing) return;
      try {
        const next = await sync.read({ signal });
        if (signal.aborted || !tracking) return;
        snapshot = next;
        failed = false;
      } catch {
        if (signal.aborted || !tracking) return;
        failed = true;
      }
      render();
      return snapshot?.jobs.some(sync.active) ? 5000 : 15000;
    }, () => { snapshot = null; render(); });

    return { root, update(rows, status, switching) {
      devices = rows || [];
      tracking = status?.symbols ? status : null;
      if (!tracking) {
        snapshot = selected = null;
        FX.clear(root);
        return;
      }
      const next = Object.keys(tracking.symbols).filter((s) =>
        tracking.symbols[s].enabled && tracking.symbols[s].can_update !== false).sort();
      const changed = changing !== switching || !selected || selected.join() !== next.join();
      changing = switching;
      selected = next;
      if (changed) {
        snapshot = null;
        failed = false;
        issues.clear();
        poll.refresh(true);
      }
      render();
    }, destroy() { disposed = true; poll.destroy(); } };
  };
})();
