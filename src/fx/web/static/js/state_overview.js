/* 系統頁的工作站唯讀摘要。展開工作站會顯示各項回報的依據。 */
(function () {
  "use strict";
  const { h, fill } = window.FX;
  const states = { normal: ["正常", "ok"], lagging: ["落後", "warn"], error: ["異常", "fault"] };
  const panels = new WeakMap();

  function badge(status) {
    const [label, style] = states[status] || states.error;
    return h("span.badge." + style, null, label);
  }

  function station(row, expanded) {
    const name = row.id === "local" ? "Mac 本機" : row.id;
    return h("details", { open: expanded, "data-station": row.id },
      h("summary", null, name, "　", badge(row.status), "　", row.reason),
      h("div.operation-grid", null, row.sections.map(section => h("div.card", null,
        h("strong", null, section.label), "　", badge(section.status),
        h("p.small", null, section.reason),
        h("dl.kv", null, section.details.map(([label, value]) => [
          h("dt", null, label), h("dd", null, value)
        ]))
      )))
    );
  }

  window.loadStateOverview = async function () {
    const root = document.getElementById("state-overview");
    if (!root) return;
    let panel = panels.get(root);
    if (!panel) {
      const refresh = h("button.btn.ghost", { type: "button", onclick: () => window.loadStateOverview() }, "重新整理");
      const note = h("div.small.muted", { role: "status" });
      const body = h("div");
      fill(root, h("div.panel", null,
        h("div.operation-head", null, h("h2", null, "工作站狀態總覽"), refresh), note, body));
      panel = { refresh, note, body, busy: false, seen: false };
      panels.set(root, panel);
    }
    if (panel.busy) return;
    panel.busy = true;
    panel.refresh.disabled = true;
    panel.note.textContent = "讀取工作站回報中…";
    try {
      const result = await window.FX.get("/api/diag/state", { token: true });
      if (document.getElementById("state-overview") !== root) return;
      const open = new Set(Array.from(panel.body.querySelectorAll("details[open]"), node => node.dataset.station));
      fill(panel.body, ...result.workstations.map(row => station(row, open.has(row.id))));
      panel.note.textContent = [
        "檢查時間 " + result.checked_at + "（UTC）", result.discovery_note
      ].filter(Boolean).join(" · ");
      panel.seen = true;
    } catch {
      panel.note.textContent = panel.seen ? "未能更新，以下保留上次讀取的回報。" : "無法取得工作站回報，請重新整理。";
    } finally {
      panel.busy = false;
      panel.refresh.disabled = false;
    }
  };
})();
