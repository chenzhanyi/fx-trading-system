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
    const out = { mode: "normal", stability: 100, load: 0, notes: [], breakdown: [] };
    if (unreachable) {
      out.mode = "critical"; out.stability = 4; out.notes.push("連不上平台");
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
    if (svcs.some((s) => s.state !== "ready" && s.state !== "running")) out.mode = "critical";
    if (deps.length - depOk > 0) warn = true;
    if (gen.paused) { warn = true; stab -= 10; out.breakdown.push("生成隊列暫停：−10"); }
    if (bridge.level === "warn") { warn = true; stab -= 10; out.breakdown.push("橋接警告：−10"); }
    if (shadow && shadow.pause_summary) { warn = true; stab -= 10; out.breakdown.push("影子巡檢暫停：−10"); }
    if (out.mode !== "critical" && warn) out.mode = "warning";
    out.stability = Math.round(clamp(stab, 0, 100));
    const maxp = Math.max(1, gen.max_parallel || 1);
    out.load = clamp(((gen.running || 0) / maxp) * 0.6 + clamp((screen.running || 0) / 2, 0, 1) * 0.5, 0, 1);
    return out;
  }

  function buildMessages(st, ops, unreachable) {
    if (unreachable) return ["「連不上平台，正在重試。」"];
    const m = [];
    const gen = (st && st.gen) || {}, screen = (st && st.screen) || {}, bridge = (st && st.bridge) || {};
    ((screen.active) || []).forEach((a) => {
      const prog = a.progress_detail && a.progress_detail.total ? `（${a.progress_detail.completed || 0}/${a.progress_detail.total}）` : "";
      m.push(`「篩選 ${a.name || a.code}：${a.progress || a.message || "運行中"}${prog}」`);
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
    let form = "octa", formWhy = "";   // 由狀態自動決定（autoForm），不再手動切換
    let sound = false, audio = null, lastMode = null, dead = false;
    let raf = 0, pollT = 0, msgT = 0, clockT = 0, eqT = 0, wkT = 0;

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
      const before = subCycleMs;
      measureMsg();
      if (subCycleMs !== before && !dead && msgT) { clearTimeout(msgT); msgT = setTimeout(nextMsg, subCycleMs); }  // 首次掛上或寬度變了，按新長度重排停留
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
    function renderWorkers(data) {
      if (!data) return;
      const pool = data.pool || [], workers = Object.fromEntries((data.workers || []).map((w) => [w.id, w]));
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
        wkBox.appendChild(h("div.core-wk", null, ...kids));
      });
    }
    const FORM_RULE = { octa: "正八面體：一切正常", arc: "弧度線條：服務滿載（生成並行已滿、工作站算力或記憶體到頂）或不足（有服務／工作站不在就緒、連不上平台）",
      wave: "示波波形：其他不穩定因素（依賴連不上、隊列暫停、橋接警告、影子巡檢暫停等）" };
    const formBtns = FORMS.map(([k, label]) => h("div.core-btn", { "data-k": k, title: FORM_RULE[k] }, label));
    const formWhyEl = h("p.core-legend.core-formwhy", null, "");
    const paintForms = () => { formBtns.forEach((b) => b.classList.toggle("on", b.dataset.k === form)); formWhyEl.textContent = formWhy; };
    // 形態按板塊狀態自動選：服務滿載或不足→弧度線條；其他不穩定→示波波形；正常→正八面體
    function autoForm(d) {
      const st = S.st || {}, gen = st.gen || {}, svcs = (S.ops && S.ops.services) || [];
      const pool = (S.wk && S.wk.pool) || [], workers = (S.wk && S.wk.workers) || [];
      const short = [], full = [];
      if (S.unreachable) short.push("連不上平台");
      svcs.filter((x) => x.state !== "ready" && x.state !== "running").forEach((x) => short.push(x.name + "不在就緒"));
      workers.filter((w) => w.enabled !== false && w.state && w.state !== "ready" && w.state !== "checking").forEach((w) => short.push((w.hostname || w.id) + "離線"));
      pool.filter((x) => x.usable === false).forEach((x) => short.push(x.id + "不可用"));
      if (gen.max_parallel && (gen.running || 0) >= gen.max_parallel) full.push("生成並行已滿");
      pool.forEach((x) => {
        if (x.budget_mib && (x.used_mib || 0) >= x.budget_mib) full.push(x.id + "算力已滿");
        if (x.live_free_mib !== null && x.live_free_mib !== undefined && x.live_free_mib < (x.free_floor_mib || 0)) full.push(x.id + "記憶體不足");
      });
      if (short.length || full.length) return ["arc", "服務" + (short.length ? "不足：" + short.join("、") : "滿載：" + full.join("、"))];
      if (d.mode !== "normal") return ["wave", "不穩定：" + (d.notes[0] || statusText.textContent.replace(/^預警・|^嚴重・/, ""))];
      return ["octa", "一切正常"];
    }
    const soundBtn = h("button.core-link", { type: "button", onclick: () => {
      sound = !sound;
      if (sound) { try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); beep(1200, 0.08); } catch (_) { sound = false; } }
      soundBtn.textContent = sound ? "開" : "關"; soundBtn.classList.toggle("off", !sound);
    } }, "關");
    soundBtn.classList.add("off");
    function beep(freq, dur) {
      if (!sound || !audio) return;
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
    let pseudoFs = false;
    const paintFs = () => { const on = fsEl() === root || pseudoFs; fsBtn.textContent = on ? "✕ 退出全屏" : "⛶ 全屏"; root.classList.toggle("is-fs", on); root.classList.toggle("pseudo-fs", pseudoFs); };
    const setPseudo = (on) => { pseudoFs = on; paintFs(); };
    const fsBtn = h("button.core-fs", { type: "button", title: "只讓系統核心面板全屏；按 Esc 退出", onclick: () => {
      if (pseudoFs) return setPseudo(false);
      if (fsEl()) return (document.exitFullscreen || document.webkitExitFullscreen).call(document);
      const r = root.requestFullscreen || root.webkitRequestFullscreen;
      if (!r || !(document.fullscreenEnabled || document.webkitFullscreenEnabled)) return setPseudo(true);
      try { Promise.resolve(r.call(root)).catch(() => setPseudo(true)); } catch (_) { setPseudo(true); }
      setTimeout(() => { if (!dead && fsEl() !== root && !pseudoFs) setPseudo(true); }, 700);   // 有些內嵌視窗既不允許也不回覆
    } }, "⛶ 全屏");
    const onFs = () => paintFs();
    const onKey = (e) => { if (e.key === "Escape" && pseudoFs) setPseudo(false); };
    document.addEventListener("keydown", onKey);
    document.addEventListener("fullscreenchange", onFs); document.addEventListener("webkitfullscreenchange", onFs);
    const stage = h("div.core-stage", null,
      h("div.core-ring-outer"), h("div.core-ring-inner", null, h("i.h"), h("i.v"), h("i.d1"), h("i.d2")),
      canvas, eq,
      h("div.core-readout", null, h("div", null, h("span", null, "穩定度"), stabEl), h("div", null, h("span", null, "運轉強度"), loadEl)));
    const root = h("div.core-hud", { "data-mode": "normal" },
      h("div.core-scan"),
      h("header.core-head", null,
        h("div.core-head-l", null, statusDot, h("div", null, h("div.core-title", null, "系統核心"), h("div.core-tag", null, "研究與影子運行狀態監視・即時診斷"))),
        h("div.core-head-r", null, clockEl, h("div.core-head-row", null, modeEl, fsBtn))),
      h("div.core-grid", null,
        panel("", h("div", null, plate("遙測"),
          barRow("gen", "策略生成", ""), barRow("screen", "策略篩選", "cyan"), barRow("svc", "服務", "deep"), barRow("frozen", "已凍結策略", "")),
          h("div.core-sec", null, h("div.core-sec-t", null, "影子運行"), h("div.core-shadow", null, shadowVal)),
          h("div.core-sec", null, h("div.core-sec-t", null, "系統狀態"), h("div.core-status", null, h("i.core-ping"), statusText)),
          h("div.core-sec", null, plate("工作站算力"), wkBox)),
        h("section.core-center", null, stage,
          h("div.core-subbox", null, h("p.core-subhead", null, "系統訊息解析"), sub)),
        panel("", h("div", null, plate("幾何形態（自動）"), h("div.core-forms", null, formBtns), formWhyEl,
          plate("服務"), svcBox),
          h("div.core-sec.core-sfx", null, h("span", null, "音效"), soundBtn),
          legend)),
      h("footer.core-foot", null, h("span", null, "外匯研究系統・後台核心監視"), h("span.core-foot-r", null, h("span", null, "影子運行・模擬"), h("span", null, "實盤下單：關閉"))));
    main.appendChild(root);
    paintForms();

    // ── 套用狀態 ──
    function setBar(key, frac, text) {
      const b = bars[key]; b.fill.style.width = Math.round(clamp(frac, 0, 1) * 100) + "%"; b.val.textContent = text;
    }
    function apply() {
      const d = derive(S.st, S.ops, S.unreachable);
      S.d = d; S.msgs = buildMessages(S.st, S.ops, S.unreachable);
      const th = THEMES[d.mode];
      root.dataset.mode = d.mode; root.style.setProperty("--core-c", th.color);
      root.classList.toggle("shake", d.stability < 40 && !reduced());
      modeEl.textContent = th.label; modeEl.title = th.tip;
      statusText.textContent = d.mode === "normal" ? "系統穩定・全部正常" : d.mode === "warning" ? "預警・" + (d.notes[0] || "有項目需要留意") : "嚴重・" + (d.notes[0] || "有服務異常");
      if (d.mode === "warning" && !d.notes.length) {
        const sh = ((S.ops && S.ops.services) || []).find((s) => s.id === "shadow");
        statusText.textContent = "預警・" + (sh && sh.pause_summary ? "影子巡檢暫停" : (S.st && S.st.gen && S.st.gen.paused) ? "生成隊列暫停" : "有依賴連不上");
      }
      stabEl.textContent = d.stability + "%"; loadEl.textContent = Math.round(d.load * 100) + "%";
      stabEl.parentElement.title = d.breakdown.join("\n") || "";
      loadEl.parentElement.title = "生成並行比例×0.6＋篩選執行中×0.5（上限 100%）";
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
      const ok = svcs.filter((s) => s.state === "ready" || s.state === "running").length;
      setBar("svc", svcs.length ? ok / svcs.length : 0, `${ok}／${svcs.length}`);
      setBar("frozen", gen.total ? (gen.frozen || 0) / gen.total : 0, `${gen.frozen || 0}／${gen.total || 0}`);
      const sh = svcs.find((s) => s.id === "shadow");
      shadowVal.textContent = !sh ? "—" : sh.pause_summary || sh.detail || sh.state;
      FX.clear(svcBox);
      svcs.forEach((s) => {
        const lv = s.state === "ready" || s.state === "running" ? "ok" : "bad";
        svcBox.appendChild(h("a.core-svc", { href: "#/system", title: s.detail || s.state }, h("i", { class: "core-dot " + lv }), h("span", null, s.name)));
      });
      if (!svcs.length) svcBox.appendChild(h("p.core-legend", null, S.unreachable ? "連不上平台" : "讀取中…"));
    }
    const onStatus = (e) => { S.st = e.detail; apply(); };
    document.addEventListener("fx-status", onStatus);
    const poll = () => {
      FX.get("/api/operations").then((o) => { S.ops = o; S.unreachable = false; }).catch(() => { S.unreachable = true; })
        .finally(() => { if (!dead) { apply(); pollT = setTimeout(poll, 10000); } });
    };
    poll();
    const pollWk = () => {
      FX.get("/api/shadow/workers").then((w) => { S.wk = w; renderWorkers(w); apply(); }).catch(() => { FX.fill(wkBox, h("p.core-legend", null, "讀不到工作站狀態")); })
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
    const tick = () => { clockEl.textContent = FX.fmtTime(Date.now() / 1000, "sec") + " " + FX.tzLabel(); };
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
      const r = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
      W = r.width; H = r.height;
      canvas.width = Math.max(1, Math.round(W * dpr)); canvas.height = Math.max(1, Math.round(H * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);   // 重設再縮放，避免多次縮放疊加
    };
    const ro = window.ResizeObserver ? new ResizeObserver(resize) : null;
    if (ro) ro.observe(canvas); else window.addEventListener("resize", resize);
    resize();

    const V = [{ x: 0, y: -1.6, z: 0 }, { x: 1, y: 0, z: 0 }, { x: 0, y: 0, z: 1 }, { x: -1, y: 0, z: 0 }, { x: 0, y: 0, z: -1 }, { x: 0, y: 1.6, z: 0 }];   // 頂、底比參考稍長
    const E = [[0, 1], [0, 2], [0, 3], [0, 4], [5, 1], [5, 2], [5, 3], [5, 4], [1, 2], [2, 3], [3, 4], [4, 1]];
    const TILT = (20 * Math.PI) / 180;
    const SPHERE_R = 1.3, EDGE_SEG = 24;   // 球化後的半徑；每條邊取樣段數
    let rotY = 0, phase = 0, sphS = 0;
    const project = (x, y, z) => { const fov = 300 * Math.min(W, H) / 420, pz = z + 4.2; return { x: (x * fov) / pz + W / 2, y: (y * fov) / pz + H / 2, scale: (320 / pz) }; };
    const transform = (p) => {
      const cy = Math.cos(rotY), sy = Math.sin(rotY), x1 = p.x * cy + p.z * sy, z1 = -p.x * sy + p.z * cy;
      const cx = Math.cos(TILT), sx = Math.sin(TILT);
      return { x: x1, y: p.y * cx - z1 * sx, z: p.y * sx + z1 * cx };
    };
    function frame() {
      if (dead) return;
      raf = requestAnimationFrame(frame);
      const rm = reduced(), d = S.d, color = THEMES[d.mode].color;
      // 「聲音」振幅：有工作在跑時隨運轉強度脈動，閒置時微弱呼吸
      if (d.load > 0.08) {
        phase += 0.08 + 0.12 * d.load;
        vol = clamp((Math.sin(phase) * 0.45 + Math.sin(phase * 2.3) * 0.35 + 0.5) * (0.4 + 0.6 * d.load), 0, 1);
      } else vol = Math.sin(Date.now() * 0.003) * 0.05 + 0.02;
      // 穩定度越高轉得越慢：100% 約 15 秒一圈，0% 約 2 秒一圈
      rotY += (0.007 + 0.045 * (1 - clamp(d.stability / 100, 0, 1))) * (rm ? 0.3 : 1);
      // 不穩定度：穩定度 70% 以上為 0（腰部保持正方形、不抖），越低越大
      const inst = rm ? 0 : clamp((70 - d.stability) / 70, 0, 1);
      // 運轉強度越高，脈動幅度越大、形體越接近球；100% 時是一顆球在轉
      const ex = 1 + vol * (0.08 + 0.32 * d.load);
      sphS += ((form === "arc" ? 0.35 + 0.65 * d.load ** 1.5 : d.load ** 1.5) - sphS) * 0.03;   // 強度每幾秒才更新一次，形變緩慢過渡
      const sph = sphS;
      const t = Date.now() * 0.004;
      const verts = V.map((v, i) => {
        let x = v.x, y = v.y, z = v.z;
        if (inst > 0) {
          // 腰部四點各自伸縮成非正四邊形，再疊加參考的隨機抖動
          if (i >= 1 && i <= 4) { const k = 1 + inst * 0.45 * Math.sin(t + i * 1.9) + inst * (i % 2 ? 0.25 : -0.2); x *= k; z *= k; }
          const j = inst * 0.25; x += (Math.random() - 0.5) * j; y += (Math.random() - 0.5) * j; z += (Math.random() - 0.5) * j;
        }
        return { x, y, z };
      });
      // 三維點：直線位置與球面位置按球化程度混合，腰部隨振幅擴張（頂、底不伸縮）
      const place = (x, y, z) => {
        const n = Math.hypot(x, y, z) || 1, f = 1 - sph + sph * SPHERE_R / n;
        const q = transform({ x: x * f * ex, y: y * f, z: z * f * ex }); return project(q.x, q.y, q.z);
      };
      const lines = E.map(([a, b]) => {
        const A = verts[a], B = verts[b], out = [];
        for (let i = 0; i <= EDGE_SEG; i++) { const u = i / EDGE_SEG; out.push(place(A.x + (B.x - A.x) * u, A.y + (B.y - A.y) * u, A.z + (B.z - A.z) * u)); }
        return out;
      });
      const pts = verts.map((v) => place(v.x, v.y, v.z));
      // 接近球形時補兩條斜向經線，讓球的輪廓完整
      const extraA = clamp((sph - 0.6) / 0.4, 0, 1);
      const extra = extraA <= 0 ? [] : [Math.PI / 4, -Math.PI / 4].map((phi) => {
        const ry = 1.6 * (1 - sph) + SPHERE_R * sph, rw = 1 - sph + SPHERE_R * sph, out = [];
        for (let i = 0; i <= 48; i++) {
          const th = (i / 48) * Math.PI * 2, sx = Math.sin(th) * rw;
          const q = transform({ x: sx * Math.cos(phi) * ex, y: -Math.cos(th) * ry, z: sx * Math.sin(phi) * ex }); out.push(project(q.x, q.y, q.z));
        }
        return out;
      });
      ctx.clearRect(0, 0, W, H);
      if (form === "wave") drawScope(lines, extra, extraA, color, inst);
      else drawLines(lines, extra, extraA, color, inst, form === "octa" && d.mode === "critical" ? 2.8 : 2.0, form === "arc" ? 12 : 10);
      if (form !== "wave") nodes(pts, form === "octa" ? vol * 2.5 : 0);
      ctx.shadowBlur = 0;
      ctx.fillStyle = inst > 0.6 && Math.random() > 0.5 ? "#ff2244" : "#ffffff";
      ctx.shadowBlur = 15; ctx.shadowColor = color;
      ctx.beginPath(); ctx.arc(W / 2, H / 2, 3 + vol * 5, 0, Math.PI * 2); ctx.fill();
      ctx.shadowBlur = 0;
    }
    function nodes(pts, grow) {
      ctx.fillStyle = "#ffffff";
      pts.forEach((p) => { ctx.beginPath(); ctx.arc(p.x, p.y, (2.5 + grow) * (p.scale / 100), 0, Math.PI * 2); ctx.fill(); });
    }
    const strokePath = (pl) => { ctx.beginPath(); ctx.moveTo(pl[0].x, pl[0].y); for (let i = 1; i < pl.length; i++) ctx.lineTo(pl[i].x, pl[i].y); ctx.stroke(); };
    function drawLines(lines, extra, extraA, color, inst, width, blur) {
      ctx.lineWidth = width; ctx.strokeStyle = color; ctx.shadowBlur = blur + vol * 20; ctx.shadowColor = color;
      lines.forEach((pl) => {
        if (inst > 0.4 && Math.random() < inst * 0.3) return;   // 低穩定度時斷邊
        strokePath(pl);
      });
      if (extra.length) { ctx.globalAlpha = extraA; extra.forEach(strokePath); ctx.globalAlpha = 1; }
    }
    function drawScope(lines, extra, extraA, color, inst) {
      ctx.lineWidth = 1.8; ctx.strokeStyle = color; ctx.shadowBlur = 10 + vol * 15; ctx.shadowColor = color;
      const time = Date.now() * 0.015;
      const wave = (pl, step) => {
        ctx.beginPath(); ctx.moveTo(pl[0].x, pl[0].y);
        for (let i = 1; i < pl.length; i++) {
          const a = pl[i - 1], b = pl[Math.min(i + 1, pl.length - 1)], len = Math.hypot(b.x - a.x, b.y - a.y) || 1;
          const amp = i === pl.length - 1 ? 0 : (4 + vol * 18 + inst * 15) * Math.sin(time + i * step);
          ctx.lineTo(pl[i].x - (b.y - a.y) / len * amp, pl[i].y + (b.x - a.x) / len * amp);
        }
        ctx.stroke();
      };
      lines.forEach((pl) => wave(pl, 0.8 * 16 / EDGE_SEG));
      if (extra.length) { ctx.globalAlpha = extraA; extra.forEach((pl) => wave(pl, 0.8 * 16 / EDGE_SEG)); ctx.globalAlpha = 1; }
    }
    raf = requestAnimationFrame(frame);

    return { destroy() {
      dead = true; cancelAnimationFrame(raf); clearTimeout(pollT); clearTimeout(wkT); clearTimeout(msgT); if (subRO) subRO.disconnect(); clearInterval(clockT); clearInterval(eqT);
      document.removeEventListener("fullscreenchange", onFs); document.removeEventListener("webkitfullscreenchange", onFs); document.removeEventListener("keydown", onKey);
      if (fsEl() === root) { try { (document.exitFullscreen || document.webkitExitFullscreen).call(document); } catch (_) { /* 忽略 */ } }
      document.removeEventListener("fx-status", onStatus); document.removeEventListener("fx-tz", tick);
      if (ro) ro.disconnect(); else window.removeEventListener("resize", resize);
      if (audio) { try { audio.close(); } catch (_) { /* 忽略 */ } }
    } };
  };
})();
