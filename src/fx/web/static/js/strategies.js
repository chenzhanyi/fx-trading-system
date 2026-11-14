/* 策略庫：所有策略一張表（可排序、按生命週期過濾），點進去看規則單、參數、凍結歷史、校驗、篩選、抽查、回測。只讀。
   規則單和抽查報告是不可信內容：一律經 FX.md（只產生文本節點）渲染。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const fmtInt = (n) => FX.num(n, 0);

  function lifeBadge(r) {
    const lv = { passed: "ok", eliminated: "idle", frozen: "run", unfrozen: "", sheet_only: "idle", mismatch: "fault", load_error: "fault", builtin: "idle" }[r.lifecycle];
    return h("span.badge" + (lv ? "." + lv : ""), { title: r.load_error || "" },
      h("span.seg-key", { style: { background: `var(${FX.LIFECYCLE_COLOR[r.lifecycle]})`, margin: 0 } }), r.lifecycle_label);
  }
  function freezeBadge(f) {
    const cls = f.status === "frozen" ? (f.deps_changed && f.deps_changed.length ? ".warn" : ".ok") : f.status === "mismatch" ? ".fault" : ".idle";
    return h("span.badge" + cls, { title: f.label }, f.status === "frozen" ? `v${f.version}` + (f.deps_changed && f.deps_changed.length ? " ⚠" : "")
      : f.status === "mismatch" ? `≠ v${f.version}` : f.status === "builtin" ? "內置" : "未凍結");
  }
  function lintCell(l) {
    if (!l) return h("span.muted", null, "—");
    if (l.crashed) return h("span.badge.fault", { title: l.crashed }, "檢查出錯");
    if (!l.ok) return h("span.badge.fault", { title: `${l.n_errors} 個錯誤` }, `${l.n_errors} 錯`);
    return h("span.badge" + (l.freezable ? ".ok" : ""), { title: l.freezable ? "格式檢查通過；凍結前仍須完成實現校驗、抽查等條件" : "格式檢查通過；目前不可凍結：" + (l.reasons || []).join("、") },
      l.freezable ? "通過" : "通過·不可凍結", l.n_warnings ? h("span.muted", null, ` ${l.n_warnings}提醒`) : null);
  }
  function verifyCell(v) {
    if (!v) return h("span.muted", null, "沒跑過");
    return h("span.nowrap", { title: (v.current ? "與當前文件一致" : "是改動之前的校驗") + (v.time ? "；" + FX.fmtTime(v.time) : "") },
      h("span." + (v.passed ? "pos" : "neg"), null, v.passed ? "通過" : "不通過"), " ", h("span.mono", null, fmtInt(v.n_trades) + "筆"),
      v.passed && v.current && v.n_trades === 0 ? h("span.badge", { style: { marginLeft: "4px" }, title: "校驗通過；此區間沒有觸發成交，不代表執行失敗；沒有成交樣本時，成交行為的抽查覆蓋有限" }, "待優化 · 0 筆成交") : null,
      v.current ? null : h("span.badge.warn", { style: { marginLeft: "4px" } }, "舊"));
  }
  function screenCell(s) {
    if (s.state === "none") return h("span.muted", null, "未篩選");
    const stale = s.state === "stale" ? h("span.badge.warn", { title: `記錄是 v${s.version} 的，策略已改過` }, "舊") : null;
    return h("span.nowrap", null, s.passed ? h("span.pos", null, "全過") : h("span", null, `停在門 ${s.stopped_at}`), " ", stale);
  }
  function genCell(g) {
    if (!g) return h("span.muted", null, "—");
    const lv = g.state === "running" ? ".run" : ["awaiting_ruling", "freezable", "impl_blocked", "review_mismatch", "engine_gap"].includes(g.state) ? ".warn"
      : g.state === "frozen" ? ".ok" : "";
    return h("span.badge" + lv, { title: g.label }, g.label);
  }

  FX.views.strategies = function (main, q) {
    FX.setTitle("策略庫");
    let filter = (q && q.get("lifecycle")) || "";
    const bar = h("div.filters");
    const box = h("div", null, FX.loading());
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "策略庫"),
      h("div.sub", null, "查看策略版本、格式檢查與實現校驗狀態；凍結策略詳情可建立調優批次。修改策略規則或代碼請到策略生成。"))), bar, box);
    let data = null;
    function render() {
      const counts = Object.fromEntries(data.lifecycle.map((x) => [x.key, x.n]));
      FX.clear(bar).append(h("div.seg-btns", { role: "group", "aria-label": "按生命週期過濾" },
        h("button" + (filter ? "" : ".on"), { onclick: () => setF("") }, "全部", h("span.n", null, data.strategies.length)),
        data.lifecycle.filter((x) => x.n).map((x) => h("button" + (filter === x.key ? ".on" : ""), { onclick: () => setF(x.key) }, x.label, h("span.n", null, x.n)))));
      FX.clear(box);
      const rows = data.strategies.filter((r) => !filter || r.lifecycle === filter);
      if (!data.strategies.length) { box.appendChild(FX.empty("還沒有策略", "在「策略生成」頁導入思路說明，或照 README 手動建 strategies/<代號>/。")); return; }
      if (!rows.length) { box.appendChild(FX.empty("這一類沒有策略", counts[filter] === 0 ? "換一個過濾條件。" : "")); return; }
      box.appendChild(FX.sortableTable([
        { key: "code", label: "策略", fmt: (v, r) => h("div", { style: { maxWidth: "260px" } }, h("b.mono", null, v),
          h("div.small.muted.clip", { title: r.name || "" }, r.name || "—")) },
        { key: "symbol", label: "品種／週期", get: (r) => (r.symbol || "") + (r.timeframe || ""), fmt: (_, r) => h("span.mono.nowrap", null, r.symbol ? `${r.symbol} ${r.timeframe || ""}` : "—") },
        { key: "lifecycle", label: "現在", get: (r) => FX.LIFECYCLE_ORDER.indexOf(r.lifecycle), fmt: (_, r) => lifeBadge(r) },
        { key: "freeze", label: "凍結", get: (r) => r.freeze.status + (r.freeze.version || ""), fmt: (_, r) => freezeBadge(r.freeze) },
        { key: "lint", label: "格式檢查", get: (r) => (r.lint ? (r.lint.ok ? 0 : 1) : 2), fmt: (_, r) => lintCell(r.lint), optional: true },
        { key: "verify", label: "校驗", get: (r) => (r.verify ? r.verify.time : null), fmt: (_, r) => verifyCell(r.verify), optional: true },
        { key: "screen", label: "篩選", get: (r) => (r.screen.passed ? 9 : r.screen.stopped_at || 0), fmt: (_, r) => screenCell(r.screen) },
        { key: "gen", label: "生成流程", get: (r) => (r.gen ? r.gen.label : null), fmt: (_, r) => genCell(r.gen), optional: true },
        { key: "last_run", label: "最近回測", get: (r) => (r.last_run ? FX.toSec(r.last_run.ran_at) : null),
          fmt: (_, r) => r.last_run ? h("span.small.nowrap", { title: r.last_run.run_id }, FX.ago(r.last_run.ran_at), h("span.muted", null, `（共 ${r.n_runs}）`)) : h("span.muted", null, "—") },
      ], rows, { sortKey: "code", onRow: (r) => FX.go("#/strategies/" + encodeURIComponent(r.code)) }));
      box.appendChild(h("p.small.muted", null, "生命週期：只有規則單 → 有實現未凍結 → 已凍結未篩選 → 篩選通過／停在某道門。「與凍結版本不一致」是凍結後文件被改過，要升版本重新校驗、凍結。"));
    }
    function setF(k) {
      filter = k;
      try { history.replaceState(null, "", "#/strategies" + (k ? "?lifecycle=" + k : "")); } catch (e) { /* 忽略 */ }
      render();
    }
    FX.load(box, "/api/strategies", (d) => { data = d; render(); });
    const onTz = () => data && render();
    document.addEventListener("fx-tz", onTz);
    return { destroy() { document.removeEventListener("fx-tz", onTz); } };
  };
  FX.LIFECYCLE_ORDER = ["sheet_only", "load_error", "mismatch", "unfrozen", "frozen", "passed", "eliminated", "builtin"];

  const sha = (s) => (s ? h("span.mono.small", { title: s }, s.slice(0, 10) + "…") : "—");
  const section = (title, ...kids) => h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, title), ...kids);

  FX.views.strategy = function (main, code) {
    FX.setTitle(code, "策略庫");
    const head = h("div.page-head", null, h("div", null, h("h2", null, code), h("div.sub", null, "")),
      h("div.toolbar", null, h("a.btn", { href: "#/strategies" }, "返回策略庫")));
    const box = h("div");
    let optimize = null;
    main.append(head, box);
    FX.load(box, "/api/strategies/" + encodeURIComponent(code), (d) => {
      FX.setTitle(d.name ? `${d.code} · ${d.name}` : d.code, "策略庫");
      FX.clear(head.firstChild.lastChild).append(d.name || "（規則單沒寫名稱）");
      const tb = head.lastChild;
      FX.fill(tb,
        d.screen.state !== "none" ? h("a.btn", { href: "#/screen/" + encodeURIComponent(d.code) }, "篩選明細") : null,
        d.gen ? h("a.btn", { href: "#/gen/" + encodeURIComponent(d.code) }, "生成流程") : null,
        h("a.btn", { href: "#/runs?strategy=" + encodeURIComponent(d.code) }, "它的回測"),
        h("a.btn", { href: "#/strategies" }, "返回策略庫"));

      // 警示
      if (d.load_error) box.appendChild(FX.errorBox("加載失敗，暫時不能回測：" + d.load_error));
      if (d.freeze.status === "mismatch") box.appendChild(h("div.warn", null, `規則單或 strategy.py 在凍結 v${d.freeze.version} 之後改過。改動須升版本：版本號加一、狀態改回草稿，重新校驗、凍結。`));
      if (d.freeze.deps_changed && d.freeze.deps_changed.length) box.appendChild(h("div.warn", null, "凍結之後系統代碼改過（" + d.freeze.deps_changed.join("、") + "）：跑一次 verify 確認成交不變。"));

      box.appendChild(h("div.cards", { style: { marginBottom: "16px" } },
        card("現在", lifeBadge(d)), card("品種／週期", `${d.symbol || "—"} ${d.timeframe || ""}`),
        card("規則單版本", d.version ? "v" + d.version : "—"), card("凍結", freezeBadge(d.freeze), d.freeze.label),
        card("格式檢查", lintCell(d.lint)), card("最近校驗", verifyCell(d.verify)),
        card("篩選", screenCell(d.screen)), card("生成流程", genCell(d.gen))));

      if (d.sheet) box.appendChild(h("details.panel", { style: { marginBottom: "16px" } },
        h("summary", { style: { cursor: "pointer" } }, h("span.plate", { style: { display: "inline-flex", margin: 0 } }, "規則單（點開預覽）")),
        h("div", { style: { marginTop: "10px" } }, FX.md(d.sheet))));
      else if (!d.builtin) box.appendChild(section("規則單", h("p.muted", null, "還沒有規則單。")));

      if (d.params.length) box.appendChild(section("參數表", FX.sortableTable([
        { key: "name", label: "參數", fmt: (v) => h("code", null, v) },
        { key: "default", label: "默認值", fmt: (v) => h("span.mono", null, v) },
        { key: "range", label: "允許範圍", fmt: (v) => h("span.mono", null, v) },
        { key: "meaning", label: "含義" },
        { key: "source", label: "出處", optional: true },
      ], d.params, { tableClass: "small" })));
      if (d.freeze && d.freeze.status === "frozen" && !(d.freeze.deps_changed || []).length && !d.load_error && typeof FX.optimizePanel === "function") {
        optimize = FX.optimizePanel(d.code, d.params);
        box.appendChild(optimize);
      }

      if (d.lint_detail && ((d.lint_detail.errors || []).length || (d.lint_detail.warnings || []).length)) {
        const l = d.lint_detail;
        const issues = section("格式檢查的問題",
          (l.errors || []).length ? h("ul.neg", null, l.errors.map((e) => h("li", null, (e.where ? e.where + "：" : "") + e.message))) : null,
          (l.warnings || []).length ? h("details", null, h("summary.small.muted", null, `提醒 ${l.warnings.length} 條`),
            h("ul.small", null, l.warnings.map((e) => h("li", null, (e.where ? e.where + "：" : "") + e.message)))) : null);
        if (d.gen) issues.appendChild(repairControl(d));
        box.appendChild(issues);
      } else if (d.gen && d.has_sheet) {
        box.appendChild(repairControl(d));
      }

      const grid = h("div.grid-2", { style: { marginBottom: "16px" } });
      grid.appendChild(h("section.panel", null, h("div.plate", null, "凍結歷史"), d.freeze_history.length ? FX.sortableTable([
        { key: "version", label: "版本", fmt: (v) => h("b.mono", null, "v" + v) },
        { key: "frozen_at", label: "凍結於", get: (r) => FX.toSec(r.frozen_at), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)) },
        { key: "sheet_sha256", label: "規則單指紋", fmt: sha, optional: true },
        { key: "code_sha256", label: "實現指紋", fmt: sha, optional: true },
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
      box.appendChild(grid);

      const sr = d.screen_record;
      if (sr) box.appendChild(section("篩選記錄摘要",
        h("div.toolbar", null, sr.passed ? h("span.badge.ok", null, "五道門全過") : h("span.badge.idle", null, `停在門 ${sr.stopped_at}`),
          h("span.muted.small", null, `v${sr.version} · ${FX.fmtTime(sr.screened_at)}`), d.screen.state === "stale" ? h("span.badge.warn", null, "策略已改過，需要重新篩選") : null,
          h("span.grow"), h("a", { href: "#/screen/" + encodeURIComponent(d.code) }, "看每道門的數字")),
        h("div.toolbar", { style: { marginTop: "10px" } }, sr.gates.map((g) => h("span.badge" + ({ pass: ".ok", fail: ".fault" }[g.status] || ".idle"), null,
          `門 ${g.id} ` + ({ pass: "通過", fail: "不通過", unchecked: "未查" }[g.status] || g.status))))));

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
      box.appendChild(section(`抽查報告 · ${d.samples.length}`, sbox));

      box.appendChild(section(`回測 · ${d.runs.length}`, d.runs.length ? FX.sortableTable([
        { key: "ran_at", label: "運行於", get: (r) => FX.toSec(r.ran_at), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v)) },
        { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
        { key: "start", label: "區間", get: (r) => FX.toSec(r.start), fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)), optional: true },
        { key: "segment", label: "段", get: (r) => r.segment && r.segment.label, fmt: (_, r) => FX.segBadge(r.segment, r.holdout) },
        { key: "freeze", label: "凍結", get: (r) => (r.freeze ? r.freeze.status : ""), fmt: (_, r) => FX.freezeBadge(r.freeze), optional: true },
        { key: "n_trades", label: "筆數", num: true, fmt: fmtInt },
      ], d.runs, { sortKey: "ran_at", asc: false, rowClass: (r) => (r.holdout ? "row-holdout " : ""), onRow: (r) => FX.go("#/run/" + encodeURIComponent(r.run_id)) })
        : h("p.muted", null, "還沒有這個策略的回測。")));

      box.appendChild(section("在終端機運行", h("div.cmds", null, d.commands.map((c) => h("div", null, h("code", null, ".venv/bin/" + c.cmd), h("span", null, c.what)))),
        h("p.small.muted", null, "這些命令都在項目根目錄運行。平台不觸發篩選和凍結。")));
    });
    return { destroy() { if (optimize && optimize.destroy) optimize.destroy(); } };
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
        const state = await FX.get(path);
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
          save.disabled = saving || tooLarge || (frozen ? !draftCheck.checked : next === text);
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
          saving = true; picker.disabled = true; area.disabled = true; save.disabled = true;
          status.className = "small"; status.textContent = "正在保存並重新檢查…";
          try {
            const submittedDraft = frozen && draftCheck.checked;
            const result = await FX.post(path, { revision: state.revision, file: currentFile, text: area.value, ...(submittedDraft ? { draft: true } : {}) });
            state.revision = result.revision || state.revision;
            const lintOk = !!(result.lint && result.lint.ok);
            if (lintOk) {
              status.className = "small pos";
              const next = { verify: "平台重新校驗", impl: "寫實現" }[result.next_step];
              status.textContent = `已保存，格式檢查通過${next ? "，已排入" + next : ""}。正在更新策略詳情…`;
              const detail = "#/strategies/" + encodeURIComponent(d.code);
              setTimeout(() => { if (location.hash === detail) FX.go(detail); }, 250);
            } else {
              text = area.value;
              state.files[currentFile] = text;
              status.className = "small neg";
              status.textContent = `已保存；格式檢查仍有 ${result.lint && result.lint.n_errors !== undefined ? result.lint.n_errors : "一些"} 個問題。可直接在此繼續修改，差異會以剛保存的內容為基準。`;
              if (submittedDraft) {
                const fresh = await FX.get(path);
                state.files = fresh.files; state.revision = fresh.revision; state.frozen_version = fresh.frozen_version;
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
            status.className = "small neg"; status.textContent = "保存失敗：" + err.message + "。你的修改仍保留在編輯框中。";
            saving = false; picker.disabled = false; area.disabled = false; setPreview();
          }
        });
        FX.fill(panel, h("div.toolbar", null, h("label", null, "文件　", picker), h("span.grow"), save),
          protectedNote, draftOptIn, h("p.small.muted", null, "修正內容會在保存前顯示差異；遇到版本衝突時可保留編輯後重試。"), area,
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
