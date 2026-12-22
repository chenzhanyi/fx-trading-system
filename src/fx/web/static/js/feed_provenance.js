(function () {
  "use strict";
  const FX = window.FX, h = FX.h;

  const status = { primary: ["ok", "主來源供應"], backup: ["warn", "備援接手"], closed: ["idle", "休市"],
    conflict: ["warn", "同一分鐘的來源記錄不同"], stale: ["warn", "尚無近期採用記錄"], unknown: ["idle", "來源待確認"] };
  const evidence = { published: "總台發布", shadow: "影子採用" };
  const reasons = { other_account: "工作站回報的券商伺服器與原來源不同",
    unverified_device: "舊行情只記錄伺服器，無法確認來自哪台工作站", broker_disconnected: "工作站回報券商斷線",
    heartbeat_timeout: "主來源連線逾時，接收端未收到心跳", receiver_stopped: "接收端未運行",
    primary_not_selected: "該分鐘由備援供應，主來源已有行情", unconfirmed: "目前資料不足以確認原因" };

  FX.feedTakenOver = function (report, source, symbols) {
    const routes = (report?.routes || []).filter((row) => row.primary === source);
    return routes.length > 0 && routes.every((row) => row.state === "backup") &&
      (symbols || []).every((s) => s.session_status === "closed" || routes.some((r) => r.symbol === s.symbol));
  };

  const srcName = (id) => (id ? (FX.sourceLabel ? FX.sourceLabel(id) : id) : id);

  FX.marketFeed = function (report) {
    if (!report) return null;
    return h("section.panel.market-feed-status", { "aria-label": "行情供應狀態" }, h("h3", null, "行情供應狀態"),
      ...(report.routes || []).map((row) => {
        const [tone, label] = status[row.state] || status.unknown;
        return h("div.datarow", null, h("div.sym", null, h("b", null, row.symbol), " ", h("span.badge." + tone, null, label)),
          h("div", null, h("div", null, "主來源 ", srcName(row.primary), " · 目前實際來源 ", row.current_source ? srcName(row.current_source) : "待確認"),
            row.stopped_at ? h("div.small", null, "主來源停供起點 ", FX.timeNode(row.stopped_at), row.primary_last_bar_at
              ? "（最後一根主來源行情收盤）" : "（首根已知備援行情）") :
              row.state === "backup" && row.reason !== "primary_not_selected" ? h("div.small", null, "主來源停供起點待確認") : null,
            row.takeover_at ? h("div.small", null, "備援接手起點 ", FX.timeNode(row.takeover_at)) : null,
            row.reason ? h("div.small", null, reasons[row.reason] || reasons.unconfirmed,
              row.account_source ? "（" + row.account_source + "）" : "") : null,
            ...(row.differing_sources || []).map((obs) => h("div.small", null, evidence[obs.basis], " ",
              obs.pipeline ? obs.pipeline + " · " : "", obs.source ? srcName(obs.source) : "未記錄來源")),
            row.last_bar_at ? h("div.small.muted", null, "最後採用 ", row.last_source ? srcName(row.last_source) : "未記錄來源", " · ",
              FX.timeNode(row.last_bar_at), "（", FX.tzLabel(), "） · ", (row.basis || []).map((k) => evidence[k]).join("、")) : null));
      }),
      report.routes?.length ? null : h("p.small.muted", null, "尚無可核對的行情來源。"),
      report.partial ? h("p.small.warn", null, "部分行情來源記錄暫時讀不到。") : null);
  };

  FX.shadowSourceHistory = function (row) {
    if (!row) return null;
    const heading = h("h3", null, "影子採用的行情來源");
    if (!row.available || !row.total_minutes) return h("section.panel", null, heading, h("p.small.muted", null,
      row.available ? "加入後尚無已採用的分鐘線。" : "目前無法核對行情來源記錄。"));
    const periods = row.backup_intervals || [];
    return h("section.panel.shadow-source-history", null, heading,
      h("p.small", null, "自加入起已採用 ", row.total_minutes, " 根 M1。各來源占比以這些分鐘線計算。"),
      h("ul.small", null, ...row.sources.map((s) => h("li", null, s.source ? srcName(s.source) : "未記錄來源", " · ",
        FX.num(s.share * 100, 1), "%（", s.minutes, " 根）"))),
      periods.length ? h("details", { "data-refresh-key": "shadow-source-periods" },
        h("summary", null, "備援接手時段（", periods.length, " 段）"),
        h("p.small.muted", null, "結束時間不含在內。時間顯示為 ", FX.tzLabel(), "。"),
        h("ul.small", null, ...periods.map((r) => h("li", null, FX.timeNode(r.start), " 至 ",
          FX.timeNode(r.end_exclusive), " · ", srcName(r.source), " · ", r.minutes, " 分鐘"))))
        : h("p.small.muted", null, "沒有備援接手時段。"));
  };
})();
