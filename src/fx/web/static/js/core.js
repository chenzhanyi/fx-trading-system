/* 系統核心頁：把平台的真實狀態畫成一個會呼吸的科幻監視面板（八面體、弧線、波形三種形態）。
   只讀 /api/status 與 /api/operations；面板永遠是深色，不受控制台淺色主題影響。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const THEMES = {
    normal: { color: "#00ff66", dim: "rgba(0,255,102,0.16)", label: "運轉正常", tip: "綠色：所有服務就緒、依賴可用、隊列未暫停" },
    warning: { color: "#ffcc00", dim: "rgba(255,204,0,0.16)", label: "需要留意", tip: "黃色：有依賴連不上、生成隊列暫停、橋接警告或影子巡檢暫停" },
    critical: { color: "#ff2244", dim: "rgba(255,34,68,0.18)", label: "嚴重異常", tip: "紅色：有服務不在就緒／運行中，或連不上平台" },
  };
  const FORMS = [["octa", "正八面體"], ["arc", "弧度線條"], ["wave", "示波波形"]];
  const BRIDGE = { off: "未啟用", wait: "等待來源", closed: "休市", ok: "正常", warn: "警告" };
  const reduced = () => !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const clamp = (x, a, b) => Math.max(a, Math.min(b, x));

  // 狀態 → 模式、穩定度、運轉強度（純函式，頁面與說明共用）
  function derive(st, ops, unreachable) {
    const out = { mode: "normal", cause: null, stability: 100, load: 0, notes: [], breakdown: [] };
    if (unreachable) {
      out.mode = "critical"; out.cause = "unreachable"; out.stability = 4; out.notes.push("連不上平台");
      out.breakdown.push("連不上平台：穩定度固定 4%");
      return out;
    }
    const svcs = (ops && ops.services) || [], deps = (ops && ops.dependencies) || [];
    const svcOk = svcs.filter((s) => s.state === "ready" || s.state === "running").length;
    const depOk = deps.filter((d) => d.state === "available" || d.state === "ready").length;
    const total = svcs.length + deps.length;
    let stab = total ? (100 * (svcOk + depOk)) / total : 100;
    out.breakdown.push(`服務就緒 ${svcOk}/${svcs.length}、依賴可用 ${depOk}/${deps.length} → 基礎 ${Math.round(stab)}%`);
    const gen = (st && st.gen) || {}, screen = (st && st.screen) || {}, bridge = (st && st.bridge) || {};
    const shadow = svcs.find((s) => s.id === "shadow");
    let warn = false;
    if (svcs.some((s) => s.state !== "ready" && s.state !== "running")) { out.mode = "critical"; out.cause = "service"; }
    if (deps.length - depOk > 0) warn = true;
    if (gen.paused) { warn = true; stab -= 10; out.breakdown.push("生成隊列暫停：−10"); }
    if (bridge.level === "warn") { warn = true; stab -= 10; out.breakdown.push("橋接警告：−10"); }
    if (shadow && shadow.pause_summary) { warn = true; stab -= 10; out.breakdown.push("影子巡檢暫停：−10"); }
    if (out.mode !== "critical" && warn) { out.mode = "warning"; out.cause = "warn"; }
    out.stability = Math.round(clamp(stab, 0, 100));
    const maxp = Math.max(1, gen.max_parallel || 1);
    const tune = (st && st.tune) || {};
    out.load = clamp(((gen.running || 0) / maxp) * 0.6 + clamp((screen.running || 0) / 2, 0, 1) * 0.5 + clamp(tune.running || 0, 0, 1) * 0.4, 0, 1);
    return out;
  }

  // 防抖：預警類信號（含連不上平台）要連續兩次輪詢都出現才切換顯示；
  // 服務不在就緒立即顯示嚴重；好轉（含回到正常）立即生效。
  // hold = { mode: 目前顯示, raw: 上次輪詢的原始模式, streak: 連續次數 }；tick=true 表示這次是輪詢結果。
  const SEV = { normal: 0, warning: 1, critical: 2 };
  const CONFIRM_POLLS = 2;
  function settleMode(hold, d, tick) {
    const prev = hold || { mode: "normal", raw: "normal", streak: 0 };
    const next = { mode: prev.mode, raw: prev.raw, streak: prev.streak };
    if (tick) {
      next.streak = d.mode === prev.raw ? prev.streak + 1 : 1;
      next.raw = d.mode;
    }
    const immediate = SEV[d.mode] <= SEV[prev.mode] || (d.mode === "critical" && d.cause === "service");
    if (immediate || (next.raw === d.mode && next.streak >= CONFIRM_POLLS)) next.mode = d.mode;
    return next;
  }
  // 策略調優遙測條：[比例, 文字]
  function tuneBar(tune) {
    const t = tune || {}, run = t.running || 0, q = t.queued || 0;
    const cur = (t.active || []).find((a) => a.status === "running");
    const part = cur && cur.cases_total ? `（${cur.cases_done || 0}/${cur.cases_total}）` : "";
    return [cur && cur.cases_total ? clamp((cur.cases_done || 0) / cur.cases_total, 0, 1) : (q ? 0.1 : 0), `執行 ${run}・排隊 ${q}${part}`];
  }
  FX.core = { derive, settleMode, buildMessages, tuneBar };

  function buildMessages(st, ops, unreachable) {
    if (unreachable) return ["「連不上平台，正在重試。」"];
    const m = [];
    const gen = (st && st.gen) || {}, screen = (st && st.screen) || {}, bridge = (st && st.bridge) || {};
    ((screen.active) || []).forEach((a) => {
      const prog = a.progress_detail && a.progress_detail.total ? `（${a.progress_detail.completed || 0}/${a.progress_detail.total}）` : "";
      m.push(`「篩選 ${a.name || a.code}：${a.progress || a.message || "運行中"}${prog}」`);
    });
    ((st && st.tune && st.tune.active) || []).forEach((a) => {
      m.push(a.status === "running" && a.cases_total ? `「調優 ${a.name || a.strategy}：${a.cases_done || 0}/${a.cases_total} 組」` : `「調優 ${a.name || a.strategy}：排隊中」`);
    });
    if (gen.running) m.push(`「策略生成運行中：${gen.running} 個並行，排隊 ${gen.queued || 0} 個」`);
    if (gen.paused) m.push(`「生成隊列已暫停${gen.pause_reason ? "：" + gen.pause_reason : ""}」`);
    if (gen.needs_you) m.push(`「有 ${gen.needs_you} 項策略等你處理」`);
    ((ops && ops.services) || []).forEach((s) => {
      if (s.pause_summary) m.push(`「${s.name}：${s.pause_summary}」`);
      if (s.error_summary) m.push(`「${s.name}異常：${s.error_summary}」`);
    });
    if (bridge.level) {
      const src = (bridge.sources || []).map((x) => x.state_label).filter(Boolean);
      m.push(`「MT4 橋接：${BRIDGE[bridge.level] || bridge.level}${src.length ? "，" + src.join("／") : ""}」`);
    }
    if (!m.length) m.push("「一切平穩，核心待命中。」");
    return m;
  }

  FX.views.core = function (main) {
    FX.setTitle("系統核心");
    const S = { st: FX.status, ops: null, unreachable: false, d: derive(FX.status, null, false), msgs: ["「核心啟動中……」"], msgIdx: 0 };
    let hold = null;                   // 防抖後的顯示模式（settleMode）
    let form = "octa", formWhy = "";   // 由狀態自動決定（autoForm），不再手動切換
    // 音效預設開啟；用戶關掉後記住（僅本瀏覽器）
    let sound = (() => { try { return localStorage.getItem("fx.core.sound") !== "0"; } catch (_) { return true; } })();
    let audio = null, audioResume = null, audioClose = null, lastMode = null, dead = false;
    let raf = 0, pollT = 0, msgT = 0, clockT = 0, eqT = 0, wkT = 0, bootT = 0, fsT = 0;

    // ── 結構（沿用參考面板：玻璃面板＋角括號、雷達環、均衡條、字幕框、掃描線） ──
    const corners = () => [h("i.core-cn.tl"), h("i.core-cn.tr")];
    const panel = (cls, ...kids) => h("aside.core-panel" + cls, null, ...corners(), ...kids);
    const plate = (t) => h("div.core-plate", null, `[ ${t} ]`);
    const canvas = h("canvas.core-canvas", { "aria-label": "系統核心三維示意圖", role: "img", });
    const stabEl = h("b.core-big", null, "—"), loadEl = h("b.core-big", null, "—");
    const modeEl = h("span.core-mode", null, "—");
    const statusDot = h("i.core-sdot");
    const statusText = h("span.core-stext", null, "讀取中…");
    const clockEl = h("div.core-clock", null, "");
    const subText = h("span.core-sub-text", null, "");
    const sub = h("p.core-sub", null, subText);
    // 訊息固定一行；放不下時左右來回捲動，捲完一輪才換下一條。
    let subCycleMs = 5000;
    const measureMsg = () => {
      const over = subText.scrollWidth - sub.clientWidth;
      if (!sub.clientWidth || over <= 4) {
        sub.classList.remove("scroll"); subCycleMs = 5000; return;
      }
      const travel = Math.max(2, over / 40);             // 每秒約 40 px
      const total = travel * 2 / 0.7;                      // 去＋回佔 70%，兩端停頓各 15%
      subText.style.setProperty("--core-sub-shift", `-${over}px`);
      subText.style.animationDuration = `${total}s`;
      sub.classList.add("scroll");
      subCycleMs = Math.max(5000, total * 1000);
    };
    const setMsg = (text) => {
      subText.textContent = text || "";
      sub.classList.remove("scroll");                      // 重新從頭捲（量寬度會強制重排，動畫因此重啟）
      measureMsg();
    };
    const subRO = typeof ResizeObserver === "function" ? new ResizeObserver(() => {
      if (dead) return;
      const before = subCycleMs;
      measureMsg();
      if (subCycleMs !== before && msgT) { clearTimeout(msgT); msgT = setTimeout(nextMsg, subCycleMs); }  // 首次掛上或寬度變了，按新長度重排停留
    }) : null;
    if (subRO) subRO.observe(sub);
    const eq = h("div.core-eq", null, ...Array.from({ length: 16 }, () => h("i")));
    const bars = {};
    const barRow = (key, label, tone) => {
      const fill = h("i" + (tone ? "." + tone : "")), val = h("span.core-val", null, "—");
      bars[key] = { fill, val };
      return h("div.core-bar", null, h("div.core-bar-top", null, h("span", null, label), val), h("div.core-track", null, fill));
    };
    const svcBox = h("div.core-svcs");
    const wkBox = h("div.core-wks", null, h("p.core-legend", null, "讀取中…"));
    const WK_NAME = { local: "本機（Mac）", "windows-office": "辦公室工作站", "windows-mt4": "家裡工作站" };
    const gib = (mib) => FX.num(mib / 1024, 1);
    const wkBar = (label, frac, text, tip, tone) => h("div.core-bar", { title: tip },
      h("div.core-bar-top", null, h("span", null, label), h("span.core-val", null, text)),
      h("div.core-track", null, h("i" + (tone ? "." + tone : ""), { style: { width: Math.round(clamp(frac, 0, 1) * 100) + "%" } })));
    // 工作站：記憶體用量取探測的即時可用值（本機無即時值時只畫預算），算力預算＝影子＋研究佔用 ÷ 可分配額度
    const extra = "/static/core-cockpit/index.html";
    const coreId = "core-extension-inspector";
    let activeDetail = null;
    const closeDetailBtn = h("button.core-fs.core-inspect-close", { type: "button", "aria-label": "關閉延伸面板", onclick: () => closeDetail(true) }, "✕ 關閉");
    const panelTitle = h("h2.core-inspect-title", { id: coreId + "-title" });
    const panelBody = h("div.core-inspect-body");
    const menuSignal = h("div.core-inspect-signal");
    const inspector = h("section.core-inspect", { id: coreId, role: "region", "aria-labelledby": coreId + "-title" },
      h("header.core-inspect-head", null, panelTitle, closeDetailBtn), panelBody);
    inspector.hidden = true;
    const menuBtn = h("button.core-reactor-menu", { type: "button", "aria-label": "開啟核心選單", "aria-controls": coreId, "aria-expanded": "false",
      title: "核心選單", onclick: () => openDetail("menu", "") });
    menuBtn.dataset.inspectKey = "menu:";
    const findTrigger = key => [...root.querySelectorAll("[data-inspect-key]")].find(el => el.dataset.inspectKey === key);
    function syncTrigger() {
      const key = activeDetail && activeDetail.kind + ":" + activeDetail.id;
      root.querySelectorAll("[data-inspect-key]").forEach(el => el.setAttribute("aria-expanded", String(el.dataset.inspectKey === key)));
    }
    function restoreRowFocus(before) {
      if (before) findTrigger(before)?.focus({ preventScroll: true });
    }
    function measureDock() {
      if (!activeDetail) return;
      const area = grid.getBoundingClientRect(), face = stage.getBoundingClientRect(), bottom = statusStrip.getBoundingClientRect();
      const wide = window.matchMedia("(min-width: 1100px)").matches;
      // Keep the original stage in the grid. Move only the instrument into the exposed workspace.
      const contentX = Math.max(0, center.getBoundingClientRect().left - area.left);
      const top = wide ? 0 : face.top - area.top + Math.min(36, face.height * 0.075);
      const gap = wide ? 16 : 8, scale = .30, size = Math.min(face.width, face.height) * scale;
      const targetX = (wide ? area.right : face.right) - size / 2 - gap;
      const targetY = bottom.top - size / 2 - gap;
      const props = {
        "--dock-x": targetX - (face.left + face.width / 2),
        "--dock-y": targetY - (face.top + face.height / 2),
        "--core-content-x": contentX,
        "--core-content-y": top,
        "--core-content-width": area.width - contentX,
        "--core-content-h": Math.max(100, targetY - size / 2 - area.top - top - gap),
      };
      Object.entries(props).forEach(([k,v]) => grid.style.setProperty(k, Math.round(v) + "px"));
    }
    function openDetail(kind, id) {
      if (activeDetail?.kind === kind && activeDetail.id === id) { closeDetail(true); return; }
      activeDetail = { kind, id };
      root.dataset.coreDock = "right";
      inspector.hidden = false;
      measureDock();
      syncTrigger();
      renderDetail();
      closeDetailBtn.focus({ preventScroll: true });
      if (window.matchMedia("(max-width: 760px)").matches) {
        inspector.scrollIntoView({ block: "nearest", behavior: reduced() ? "auto" : "smooth" });
      }
    }
    function closeDetail(restore) {
      if (!activeDetail) return false;
      const key = activeDetail.kind + ":" + activeDetail.id;
      activeDetail = null;
      delete root.dataset.coreDock;
      inspector.hidden = true;
      syncTrigger();
      if (restore) (findTrigger(key) || menuBtn).focus({ preventScroll: true });
      return true;
    }
    const menuLink = (url, name) => h("a.core-inspect-link", { href: url }, name + " ↗");
    const detailList = rows => h("dl.core-inspect-data", null,
      ...rows.flatMap(([name, result]) => [h("dt", null, name), h("dd", null, result ?? "未回報")]));
    const atText = at => at ? FX.fmtTime(at / 1000, "sec") + " " + FX.tzLabel() : "尚未取得";
    const serviceStates = { ready: "就緒", running: "運行中", stopped: "已停止", error: "異常", off: "未啟用" };
    const serviceLabel = s => Object.hasOwn(serviceStates, s) ? serviceStates[s] : s || "未知";
    function renderDetail() {
      if (!activeDetail) return;
      const { kind, id } = activeDetail;
      // Keep menu and any focused links in place while telemetry polls.
      if (kind === "menu") {
        const services = S.ops?.services || [];
        const ok = services.filter(s => s.state === "ready" || s.state === "running").length;
        FX.fill(menuSignal, h("div.core-inspect-label", null, "狀態快覽"), detailList([
          ["服務就緒", S.unreachable || !services.length ? "未確認" : ok + " / " + services.length],
          ["MT4 橋接", BRIDGE[S.st?.bridge?.level] || "未回報"],
          ["生成排隊", S.st?.gen?.queued ?? "未回報"]
        ]));
        if (panelBody.dataset.kind === "menu" && panelBody.childElementCount) return;
        panelTitle.textContent = "核心選單";
        panelBody.dataset.kind = "menu";
        FX.fill(panelBody, h("div.core-inspect-menu", null, menuSignal,
          h("nav.core-inspect-actions", { "aria-label": "核心功能" },
            menuLink(extra + "?view=services", "01 / 服務拓撲"),
            menuLink(extra + "?view=events", "02 / 事件紀錄"),
            menuLink(extra + "?view=settings", "03 / 深入設定"),
            menuLink(extra, "04 / 語音與遙測助手"))));
        return;
      }
      const same = panelBody.dataset.kind === kind;
      const link = kind === "worker" ? menuLink(extra + "?view=services", "查看完整拓撲") : menuLink("#/system", "前往原系統管理頁");
      let details;
      if (kind === "worker") {
        const data = S.wk || {}, p = (data.pool || []).find(x => String(x.id) === id), w = (data.workers || []).find(x => String(x.id) === id);
        panelTitle.textContent = WK_NAME[id] || id;
        details = detailList([["資料", S.wkError ? "最新讀取失敗・以下為上次成功資料" : p ? "已讀取" : "沒有回報"],
          ["狀態", p?.usable === false ? "不可用" : id === "local" && p ? "本機" : serviceLabel(w?.state)],
          ["算力", p ? gib(p.used_mib || 0) + " / " + gib(p.budget_mib || 0) + " GiB" : null],
          ["可用記憶體", p?.live_free_mib != null ? gib(p.live_free_mib) + " GiB" : null],
          ["最近成功", atText(S.wkAt)], ["來源", "/api/shadow/workers"]]);
      } else {
        const s = (S.ops?.services || []).find(x => String(x.id) === id);
        panelTitle.textContent = s?.name || id;
        details = detailList([["資料", S.unreachable ? "最新讀取失敗・以下為上次成功資料" : s ? "已讀取" : "沒有回報"],
          ["狀態", serviceLabel(s?.state)], ["診斷", s?.error_summary || s?.pause_summary || s?.detail],
          ["最近成功", atText(S.opsAt)], ["來源", "/api/operations"]]);
      }
      panelBody.dataset.kind = kind;
      if (same && panelBody.firstElementChild?.tagName === "DL") panelBody.firstElementChild.replaceWith(details);
      else FX.fill(panelBody, details, link);
    }

    function renderWorkers(data) {
      if (!data) return;
      const pool = data.pool || [], workers = Object.fromEntries((data.workers || []).map((w) => [w.id, w]));
      const focused = wkBox.contains(document.activeElement) ? document.activeElement.dataset.inspectKey : null;
      FX.clear(wkBox);
      if (!pool.length) { wkBox.appendChild(h("p.core-legend", null, "沒有工作站資料")); return; }
      pool.forEach((p) => {
        const w = workers[p.id] || {};
        const online = p.id === "local" || w.state === "ready";
        const stateTxt = p.id === "local" ? "本機" : w.state === "ready" ? "就緒" : w.state === "checking" ? "探測中" : (w.state || "未知");
        const kids = [h("div.core-wk-head", null, h("i", { class: "core-dot " + (online && p.usable !== false ? "ok" : "bad") }),
          h("b", null, WK_NAME[p.id] || p.id), h("span", null, stateTxt))];
        if (p.live_free_mib !== null && p.live_free_mib !== undefined && p.total_mib) {
          const used = p.total_mib - p.live_free_mib;
          kids.push(wkBar("記憶體", used / p.total_mib, `${gib(used)}／${gib(p.total_mib)} GiB`,
            `即時可用 ${gib(p.live_free_mib)} GiB；安全下限 ${gib(p.free_floor_mib || 0)} GiB`,
            p.live_free_mib < (p.free_floor_mib || 0) ? "hot" : "cyan"));
        }
        const usedB = p.used_mib || 0, budget = p.budget_mib || 0;
        kids.push(wkBar("算力預算", budget ? usedB / budget : 0, `${gib(usedB)}／${gib(budget)} GiB`,
          `影子管道 ${p.shadow || 0} 條（${gib(p.shadow_mib || 0)} GiB）` + (p.burst_mib ? `；研究運算 ${gib(p.burst_mib)} GiB` : "；目前沒有研究運算") +
          `；總記憶體 ${gib(p.total_mib || 0)} GiB，保留 ${gib(p.reserve_mib || 0)} GiB` +
          (w.resource_limits ? `；工作站上限 CPU ${w.resource_limits.cpu_percent}%、單項 ${gib(w.resource_limits.memory_mib)} GiB` : ""), ""));
        kids.push(h("div.core-wk-foot", null, `影子 ${p.shadow || 0}・研究 ${p.burst_mib ? 1 : 0}` +
          (w.resource_limits ? `・CPU 上限 ${w.resource_limits.cpu_percent}%` : "")));
        const trigger = h("button.core-worker-inspect", { type: "button", "aria-label": "查看 " + (WK_NAME[p.id] || p.id),
          "aria-controls": coreId, "aria-expanded": "false", title: "查看工作站詳細狀態",
          onclick: () => openDetail("worker", String(p.id)) });
        trigger.dataset.inspectKey = "worker:" + p.id;
        wkBox.appendChild(h("div.core-wk.core-wk-inspectable", null, ...kids, trigger));
      });
      syncTrigger(); restoreRowFocus(focused);
    }
    const FORM_RULE = { octa: "正八面體：一切正常", arc: "弧度線條：服務滿載（生成並行已滿、工作站算力或記憶體到頂）或不足（有服務／工作站不在就緒、連不上平台）",
      wave: "示波波形：嚴重異常（紅色，優先）；或其他不穩定因素（依賴連不上、隊列暫停、橋接警告、影子巡檢暫停等）" };
    const formBtns = FORMS.map(([k, label]) => h("div.core-btn", { "data-k": k, title: FORM_RULE[k] }, label));
    const formWhyEl = h("p.core-legend.core-formwhy", null, "");
    const paintForms = () => { formBtns.forEach((b) => b.classList.toggle("on", b.dataset.k === form)); formWhyEl.textContent = formWhy; };
    // 形態按板塊狀態自動選：嚴重（紅）→示波波形（優先）；服務滿載或不足→弧度線條；其他不穩定→示波波形；正常→正八面體
    function autoForm(d) {
      const st = S.st || {}, gen = st.gen || {}, svcs = (S.ops && S.ops.services) || [];
      const pool = (S.wk && S.wk.pool) || [], workers = (S.wk && S.wk.workers) || [];
      const short = [], full = [];
      if (d.cause === "unreachable" && d.mode === "critical") short.push("連不上平台");
      svcs.filter((x) => x.state !== "ready" && x.state !== "running").forEach((x) => short.push(x.name + "不在就緒"));
      workers.filter((w) => w.enabled !== false && w.state && w.state !== "ready" && w.state !== "checking").forEach((w) => short.push((w.hostname || w.id) + "離線"));
      pool.filter((x) => x.usable === false).forEach((x) => short.push(x.id + "不可用"));
      if (gen.max_parallel && (gen.running || 0) >= gen.max_parallel) full.push("生成並行已滿");
      pool.forEach((x) => {
        if (x.budget_mib && (x.used_mib || 0) >= x.budget_mib) full.push(x.id + "算力已滿");
        if (x.live_free_mib !== null && x.live_free_mib !== undefined && x.live_free_mib < (x.free_floor_mib || 0)) full.push(x.id + "記憶體不足");
      });
      if (d.mode === "critical") return ["wave", "嚴重異常：" + (short.concat(full)[0] || d.notes[0] || statusText.textContent.replace(/^預警・|^嚴重・/, ""))];
      if (short.length || full.length) return ["arc", "服務" + (short.length ? "不足：" + short.join("、") : "滿載：" + full.join("、"))];
      if (d.mode !== "normal") return ["wave", "不穩定：" + (d.notes[0] || statusText.textContent.replace(/^預警・|^嚴重・/, ""))];
      return ["octa", "一切正常"];
    }
    const ensureAudio = () => {
      if (dead) return null;
      try {
        if (audio && audio.state === "closed") return null;
        if (!audio) {
          const Ctx = window.AudioContext || window.webkitAudioContext;
          if (!Ctx) return null;
          audio = new Ctx();
        }
      } catch (_) { audio = null; }
      return audio;
    };
    const resumeAudioFromGesture = () => {
      const ctx = ensureAudio();
      if (!ctx || dead || ctx.state === "closed") return Promise.resolve(false);
      if (ctx.state === "running") return Promise.resolve(true);
      if (audioResume) return audioResume;
      try {
        audioResume = Promise.resolve(ctx.resume()).then(() => !dead && audio === ctx && ctx.state !== "closed")
          .catch(() => false).finally(() => { audioResume = null; });
      } catch (_) { audioResume = null; return Promise.resolve(false); }
      return audioResume;
    };
    const paintSound = () => { soundBtn.textContent = sound ? "開" : "關"; soundBtn.classList.toggle("off", !sound);
      soundBtn.setAttribute("aria-pressed", sound ? "true" : "false"); };
    const soundBtn = h("button.core-link", { type: "button", "aria-label": "系統音效", "aria-pressed": sound ? "true" : "false", onclick: (event) => {
      if (dead || !event || event.isTrusted !== true) return;
      sound = !sound;
      try { localStorage.setItem("fx.core.sound", sound ? "1" : "0"); } catch (_) { /* 忽略 */ }
      if (!dead && sound) resumeAudioFromGesture().then((ok) => { if (ok && !dead) beep(1200, 0.08); }).catch(() => {});
      paintSound();
    } }, "");
    paintSound();
    // 開機音效使用合成音；AudioContext 只在下方的使用者手勢中建立。
    let bootPlayed = false;
    const bootT0Audio = performance.now();
    function playBoot() {
      if (dead || bootPlayed || !sound || !audio || audio.state !== "running") return;
      bootPlayed = true;
      const t = audio.currentTime + 0.02, out = audio.createGain();
      out.gain.value = 0.9; out.connect(audio.destination);
      const tone = (type, f0, f1, at, dur, vol) => {
        const o = audio.createOscillator(), g = audio.createGain();
        o.type = type; o.frequency.setValueAtTime(f0, t + at); if (f1 !== f0) o.frequency.exponentialRampToValueAtTime(f1, t + at + dur * 0.8);
        g.gain.setValueAtTime(0.0001, t + at); g.gain.exponentialRampToValueAtTime(vol, t + at + 0.015); g.gain.exponentialRampToValueAtTime(0.0001, t + at + dur);
        o.connect(g); g.connect(out); o.start(t + at); o.stop(t + at + dur + 0.02);
      };
      // 與開場動畫對齊：刻度掃出時低頻上掃 → 中心亮點一聲短促「嘀」→ 八面體立起時兩聲上行確認音
      tone("sawtooth", 90, 520, 0, 0.6, 0.018);
      tone("sine", 180, 1100, 0.05, 0.55, 0.03);
      tone("square", 1760, 1760, 0.4, 0.07, 0.02);
      tone("triangle", 880, 880, 0.72, 0.16, 0.05);
      tone("triangle", 1320, 1320, 0.92, 0.32, 0.05);
      tone("sine", 2640, 2640, 0.92, 0.25, 0.012);
    }
    // 直接重新整理時瀏覽器會擋住自動播放：開場 3 秒內第一次點擊或按鍵時補播
    const unlock = (event) => {
      if (!event || event.isTrusted !== true) return;
      document.removeEventListener("click", unlock, true); document.removeEventListener("keydown", unlock, true);
      if (dead || !sound) return;
      resumeAudioFromGesture().then((ok) => {
        if (ok && !dead && performance.now() - bootT0Audio < 3000) playBoot();
      }).catch(() => {});
    };
    document.addEventListener("click", unlock, true); document.addEventListener("keydown", unlock, true);
    function beep(freq, dur) {
      if (dead || !sound || !audio || audio.state !== "running") return;
      try {
        const o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime;
        o.type = "sine"; o.frequency.value = freq; g.gain.setValueAtTime(0.04, t); g.gain.exponentialRampToValueAtTime(0.001, t + dur);
        o.connect(g); g.connect(audio.destination); o.start(t); o.stop(t + dur);
      } catch (_) { /* 忽略 */ }
    }
    const legend = h("p.core-legend", { title: "綠：全部正常；黃：有依賴連不上、隊列暫停、橋接警告或影子暫停；紅：有服務不在就緒／運行中，或連不上平台" },
      "綠＝正常　黃＝需留意　紅＝嚴重異常");
    const shadowVal = h("b", null, "—");
    // 全屏：只讓這個面板全屏。優先用瀏覽器全屏；被拒（例如內嵌視窗）時改為鋪滿整個視窗。Esc 或再按一次退出
    const fsEl = () => document.fullscreenElement || document.webkitFullscreenElement;
    let pseudoFs = false, fsAttempt = 0;
    const cancelFsFallback = () => { fsAttempt++; clearTimeout(fsT); fsT = 0; };
    const exitFs = () => {
      cancelFsFallback();
      try { Promise.resolve((document.exitFullscreen || document.webkitExitFullscreen).call(document)).catch(() => {}); } catch (_) { /* 忽略 */ }
    };
    const paintFs = () => { const on = fsEl() === root || pseudoFs; fsBtn.textContent = on ? "✕ 退出全屏" : "⛶ 全屏"; root.classList.toggle("is-fs", on); root.classList.toggle("pseudo-fs", pseudoFs); };
    const setPseudo = (on) => { pseudoFs = on; paintFs(); };
    const fsBtn = h("button.core-fs", { type: "button", title: "只讓系統核心面板全屏；按 Esc 退出", onclick: () => {
      if (dead) return;
      if (pseudoFs) { cancelFsFallback(); return setPseudo(false); }
      if (fsEl()) return exitFs();
      const r = root.requestFullscreen || root.webkitRequestFullscreen;
      if (!r || !(document.fullscreenEnabled || document.webkitFullscreenEnabled)) return setPseudo(true);
      cancelFsFallback();
      const attempt = fsAttempt;
      const fallback = () => {
        if (dead || attempt !== fsAttempt) return;
        cancelFsFallback();
        if (fsEl() !== root && !pseudoFs) setPseudo(true);
      };
      fsT = setTimeout(fallback, 700);   // 有些內嵌視窗既不允許也不回覆
      try { Promise.resolve(r.call(root)).catch(fallback); } catch (_) { fallback(); }
    } }, "⛶ 全屏");
    const onFs = () => {
      if (dead) return;
      const active = fsEl() === root;
      if (active) { cancelFsFallback(); pseudoFs = false; }
      paintFs();
    };
    const onKey = (e) => {
      if (dead || e.key !== "Escape" || e.defaultPrevented) return;
      if (closeDetail(true)) { e.preventDefault(); return; }
      if (pseudoFs) { cancelFsFallback(); setPseudo(false); }
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("fullscreenchange", onFs); document.addEventListener("webkitfullscreenchange", onFs);
    const ringInner = h("div.core-ring-inner.booting", null, h("i.h"), h("i.v"), h("i.d1"), h("i.d2"),
      ...[0, 90, 180, 270].map((a) => h("b.core-tri", { style: { transform: `rotate(${a}deg)` } })));
    bootT = setTimeout(() => { if (!dead) ringInner.classList.remove("booting"); }, 750);
    // The dial and projected body are one instrument; only its wrapper docks.
    const instrument = h("div.core-instrument", null, h("div.core-ring-outer"), ringInner, canvas, menuBtn);
    const stage = h("div.core-stage", null,
      instrument, eq,
      h("div.core-readout", null, h("div", null, h("span", null, "穩定度"), stabEl), h("div", null, h("span", null, "運轉強度"), loadEl)));
    const statusStrip = h("div.core-subbox", null, h("p.core-subhead", null, "系統訊息解析"), sub,
      h("a.core-fs.core-comms-entry", { href: extra + "?chat=1", title: "開啟唯讀系統通訊" }, "◈ 通訊"));
    const center = h("section.core-center", null, stage, statusStrip);
    const grid = h("div.core-grid");
    const root = h("div.core-hud", { "data-mode": "normal" },
      h("div.core-scan"),
      h("header.core-head", null,
        h("div.core-head-l", null, statusDot, h("div", null, h("div.core-title", null, "系統核心"), h("div.core-tag", null, "研究與影子運行狀態監視・即時診斷"))),
        h("div.core-head-r", null, clockEl, h("div.core-head-row", null, modeEl,
          h("button.core-fs", { type: "button", "aria-controls": coreId, onclick: () => openDetail("menu", "") }, "◈ 核心選單"), fsBtn))),
      grid,
      h("footer.core-foot", null, h("span", null, "外匯研究系統・後台核心監視"), h("span.core-foot-r", null, h("span", null, "影子運行・模擬"), h("span", null, "實盤下單：關閉"))));
    grid.append(
        panel(".core-telemetry-panel", h("div", null, plate("遙測"),
          barRow("gen", "策略生成", ""), barRow("screen", "策略篩選", "cyan"), barRow("tune", "策略調優", "cyan"), barRow("svc", "服務", "deep"), barRow("frozen", "已凍結策略", "")),
          h("div.core-sec", null, h("div.core-sec-t", null, "影子運行"), h("div.core-shadow", null, shadowVal)),
          h("div.core-sec", null, h("div.core-sec-t", null, "系統狀態"), h("div.core-status", null, h("i.core-ping"), statusText)),
          h("div.core-sec.core-telemetry-workers", null, plate("工作站算力"), wkBox)),
        center,
        panel(".core-service-panel", h("div", null, plate("幾何形態（自動）"), h("div.core-forms", null, formBtns), formWhyEl,
          plate("服務"), svcBox),
          h("div.core-sec.core-sfx", null, h("span", null, "音效"), soundBtn),
          legend), inspector);
    main.appendChild(root);
    paintForms();

    // ── 套用狀態 ──
    function setBar(key, frac, text) {
      const b = bars[key]; b.fill.style.width = Math.round(clamp(frac, 0, 1) * 100) + "%"; b.val.textContent = text;
    }
    function apply(tick) {
      const raw = derive(S.st, S.ops, S.unreachable);
      hold = settleMode(hold, raw, !!tick);
      // 穩定度每次都更新；模式、形態、狀態文字用防抖後的模式
      const keep = S.shownD && S.shownD.mode === hold.mode ? S.shownD : null;
      const d = hold.mode === raw.mode ? raw : { ...raw, mode: hold.mode, cause: keep ? keep.cause : null, notes: keep ? keep.notes : [] };
      if (hold.mode === raw.mode) S.shownD = raw;
      S.d = d; S.msgs = buildMessages(S.st, S.ops, S.unreachable);
      const th = THEMES[d.mode];
      root.dataset.mode = d.mode; root.style.setProperty("--core-c", th.color);
      root.classList.toggle("shake", d.mode !== "normal" && d.stability < 40 && !reduced());
      modeEl.textContent = th.label; modeEl.title = th.tip;
      statusText.textContent = d.mode === "normal" ? "系統穩定・全部正常" : d.mode === "warning" ? "預警・" + (d.notes[0] || "有項目需要留意") : "嚴重・" + (d.notes[0] || "有服務異常");
      if (d.mode === "warning" && !d.notes.length) {
        const sh = ((S.ops && S.ops.services) || []).find((s) => s.id === "shadow");
        statusText.textContent = "預警・" + (sh && sh.pause_summary ? "影子巡檢暫停" : (S.st && S.st.gen && S.st.gen.paused) ? "生成隊列暫停" : "有依賴連不上");
      }
      stabEl.textContent = d.stability + "%"; loadEl.textContent = Math.round(d.load * 100) + "%";
      stabEl.parentElement.title = d.breakdown.join("\n") || "";
      loadEl.parentElement.title = "生成並行比例×0.6＋篩選執行中×0.5＋調優執行中×0.4（上限 100%）";
      const [nf, why] = autoForm(d);
      if (nf !== form) beep(600, 0.05);
      form = nf; formWhy = why; paintForms();
      if (lastMode !== null && lastMode !== d.mode) beep(d.mode === "critical" ? 1200 : d.mode === "warning" ? 750 : 440, 0.15);
      lastMode = d.mode;
      if (S.ops && !S.shown) {
        S.shown = true; S.msgIdx = 0; setMsg(S.msgs[0]);
        if (msgT) { clearTimeout(msgT); msgT = setTimeout(nextMsg, subCycleMs); }   // 佔位換成真訊息，停留按新長度重算
      }
      const st = S.st || {}, gen = st.gen || {}, sc = st.screen || {};
      const svcs = (S.ops && S.ops.services) || [];
      setBar("gen", gen.max_parallel ? (gen.running || 0) / gen.max_parallel : 0, `${gen.running || 0}／${gen.max_parallel || 0}`);
      setBar("screen", clamp(((sc.running || 0) + (sc.queued || 0)) / 4, 0, 1), `執行 ${sc.running || 0}・排隊 ${sc.queued || 0}`);
      const [tf, tl] = tuneBar(st.tune);
      setBar("tune", tf, tl);
      const ok = svcs.filter((s) => s.state === "ready" || s.state === "running").length;
      setBar("svc", svcs.length ? ok / svcs.length : 0, `${ok}／${svcs.length}`);
      setBar("frozen", gen.total ? (gen.frozen || 0) / gen.total : 0, `${gen.frozen || 0}／${gen.total || 0}`);
      const sh = svcs.find((s) => s.id === "shadow");
      shadowVal.textContent = !sh ? "—" : sh.pause_summary || sh.detail || sh.state;
      const activeService = svcBox.contains(document.activeElement) ? document.activeElement.dataset.inspectKey : null;
      FX.clear(svcBox);
      svcs.forEach((s) => {
        const lv = s.state === "ready" || s.state === "running" ? "ok" : "bad";
        const service = h("a.core-svc", { href: "#/system", title: s.detail || s.state,
          "aria-controls": coreId, "aria-expanded": "false", onclick: e => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || s.id == null) return;
            e.preventDefault();
            openDetail("service", String(s.id));
          } }, h("i", { class: "core-dot " + lv }), h("span", null, s.name));
        service.dataset.inspectKey = "service:" + s.id;
        svcBox.appendChild(service);
      });
      if (!svcs.length) svcBox.appendChild(h("p.core-legend", null, S.unreachable ? "連不上平台" : "讀取中…"));
      syncTrigger(); restoreRowFocus(activeService); renderDetail();
    }
    const onStatus = (e) => { if (!dead) { S.st = e.detail; apply(); } };
    document.addEventListener("fx-status", onStatus);
    const poll = () => {
      FX.get("/api/operations").then((o) => { if (!dead) { S.ops = o; S.opsAt = Date.now(); S.unreachable = false; } }).catch(() => { if (!dead) S.unreachable = true; })
        .finally(() => { if (!dead) { apply(true); pollT = setTimeout(poll, 10000); } });
    };
    poll();
    const pollWk = () => {
      FX.get("/api/shadow/workers").then((w) => { if (!dead) { S.wk = w; S.wkAt = Date.now(); S.wkError = false; renderWorkers(w); apply(); } }).catch(() => { if (!dead) { S.wkError = true; FX.fill(wkBox, h("p.core-legend", null, "讀不到工作站狀態")); renderDetail(); } })
        .finally(() => { if (!dead) wkT = setTimeout(pollWk, 20000); });
    };
    pollWk();
    const nextMsg = () => {
      if (dead) return;
      S.msgIdx = (S.msgIdx + 1) % Math.max(1, S.msgs.length);
      sub.classList.add("fade");
      msgT = setTimeout(() => {
        setMsg(S.msgs[S.msgIdx % S.msgs.length]); sub.classList.remove("fade");
        msgT = setTimeout(nextMsg, subCycleMs);              // 按這條訊息量出的長度決定停留多久
      }, 260);
    };
    const tick = () => { if (!dead) clockEl.textContent = FX.fmtTime(Date.now() / 1000, "sec") + " " + FX.tzLabel(); };
    tick(); clockT = setInterval(tick, 1000);
    document.addEventListener("fx-tz", tick);
    apply(); setMsg(S.msgs[0]);
    msgT = setTimeout(nextMsg, subCycleMs);

    // ── 均衡條（DOM，與參考相同：16 根、70 毫秒刷新） ──
    let vol = 0;
    eqT = setInterval(() => {
      const inst = (100 - S.d.stability) / 100, busy = S.d.load > 0.08 || inst > 0.3;
      for (const b of eq.children) b.style.height = (busy ? Math.max(4, Math.floor(Math.random() * 26 * Math.max(vol, inst))) : 4) + "px";
    }, 70);

    // ── 畫布（移植參考的投影、三種形態與不穩定抖動） ──
    const ctx = canvas.getContext("2d");
    let W = 0, H = 0;
    const resize = () => {
      if (dead) return;
      const dpr = window.devicePixelRatio || 1;
      W = canvas.clientWidth; H = canvas.clientHeight; // 用未縮放尺寸，避免停靠時變更畫布解析度
      canvas.width = Math.max(1, Math.round(W * dpr)); canvas.height = Math.max(1, Math.round(H * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);   // 重設再縮放，避免多次縮放疊加
    };
    const ro = window.ResizeObserver ? new ResizeObserver(resize) : null;
    if (ro) ro.observe(canvas); else window.addEventListener("resize", resize);
    const dockRO = window.ResizeObserver ? new ResizeObserver(measureDock) : null;
    if (dockRO) { dockRO.observe(grid); dockRO.observe(stage); }
    window.addEventListener("resize", measureDock);
    resize();

    const V = [{ x: 0, y: -1.6, z: 0 }, { x: 1, y: 0, z: 0 }, { x: 0, y: 0, z: 1 }, { x: -1, y: 0, z: 0 }, { x: 0, y: 0, z: -1 }, { x: 0, y: 1.6, z: 0 }];   // 頂、底比參考稍長
    const E = [[0, 1], [0, 2], [0, 3], [0, 4], [5, 1], [5, 2], [5, 3], [5, 4], [1, 2], [2, 3], [3, 4], [4, 1]];
    const TILT = (20 * Math.PI) / 180;
    const hexRgb = (hx) => [1, 3, 5].map((i) => parseInt(hx.slice(i, i + 2), 16));
    const mix = { o: 1, a: 0, w: 0 }, colNow = hexRgb(THEMES.normal.color);
    let nodeA = 1, rotY = 0, phase = 0, spinS = 0.01, bob = 0, tiltNow = TILT, zoom = 1;
    // 開場（仿原片）：刻度環掃出 → 中心亮一點 → 扁平的小八面體邊放大邊立起來
    const bootT0 = performance.now(), BOOT_DOT = 400, BOOT_GROW = 700, BOOT_END = 1600;
    const project = (x, y, z) => { const fov = 300 * Math.min(W, H) / 420 * zoom, pz = z + 4.2; return { x: (x * fov) / pz + W / 2, y: (y * fov) / pz + H / 2 + bob, scale: (320 / pz) }; };
    const transform = (p) => {
      const cy = Math.cos(rotY), sy = Math.sin(rotY), x1 = p.x * cy + p.z * sy, z1 = -p.x * sy + p.z * cy;
      const cx = Math.cos(tiltNow), sx = Math.sin(tiltNow);
      return { x: x1, y: p.y * cx - z1 * sx, z: p.y * sx + z1 * cx };
    };
    function frame() {
      if (dead) return;
      raf = requestAnimationFrame(frame);
      const rm = reduced(), d = S.d;
      // 形態與顏色都向目標緩動（約 1 秒），不再硬切
      const ease = rm ? 1 : 0.035, tgt = { o: form === "octa" ? 1 : 0, a: form === "arc" ? 1 : 0, w: form === "wave" ? 1 : 0 };
      for (const k of ["o", "a", "w"]) mix[k] += (tgt[k] - mix[k]) * ease;
      const tc = hexRgb(THEMES[d.mode].color);
      for (let i = 0; i < 3; i++) colNow[i] += (tc[i] - colNow[i]) * (rm ? 1 : 0.04);
      const color = `rgb(${colNow.map(Math.round).join(",")})`;
      const bt = rm ? BOOT_END : performance.now() - bootT0;
      if (bt < BOOT_END) {
        const g = clamp((bt - BOOT_GROW) / (BOOT_END - BOOT_GROW), 0, 1), e = 1 - (1 - g) ** 3;
        zoom = 0.08 + 0.92 * e;
        tiltNow = TILT + (68 * Math.PI / 180 - TILT) * (1 - e);   // 從接近俯視的扁平狀立起到 20°
        ctx.clearRect(0, 0, W, H);
        const dotA = clamp((bt - BOOT_DOT) / 200, 0, 1) * (1 - g);
        if (dotA > 0) {
          ctx.globalAlpha = dotA; ctx.fillStyle = "#ffffff"; ctx.shadowBlur = 12; ctx.shadowColor = color;
          ctx.beginPath(); ctx.arc(W / 2, H / 2, 3, 0, Math.PI * 2); ctx.fill(); ctx.shadowBlur = 0; ctx.globalAlpha = 1;
        }
        if (bt < BOOT_GROW) return;
      } else { zoom = 1; tiltNow = TILT; }
      // 呼吸：整個圖形上下輕微浮動，約 5 秒一個來回，幅度為畫面短邊的 1.5%
      bob = rm ? 0 : Math.sin(Date.now() * (Math.PI * 2 / 5000)) * Math.min(W, H) * 0.015;
      // 「聲音」振幅：有工作在跑時隨運轉強度脈動，閒置時微弱呼吸
      if (d.load > 0.08) {
        phase += 0.08 + 0.12 * d.load;
        vol = clamp((Math.sin(phase) * 0.45 + Math.sin(phase * 2.3) * 0.35 + 0.5) * (0.4 + 0.6 * d.load), 0, 1);
      } else vol = Math.sin(Date.now() * 0.003) * 0.05 + 0.02;
      // 轉速：運轉強度越高轉得越快（100% 每秒約 3 圈，快到看起來像一顆球）；穩定度越高越慢
      const target = Math.min(0.4, (0.01 + 0.3 * d.load ** 2) * (1 + 1.5 * (1 - clamp(d.stability / 100, 0, 1))));   // 上限防止快到頻閃
      spinS += (target - spinS) * 0.02;                     // 強度每幾秒才更新，轉速緩慢加減
      const spin = spinS * (rm ? 0.3 : 1);
      rotY += spin;
      // 不穩定度：穩定度 70% 以上為 0（腰部保持正方形、不抖），越低越大
      const inst = rm ? 0 : clamp((70 - d.stability) / 70, 0, 1);
      const ex = 1 + vol * 0.22;
      const t = Date.now() * 0.004;
      const pts = V.map((v, i) => {
        let x = v.x * ex, y = v.y, z = v.z * ex;   // 頂、底兩點不伸縮，只有腰部隨振幅擴張
        if (inst > 0) {
          // 腰部四點各自伸縮成非正四邊形，再疊加參考的隨機抖動
          if (i >= 1 && i <= 4) { const k = 1 + inst * 0.45 * Math.sin(t + i * 1.9) + inst * (i % 2 ? 0.25 : -0.2); x *= k; z *= k; }
          const j = inst * 0.25; x += (Math.random() - 0.5) * j; y += (Math.random() - 0.5) * j; z += (Math.random() - 0.5) * j;
        }
        const q = transform({ x, y, z }); return project(q.x, q.y, q.z);
      });
      // 轉得快時保留殘影：只淡掉上一幀，不整片清除
      const fade = clamp(1 - (spin - 0.05) * 3.5, 0.25, 1);
      nodeA = clamp((fade - 0.8) / 0.2, 0, 1);              // 轉快有殘影時白點會拖成一串，隨轉速淡出
      if (fade >= 1) ctx.clearRect(0, 0, W, H);
      else { ctx.save(); ctx.globalCompositeOperation = "destination-out"; ctx.fillStyle = `rgba(0,0,0,${fade})`; ctx.fillRect(0, 0, W, H); ctx.restore(); }
      drawMorph(pts, color, inst, d.mode);
    }
    function nodes(pts, grow, k = 1) {
      const al = nodeA * k;
      if (al <= 0.01) return;
      ctx.fillStyle = `rgba(255,255,255,${al})`;
      pts.forEach((p, i) => {
        if (i === 0 || i === 5) return;   // 頂、底兩點不畫白點（中心點也已取消），只留腰部四點
        ctx.beginPath(); ctx.arc(p.x, p.y, (2.5 + grow) * (p.scale / 100), 0, Math.PI * 2); ctx.fill();
      });
    }
    // 三種形態合成一個畫法：直線（八面體）→ 加弧度（弧度線條）→ 疊正弦（示波波形），按權重混合，切換時絲滑過渡
    function drawMorph(pts, color, inst, mode) {
      const W_O = mix.o, W_A = mix.a, W_W = mix.w, SEG = 16, time = Date.now() * 0.015;
      ctx.lineWidth = W_O * (mode === "critical" ? 2.8 : 2.0) + W_A * 2.0 + W_W * 1.8;
      ctx.strokeStyle = color; ctx.shadowColor = color;
      ctx.shadowBlur = W_O * (10 + vol * 20) + W_A * (12 + vol * 22) + W_W * (10 + vol * 15);
      const bulge = W_A * (0.45 + vol * 0.4 + inst * 0.3), ampBase = W_W * (4 + vol * 18 + inst * 15);
      const cx0 = W / 2, cy0 = H / 2 + bob;
      E.forEach(([a, b]) => {
        if (inst > 0.4 && Math.random() < inst * 0.3 * W_O) return;   // 低穩定度時斷邊（八面體成分越多越明顯）
        const p1 = pts[a], p2 = pts[b], mx = (p1.x + p2.x) / 2, my = (p1.y + p2.y) / 2;
        const qx = mx + (mx - cx0) * bulge, qy = my + (my - cy0) * bulge;   // 二次曲線控制點；bulge=0 即直線
        ctx.beginPath(); ctx.moveTo(p1.x, p1.y);
        for (let i = 1; i <= SEG; i++) {
          const u = i / SEG, v = 1 - u;
          let x = v * v * p1.x + 2 * u * v * qx + u * u * p2.x, y = v * v * p1.y + 2 * u * v * qy + u * u * p2.y;
          if (ampBase > 0.01) {
            const tx = 2 * v * (qx - p1.x) + 2 * u * (p2.x - qx), ty = 2 * v * (qy - p1.y) + 2 * u * (p2.y - qy), tl = Math.hypot(tx, ty) || 1;
            const amp = ampBase * Math.sin(time + i * 0.8);
            x += (-ty / tl) * amp; y += (tx / tl) * amp;
          }
          ctx.lineTo(x, y);
        }
        ctx.stroke();
      });
      nodes(pts, W_O * vol * 2.5, 1 - W_W); ctx.shadowBlur = 0;
    }
    raf = requestAnimationFrame(frame);

    return { destroy() {
      if (dead) return audioClose;
      dead = true; cancelAnimationFrame(raf); clearTimeout(pollT); clearTimeout(wkT); clearTimeout(msgT); if (subRO) subRO.disconnect(); clearInterval(clockT); clearInterval(eqT);
      document.removeEventListener("fullscreenchange", onFs); document.removeEventListener("webkitfullscreenchange", onFs); document.removeEventListener("keydown", onKey);
      document.removeEventListener("click", unlock, true); document.removeEventListener("keydown", unlock, true);
      if (audio && audio.state !== "closed" && !audioClose) {
        try { audioClose = Promise.resolve(audio.close()).catch(() => {}); } catch (_) { audioClose = Promise.resolve(); }
      }
      clearTimeout(bootT); clearTimeout(fsT);
      if (fsEl() === root) exitFs();
      document.removeEventListener("fx-status", onStatus); document.removeEventListener("fx-tz", tick);
      if (ro) ro.disconnect(); else window.removeEventListener("resize", resize);
      if (dockRO) dockRO.disconnect(); window.removeEventListener("resize", measureDock);
      return audioClose;
    } };
  };
})();
