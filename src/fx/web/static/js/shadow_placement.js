(function () {
  "use strict";
  const { h } = FX;
  const time = (t) => Number.isFinite(t) ? FX.fmtTime(t) : "未回報";
  const num = (n, unit = "") => Number.isFinite(n) ? n.toLocaleString(undefined, { maximumFractionDigits: 1 }) + unit : "未量得";
  const role = (r) => ({ formal: "委派計算", edge: "正式推進", parallel: "比對副本" }[r] || r);

  function station(s) {
    return h("details", { "data-refresh-key": "load-" + s.host },
      h("summary", null, s.host, s.stale ? " · 量測已過期" : "", " · 處理器近期高位 ", num(s.cpu_p95, "%")),
      h("p.small", null, "量測時間 ", time(s.measured_at), "　最後聯絡 ", time(s.last_contact), "　最近併帳 ", time(s.last_merge)),
      h("p", null, "可用記憶體 ", num(s.available_mib, " MiB"), "／實體 ", num(s.total_mib, " MiB"),
        "　已預留 ", num(s.reserved_mib, " MiB"), "　研究使用 ", s.research, "／", s.research_slots ?? "—", " 席"),
      h("p.small", null, "開市期間控制連線累積中斷 ", num(s.outage_s, " 秒")),
      h("ul", null, s.volumes.map((v) => h("li", null, "磁碟 ", v.id, "　可用 ", num(v.free_mib, " MiB"), "／", num(v.total_mib, " MiB")))),
      h("p.small", null, "行情品種　", [...new Set(s.quotes.map((q) => q.symbol + "（" + q.source + "）"))].join("、") || "未回報"),
      h("p.small", null, "目前占用　", s.roles.map((r) => r.pipeline + "（" + role(r.role) + "）").join("、") || "尚無"),
      s.reservations.length ? h("p.small", null, "已預留　", s.reservations.map((r) => r.pipeline + "（" + num(r.cost_mib, " MiB") + "）").join("、")) : null);
  }

  function candidate(c) {
    return h("details", { "data-refresh-key": "placement-" + c.pipeline },
      h("summary", null, c.strategy, " v", c.version, " · ", [c.symbol, c.timeframe].filter(Boolean).join("／"),
        " · ", c.current ? "維持 " + c.current : c.recommended ? "建議 " + c.recommended : "等待"),
      h("p.small", null, "行情 ", c.source || "未設定", "　第二輪 ",
        c.second_round === true ? "通過" : c.second_round === false ? "未通過" : "未核實",
        "　正式推進 ", c.current || "待加入", "　計算位置 ", c.compute || "待分派", "　比對副本 ", c.parallel || "無"),
      c.reasons.length ? h("p", null, c.reasons.join("。")) : null,
      c.ranked.length ? h("p.small", null, "候選順序　", c.ranked.join("、")) : null,
      h("ul", null, c.stations.map((s) => h("li", null, s.host, "　",
        s.reasons.length ? s.reasons.join("。") : "符合建議條件",
        h("div.small.muted", null, "行情缺口 ", num(s.gap_minutes, " 分鐘"), "　控制連線最長中斷 ", num(s.longest_s, " 秒"),
          "　加入前／後可用記憶體 ", num(s.available_mib), "／", num(s.physical_after_mib, " MiB"),
          "　加入後靜態餘量 ", num(s.static_after_mib, " MiB"), "　新增處理器估值 ", num(s.cpu_peak, " 個百分點"),
          "　同型管道可再容納 ", num(s.additional, " 條"), "　最小餘量 ", num(Number.isFinite(s.minimum_margin) ? s.minimum_margin * 100 : null, "%")),
        ...s.volumes.map((v) => h("div.small.muted", null, "磁碟 ", v.id, "　加入後餘量 ", num(v.after_mib, " MiB"),
          "　預估可撐 ", num(v.hours, " 小時")))))),
      h("p.small.muted", null, "下一次檢查 ", time(c.next_check)));
  }

  window.mountShadowPlacement = function (main) {
    const panel = h("section.panel", { "aria-label": "工作站負載與影子分派預覽" });
    main.appendChild(panel);
    async function refresh() {
      if (!panel.isConnected) return;
      try {
        const data = await FX.get("/api/diag/shadow-placement", { token: true });
        if (!panel.isConnected) return;
        FX.refreshDetails(panel, h("h3", null, "工作站負載與影子分派預覽"),
          h("p.small.muted", null, data.suggested_values + "。預覽不占用資源。預算版本 ", data.budget_revision, "　報告 ", time(data.at)),
          data.message ? h("p", null, data.message) : null, ...data.stations.map(station),
          data.pipelines.length ? h("h4", null, "管道建議與排除原因") : h("p.small", null, "尚無待評估管道"),
          ...data.pipelines.map(candidate),
          data.operations?.length ? h("details", { "data-refresh-key": "placement-receipts" },
            h("summary", null, "最近交接與退役核對"),
            ...data.operations.map((op) => h("p.small", null, op.pipeline + "　" + op.host + "　",
              ({ prepared: "已記下交接意圖", uploading: "準備副本", arming: "就緒回應待核實",
                seeded: "已移交", aborted: "已確認未啟動", stopping: "等待停推、尾筆與併帳",
                archiving: "已驗尾筆，等待封存", retired: "已核實封存" }[op.step] || "待核實"),
              op.receipt?.seq ? "　已核對回報序號 " + op.receipt.seq : ""))) : null);
      } catch (e) {
        if (panel.isConnected) FX.fill(panel, h("h3", null, "工作站負載與影子分派預覽"), FX.errorBox("暫時無法讀取負載與分派預覽"));
      }
      if (panel.isConnected) setTimeout(refresh, 30000);
    }
    refresh();
  };
})();
