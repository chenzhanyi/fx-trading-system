/* 系統頁：版本與代碼（只讀本地 git）、服務信息、設置一覽（隱去像憑據的值）、保留段與驗證段使用記錄、引擎統一行為。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const section = (title, ...kids) => h("section.panel", { style: { marginBottom: "16px" } }, h("div.plate", null, title), ...kids);
  const kv = (pairs) => h("dl.kv", null, pairs.filter(Boolean).flatMap(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
  const SEG = { tune: "調參段", validate: "驗證段", holdout: "保留段" };

  function valueText(v) {
    if (v === null || v === undefined) return h("span.muted", null, "（空）");
    if (typeof v === "boolean") return h("span.mono", null, v ? "是" : "否");
    if (typeof v === "number") return h("span.mono", null, String(v));
    if (Array.isArray(v) && v.every((x) => x === null || typeof x !== "object")) return h("span.mono", null, "[" + v.map((x) => (x === null ? "空" : String(x))).join(", ") + "]");
    if (typeof v === "string") return h("span.mono", null, v);
    return null;
  }
  function tree(obj, depth) {
    return h("dl.kv", { style: depth ? { marginLeft: "4px", paddingLeft: "10px", borderLeft: "1px solid var(--line)" } : null },
      Object.entries(obj).flatMap(([k, v]) => {
        const simple = valueText(v);
        if (simple) return [h("dt.mono", null, k), h("dd", null, simple)];
        if (Array.isArray(v)) return [h("dt.mono", null, k), h("dd", null, v.map((x, i) => typeof x === "object" && x ? tree(x, depth + 1) : h("div", null, valueText(x))))];
        return [h("dt.mono", null, k), h("dd", null, tree(v, depth + 1))];
      }));
  }

  function usageTable(u, cols) {
    if (!u.exists) return h("p.muted", null, `${u.file} 不存在。`);
    if (!u.rows.length) return h("p.muted", null, `${u.file}：從未動用。`);
    return FX.sortableTable(cols, u.rows.map((r, i) => ({ i: i + 1, ...r })), { sortKey: "i", asc: false, tableClass: "small" });
  }

  FX.views.system = function (main) {
    FX.setTitle("系統");
    const box = h("div");
    main.append(h("div.page-head", null, h("div", null, h("h2", null, "系統"),
      h("div.sub", null, "查看本機代碼版本、平台服務、設置與使用記錄；設置值僅供檢視。"))), box);
    FX.load(box, "/api/system", (s) => {
      const g = s.git, sv = s.service, st = s.settings || {};
      const gitBody = !g.available ? h("p.muted", null, "讀不到 git 信息（不是 git 倉庫或找不到 git）。") : h("div", null, kv([
        ["當前提交", h("span", null, h("b.mono", null, g.short), "　", g.subject)],
        ["提交時間", h("span.mono", null, FX.fmtTime(g.time, "sec"))],
        ["分支", h("span.mono", null, g.branch || "—")],
        ["與遠端", g.upstream ? (g.ahead || g.behind ? h("span", null, h("span.badge.warn", null, `領先 ${g.ahead}、落後 ${g.behind}`), h("span.muted.small", null, `　對比本地記錄的 ${g.upstream}（上次 fetch 時的狀態，沒有聯網查）`))
          : h("span", null, h("span.badge.ok", null, "一致"), h("span.muted.small", null, `　${g.upstream}（上次 fetch 時的狀態）`))) : h("span.muted", null, "沒有設上游")],
        ["未提交改動", g.dirty ? h("span", null, h("span.badge.warn", null, `${g.n_changed} 個文件`)) : h("span.badge.ok", null, "沒有")],
      ]), g.dirty ? h("details", { style: { marginTop: "8px" } }, h("summary.small.muted", { style: { cursor: "pointer" } }, "改動的文件"),
        h("ul.small.mono", { style: { margin: "6px 0 0", paddingLeft: "18px" } }, g.changed.map((c) => h("li", null, `${c.code} ${c.path}`))),
        g.n_changed > g.changed.length ? h("p.small.muted", null, `……只列前 ${g.changed.length} 個`) : null,
        h("p.small.muted", null, "策略生成流程每一步會自己提交 strategies/<代號>/；運行中的任務的文件出現在這裡是正常的。")) : null);

      const cl = sv.claude || {};
      const svc = kv([
        ["啟動時間", h("span.mono", null, FX.fmtTime(sv.started_at, "sec") + "（" + FX.ago(sv.started_at) + "）")],
        ["監聽地址", h("span.mono", null, sv.address || "—")],
        ["Python", h("span.mono", { title: sv.python_path }, sv.python)],
        ["系統", h("span.mono", null, sv.platform)],
        ["Claude Code", cl.found ? h("span.mono", { title: cl.path }, cl.version) : h("span", null, h("span.badge.fault", null, "找不到"), h("span.muted.small", null, `　設置裡是 ${cl.configured || "claude"}`))],
        ["沙盒", sv.sandbox ? h("span.badge.ok", null, "可用（macOS sandbox-exec）") : h("span", null, h("span.badge.fault", null, "不可用"), h("span.muted.small", null, "　策略生成會拒絕運行"))],
        ["進程號", h("span.mono", null, String(sv.pid))],
      ]);

      const segs = st.segments || {}, sc = st.screen || {}, gen = s.gen_effective || st.gen || {};
      const key = h("div.grid-2", null,
        h("div", null, h("h4", { style: { marginTop: 0 } }, "數據三段"), kv(Object.entries(segs).map(([k, [a, b]]) => [SEG[k] || k, h("span.mono", null, `${a} 至 ${b || "今"}`)]))),
        h("div", null, h("h4", { style: { marginTop: 0 } }, "篩選門檻"), kv([
          ["門 1 筆數至少", h("span.mono", null, String(sc.min_trades_tune ?? "—"))],
          ["門 3 成本檔", h("span", null, (sc.cost_stress || []).map((x) => x.name).join("；") || "—")],
          ["門 4 鄰域比例", h("span.mono", null, String(sc.neighbor_min_positive_ratio ?? "—"))],
          ["相關性上限", h("span.mono", null, String(sc.max_correlation ?? "—"))],
          ["固定手數", h("span.mono", null, String(sc.lots ?? "—"))],
        ])),
        h("div", null, h("h4", null, "策略生成"), kv([
          ["工具", gen.provider === "codex" ? "Codex CLI" : "Claude Code CLI"],
          ["模型／力度", h("span.mono", null, `${gen.model || "CLI 預設"} / ${gen.effort || "—"}`)],
          ["同時運行", h("span.mono", null, String(gen.max_parallel ?? "—") + " 條")],
          ["每步時限", h("span.mono", null, String(gen.timeout_minutes ?? "—") + " 分鐘")],
          ["校驗區間", h("span.mono", null, `${(st.gen || {}).verify_start || "—"} 至 ${(st.gen || {}).verify_end || "—"}`)],
        ])),
        h("div", null, h("h4", null, "回測默認"), kv([
          ["初始資金", h("span.mono", null, String((st.backtest || {}).initial_balance ?? "—"))],
          ["成本", h("span", null, FX.COST[(st.backtest || {}).cost_model] || "—")],
          ["倉位", h("span", null, FX.SIZING[(st.backtest || {}).sizing] || "—")],
          ["缺口門檻", h("span.mono", null, String((st.quality || {}).gap_minutes ?? "—") + " 分鐘")],
        ])));

      const u = s.usage;
      box.append(
        h("div.grid-2", { style: { marginBottom: "16px" } }, h("section.panel", null, h("div.plate", null, "版本與代碼"), gitBody), h("section.panel", null, h("div.plate", null, "平台服務"), svc)),
        section("設置一覽", h("p.small.muted", { style: { marginTop: 0 } }, `來自 ${s.settings_file}；名字像密鑰、令牌、密碼的值已隱去，.env 不讀。`), key,
          h("details", { style: { marginTop: "12px" } }, h("summary.small", { style: { cursor: "pointer" } }, "全部設置"), h("div", { style: { marginTop: "8px", overflowX: "auto" } }, tree(st, 0)))),
        section(`保留段使用記錄 · ${u.holdout.count}`, h("p.small.muted", { style: { marginTop: 0 } }, "每次顯式動用保留段（命令行 --holdout）追加一行。保留段到最後才用一次。"),
          h("div.table-wrap", null, usageTable(u.holdout, [
            { key: "i", label: "#", num: true }, { key: "time", label: "時間", get: (r) => FX.toSec(r.time), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v, "sec")) },
            { key: "strategy", label: "策略" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期" },
            { key: "start", label: "區間", fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)) }]))),
        section(`驗證段使用記錄 · ${u.validation.count}`, h("p.small.muted", { style: { marginTop: 0 } }, "篩選每動用一次驗證段（門 5）追加一行。"),
          h("div.table-wrap", null, usageTable(u.validation, [
            { key: "i", label: "#", num: true }, { key: "time", label: "時間", get: (r) => FX.toSec(r.time), fmt: (v) => h("span.mono.nowrap", null, FX.fmtTime(v, "sec")) },
            { key: "strategy", label: "策略" }, { key: "version", label: "版本" }, { key: "symbol", label: "品種" }, { key: "timeframe", label: "週期", optional: true },
            { key: "start", label: "區間", fmt: (_, r) => h("span.mono.nowrap", null, FX.rangeText(r.start, r.end)), optional: true },
            { key: "result", label: "結果" }]))),
        section("引擎統一行為", h("p.small.muted", { style: { marginTop: 0 } }, "所有策略都一樣、規則單不用重寫的成交規則（來自規則單模板）。"),
          s.engine_rules ? FX.md(s.engine_rules) : h("p.muted", null, "讀不到規則單模板。")),
      );
    });
    return null;
  };
})();
