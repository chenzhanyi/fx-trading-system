/* 系統核心頁：賈維斯（J.A.R.V.I.S.）風格多層互動 HUD（保留深色翡翠綠/青色掃描線科技美學）。
   狀態來自控制台，內部管理操作使用既有接口。 */
(function () {
  "use strict";
  const FX = window.FX, h = FX.h;
  const portfolioFault = "組合模擬帳戶巡檢異常";
  const THEMES = {
    normal: { color: "#00ff66", dim: "rgba(0,255,102,0.16)", label: "運轉正常", tip: "綠色：所有服務就緒、依賴可用、隊列未暫停" },
    warning: { color: "#ffcc00", dim: "rgba(255,204,0,0.16)", label: "需要留意", tip: "黃色：有依賴連不上、生成隊列暫停、橋接警告或影子巡檢暫停" },
    critical: { color: "#ff2244", dim: "rgba(255,34,68,0.18)", label: "嚴重異常", tip: "紅色表示服務未就緒、組合模擬帳戶巡檢異常或平台無法連線" },
  };
  const FORMS = [["octa", "正八面體"], ["arc", "弧度線條"], ["wave", "示波波形"]];
  const overlayAnimations = new Set(["core-backdrop-enter", "core-win-enter", "core-agent-slide"]);
  const FORM_RULE = {
    octa: "正八面體：一切正常",
    arc: "弧度線條：服務滿載（生成並行已滿、工作站算力或記憶體到頂）或不足（有服務／工作站不在就緒、連不上平台）",
    wave: "示波波形：優先顯示服務未就緒、組合模擬帳戶巡檢異常及平台斷線等嚴重異常，也顯示依賴、隊列、橋接或影子巡檢預警",
  };
  const BRIDGE = { off: "未啟用", wait: "等待來源", closed: "休市", ok: "正常", warn: "警告" };
  const WK_NAME = { local: "本機（Mac）", "windows-office": "辦公室工作站", "windows-mt4": "家裡工作站" };
  const dispatchLabel = (w) => FX.dispatchLabels[w.state] || "待確認";
  const dispatchIssue = (w) => w.enabled !== false && w.state && w.state !== "ready" && w.state !== "checking";
  const MODAL_TABS = [
    ["overview", "總覽控制台"],
    ["market", "行情與接收"],
    ["research", "策略研究流"],
    ["shadow", "影子與風控"],
    ["compute", "算力與診斷"],
    ["diagnostics", "核心全息檢視"],
  ];
  const RESEARCH_STAGES = [
    { key: "inbox", title: "收件庫", en: "Ideas", href: "#/inbox", desc: "原始策略想法收集與初篩入口" },
    { key: "gen", title: "策略生成", en: "Gen", href: "#/gen", desc: "自動撰寫規則單、實作程式碼、抽查與裁定" },
    { key: "screen", title: "策略篩選", en: "Screen", href: "#/screen", desc: "歷史回測驗證、頻率預檢與統計顯著性篩選" },
    { key: "tune", title: "參數調優", en: "Tune", href: "#/strategies", desc: "多組參數搜索與最佳化組合驗證" },
    { key: "frozen", title: "已凍結庫", en: "Frozen", href: "#/strategies", desc: "通過驗證並凍結納入正式策略庫的策略" },
  ];
  const SITE_ROUTES = [
    { label: "總覽", href: "#/", desc: "平台主控總覽" },
    { label: "回測列表", href: "#/runs", desc: "歷史回測紀錄" },
    { label: "策略庫", href: "#/strategies", desc: "已凍結與候選策略" },
    { label: "收件庫", href: "#/inbox", desc: "策略想法收件匣" },
    { label: "策略生成", href: "#/gen", desc: "生成佇列與裁定" },
    { label: "策略篩選", href: "#/screen", desc: "篩選與任務佇列" },
    { label: "市況標記", href: "#/regime", desc: "市場環境分段標記" },
    { label: "策略排序", href: "#/selector", desc: "按多年穩定度與互相關排序" },
    { label: "實時接收", href: "#/live", desc: "MT4 橋接與實時報價" },
    { label: "歷史數據", href: "#/data", desc: "品種數據與質量統計" },
    { label: "影子運行", href: "#/shadow", desc: "多管道影子模擬狀態" },
    { label: "真倉", href: "#/real", desc: "真倉帳戶與已掛載策略" },
    { label: "帳戶風控", href: "#/risk", desc: "風險護欄與判定紀錄" },
    { label: "系統", href: "#/system", desc: "服務管理與連線測試" },
  ];
  const RISK_MODES = [
    { key: "allow", label: "允許 (ALLOW)", tone: "ok", desc: "正常受理策略開倉與平倉信號，全護欄監控中。" },
    { key: "reduce_only", label: "只減倉 (REDUCE ONLY)", tone: "warn", desc: "拒絕新開倉請求，僅允許現有持倉減倉或平倉。" },
    { key: "halted", label: "停入場 (HALTED)", tone: "fault", desc: "緊急保護：暫停一切新入場動作，待人工復核後解除。" },
  ];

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
    const failed = svcs.find((s) => s.state !== "ready" && s.state !== "running");
    if (failed) {
      out.mode = "critical"; out.cause = "service";
      out.notes.push((failed.name || failed.id || "服務") + "不在就緒");
    }
    if (ops?.shadow_portfolio?.error) {
      out.mode = "critical"; out.cause = out.cause || "portfolio";
      out.notes.push(portfolioFault);
      stab -= 10;
      out.breakdown.push(portfolioFault + "：" + ops.shadow_portfolio.error + "（−10）");
    }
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
  // 服務未就緒和帳戶觀測錯誤立即顯示嚴重；好轉（含回到正常）立即生效。
  const SEV = { normal: 0, warning: 1, critical: 2 };
  const CONFIRM_POLLS = 2;
  function settleMode(hold, d, tick) {
    const prev = hold || { mode: "normal", raw: "normal", streak: 0 };
    const next = { mode: prev.mode, raw: prev.raw, streak: prev.streak };
    if (tick) {
      next.streak = d.mode === prev.raw ? prev.streak + 1 : 1;
      next.raw = d.mode;
    }
    const immediate = SEV[d.mode] <= SEV[prev.mode] || d.cause === "service" || d.cause === "portfolio";
    if (immediate || (next.raw === d.mode && next.streak >= CONFIRM_POLLS)) next.mode = d.mode;
    return next;
  }

  function tuneStatus(batch) {
    if (batch.status === "paused") return "已暫停";
    if (batch.status === "running") return batch.cases_total ? `${batch.cases_done || 0}/${batch.cases_total} 組` : "執行中";
    return batch.status === "queued" ? "排隊中" : "待確認";
  }

  function tunePauseLabel(tune) {
    const paused = (tune.active || []).filter((batch) => batch.status === "paused").length;
    return paused ? `・暫停 ${paused}` : "";
  }

  // 策略調優遙測條：[比例, 文字]
  function tuneBar(tune) {
    const t = tune || {}, run = t.running || 0, q = t.queued || 0;
    const cur = (t.active || []).find((a) => a.status === "running");
    const part = cur && cur.cases_total ? `（${cur.cases_done || 0}/${cur.cases_total}）` : "";
    return [cur && cur.cases_total ? clamp((cur.cases_done || 0) / cur.cases_total, 0, 1) : (q ? 0.1 : 0), `執行 ${run}・排隊 ${q}${part}${tunePauseLabel(t)}`];
  }

  function buildMessages(st, ops, unreachable) {
    if (unreachable) return ["「連不上平台，正在重試。」"];
    const m = [];
    if (ops?.shadow_portfolio?.error) m.push("「" + portfolioFault + "：" + ops.shadow_portfolio.error + "」");
    const gen = (st && st.gen) || {}, screen = (st && st.screen) || {}, bridge = (st && st.bridge) || {};
    ((screen.active) || []).forEach((a) => {
      const prog = a.progress_detail && a.progress_detail.total ? `（${a.progress_detail.completed || 0}/${a.progress_detail.total}）` : "";
      m.push(`「篩選 ${a.name || a.code}：${a.progress || a.message || "運行中"}${prog}」`);
    });
    ((st && st.tune && st.tune.active) || []).forEach((a) => {
      m.push(`「調優 ${a.name || a.strategy}：${tuneStatus(a)}」`);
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

  FX.core = { derive, settleMode, buildMessages, tuneBar };

  function buildEvents(st, ops, wk, unreachable) {
    const list = [];
    if (unreachable) {
      list.push({ level: "critical", source: "平台連線", title: "無法讀取控制台 API", detail: "暫時讀不到系統狀態，正在重試連線。", tab: "compute", href: "#/system" });
      return list;
    }
    if (ops?.shadow_portfolio?.error) list.push({ level: "critical", source: "影子組合", title: portfolioFault,
      detail: ops.shadow_portfolio.error, tab: "shadow", href: "#/risk" });
    const svcs = (ops && ops.services) || [], deps = (ops && ops.dependencies) || [];
    svcs.forEach((s) => {
      const ok = s.state === "ready" || s.state === "running";
      if (!ok) {
        list.push({ level: "critical", source: "服務", title: `${s.name} 狀態異常（${s.state || "未知"}）`, detail: s.error_summary || s.detail || "服務未就緒", svcId: s.id, href: "#/system" });
      } else if (s.pause_summary) {
        list.push({ level: "warning", source: "服務", title: `${s.name} 巡檢暫停`, detail: s.pause_summary, svcId: s.id, tab: "shadow", href: "#/shadow" });
      } else if (s.error_summary) {
        list.push({ level: "warning", source: "服務", title: `${s.name} 回報警告`, detail: s.error_summary, svcId: s.id, href: "#/system" });
      }
    });
    deps.forEach((d) => {
      if (d.state !== "available" && d.state !== "ready") {
        list.push({ level: "warning", source: "依賴", title: `依賴 ${d.name || d.id} 不可用`, detail: d.detail || d.state || "連線異常", tab: "compute", href: "#/system" });
      }
    });
    const gen = (st && st.gen) || {}, screen = (st && st.screen) || {}, tune = (st && st.tune) || {}, bridge = (st && st.bridge) || {};
    for (const b of (ops?.batches?.batches || [])) {
      if (["halted", "paused"].includes(b.state)) list.push({ level: "warning", source: "批次", title: b.id + "・" + b.state,
        detail: b.error_summary || b.pause_reason || b.status_detail || "", tab: "research", href: "#/system" });
    }
    if (gen.paused) {
      list.push({ level: "warning", source: "策略生成", title: "生成隊列已暫停", detail: gen.pause_reason || "配額或外部條件限制", tab: "research", stage: "gen", href: "#/gen" });
    }
    if (gen.awaiting || gen.needs_you) {
      const n = (gen.awaiting || 0) + (gen.needs_you || 0);
      list.push({ level: "warning", source: "策略生成", title: `有 ${n} 項策略待人工處理／裁定`, detail: `待裁定 ${gen.awaiting || 0}・待處理 ${gen.needs_you || 0}`, tab: "research", stage: "gen", href: "#/gen" });
    }
    if (gen.running) {
      list.push({ level: "normal", source: "策略生成", title: `策略生成運行中（${gen.running} 並行）`, detail: `排隊 ${gen.queued || 0} 個任務`, tab: "research", stage: "gen", href: "#/gen" });
    }
    ((screen.active) || []).forEach((a) => {
      const prog = a.progress_detail && a.progress_detail.total ? `（${a.progress_detail.completed || 0}/${a.progress_detail.total}）` : "";
      list.push({ level: "normal", source: "策略篩選", title: `篩選 ${a.name || a.code}`, detail: `${a.progress || a.message || "運行中"}${prog}`, tab: "research", stage: "screen", href: "#/screen" });
    });
    ((tune.active) || []).forEach((a) => {
      list.push({ level: a.status === "paused" ? "warning" : "normal", source: "參數調優", title: `調優 ${a.name || a.strategy}`,
        detail: tuneStatus(a), tab: "research", stage: "tune", href: a.strategy ? "#/strategies/" + encodeURIComponent(a.strategy) : "#/strategies" });
    });
    if (bridge.level) {
      const src = (bridge.sources || []).map((x) => `${x.server || x.id}: ${x.state_label || x.state}`).join("、");
      list.push({
        level: bridge.level === "warn" ? "warning" : "normal",
        source: "MT4 橋接",
        title: `橋接狀態：${BRIDGE[bridge.level] || bridge.level}`,
        detail: src || "尚無活躍來源連線",
        tab: "market",
        href: "#/live",
      });
    }
    const pool = (wk && wk.pool) || [], workers = (wk && wk.workers) || [];
    workers.filter(dispatchIssue).forEach((w) => {
      list.push({ level: "warning", source: "算力節點", title: `${WK_NAME[w.id] || w.id}・${dispatchLabel(w)}`,
        detail: w.state === "offline" ? "暫時無法派工，行情連線可在歷史數據查看。" : "請檢查工作程式狀態。",
        tab: "compute", wkId: w.id, href: "#/shadow" });
    });
    pool.forEach((p) => {
      if (p.live_free_mib !== null && p.live_free_mib !== undefined && p.live_free_mib < (p.free_floor_mib || 0)) {
        list.push({ level: "warning", source: "算力節點", title: `${WK_NAME[p.id] || p.id} 記憶體逼近下限`, detail: `可用 ${FX.num(p.live_free_mib / 1024, 1)} GiB`, tab: "compute", wkId: p.id, href: "#/shadow" });
      }
    });
    if (!ops || !st) list.push({ level: "normal", source: "系統核心", title: "正在讀取平台狀態", detail: "等待遙測回報", tab: "overview", href: "#/" });
    if (!list.length) {
      list.push({ level: "normal", source: "系統核心", title: "核心系統平穩待命中", detail: "所有服務與依賴目前未見異常事件。", tab: "overview", href: "#/" });
    }
    return list;
  }

  FX.views.core = function (main) {
    FX.setTitle("系統核心");
    const S = { st: FX.status, ops: null, wk: null, unreachable: false, d: derive(FX.status, null, false), msgs: ["「核心啟動中……」"], msgIdx: 0 };
    let hold = null;
    let form = "octa";
    let autoFormState = { form: "octa", why: "一切正常" };
    let previewForm = null;

    // 工作台與抽屜各自保留目前檢視狀態。
    const ui = {
      modalOpen: false,
      modalTab: "overview",
      researchStage: "gen",
      selectedWkId: null,
      guardBusy: false, guardNotice: "", agentBusy: false, connection: null, connectionError: "",
      scanning: false,
      eventsOpen: false,
      eventFilter: "all",
      svcInspectorId: null,
      agentOpen: false,
      agentMessages: [],
    };

    let sound = (() => { try { return localStorage.getItem("fx.core.sound") !== "0"; } catch (_) { return true; } })();
    let crt = (() => { try { return localStorage.getItem("fx.core.crt") !== "0"; } catch (_) { return true; } })();
    let audio = null, audioResume = null, audioClose = null, lastMode = null, dead = false;
    let raf = 0, msgT = 0, clockT = 0, eqT = 0, bootT = 0, fsT = 0, pulseT = 0, morphT = 0;
    const details = new Map();
    const closingOverlays = new Map();
    const overlayOpeners = new Map();
    let scanRequest = null, managedForm = null;

    const gib = (mib) => FX.num((mib || 0) / 1024, 1);
    const isTypingTarget = (target) => {
      if (!target || !target.tagName) return false;
      const tag = String(target.tagName).toLowerCase();
      return tag === "input" || tag === "textarea" || tag === "select" || target.isContentEditable === true;
    };
    const hasNode = (parent, target) => {
      if (!parent || !target) return false;
      if (parent === target) return true;
      if (typeof parent.contains === "function") return parent.contains(target);
      for (const child of parent.childNodes || []) {
        if (hasNode(child, target)) return true;
      }
      return false;
    };

    // ── 音訊合成（保留原手勢啟動與安全清理契約） ──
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
    const playToneSeq = (kind) => {
      if (dead || !sound || !audio || audio.state !== "running") return;
      try {
        const t = audio.currentTime + 0.02, out = audio.createGain();
        out.gain.value = 0.9; out.connect(audio.destination);
        const tone = (type, f0, f1, at, dur, vol) => {
          const o = audio.createOscillator(), g = audio.createGain();
          o.type = type; o.frequency.setValueAtTime(f0, t + at);
          if (f1 !== f0) o.frequency.exponentialRampToValueAtTime(f1, t + at + dur * 0.8);
          g.gain.setValueAtTime(0.0001, t + at);
          g.gain.exponentialRampToValueAtTime(vol, t + at + 0.015);
          g.gain.exponentialRampToValueAtTime(0.0001, t + at + dur);
          o.connect(g); g.connect(out); o.start(t + at); o.stop(t + at + dur + 0.02);
        };
        if (kind === "boot") {
          tone("sawtooth", 90, 520, 0, 0.6, 0.018);
          tone("sine", 180, 1100, 0.05, 0.55, 0.03);
          tone("square", 1760, 1760, 0.4, 0.07, 0.02);
          tone("triangle", 880, 880, 0.72, 0.16, 0.05);
          tone("triangle", 1320, 1320, 0.92, 0.32, 0.05);
          tone("sine", 2640, 2640, 0.92, 0.25, 0.012);
        } else if (kind === "scan") {
          tone("sine", 420, 1280, 0, 0.24, 0.028);
          tone("triangle", 1320, 1320, 0.22, 0.12, 0.03);
        } else if (kind === "warn") {
          tone("sawtooth", 760, 620, 0, 0.14, 0.028);
          tone("sawtooth", 760, 620, 0.18, 0.16, 0.028);
        } else if (kind === "confirm") {
          tone("triangle", 880, 880, 0, 0.1, 0.035);
          tone("triangle", 1320, 1320, 0.11, 0.18, 0.04);
        }
      } catch (_) { /* 忽略 */ }
    };
    let bootPlayed = false;
    const bootT0Audio = performance.now();
    function playBoot() {
      if (dead || bootPlayed || !sound || !audio || audio.state !== "running") return;
      bootPlayed = true;
      playToneSeq("boot");
    }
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
    const triggerSoundFx = (kind) => {
      if (dead || !sound) return;
      resumeAudioFromGesture().then((ok) => { if (ok && !dead) playToneSeq(kind); }).catch(() => {});
    };

    const paintSound = () => {
      soundBtn.textContent = sound ? "開" : "關";
      soundBtn.classList.toggle("off", !sound);
      soundBtn.setAttribute("aria-pressed", sound ? "true" : "false");
    };
    const soundBtn = h("button.core-link", { type: "button", "aria-label": "系統音效", "aria-pressed": sound ? "true" : "false", onclick: (event) => {
      if (dead || !event || event.isTrusted !== true) return;
      sound = !sound;
      try { localStorage.setItem("fx.core.sound", sound ? "1" : "0"); } catch (_) { /* 忽略 */ }
      if (!dead && sound) resumeAudioFromGesture().then((ok) => { if (ok && !dead) beep(1200, 0.08); }).catch(() => {});
      paintSound();
    } }, "");
    paintSound();

    // ── 基礎面板與標題元素 ──
    const corners = () => [h("i.core-cn.tl"), h("i.core-cn.tr")];
    const panel = (cls, ...kids) => h("aside.core-panel" + cls, null, ...corners(), ...kids);
    const plate = (t) => h("div.core-plate", null, `[ ${t} ]`);
    const stabEl = h("b.core-big", null, "—"), loadEl = h("b.core-big", null, "—");
    const modeEl = h("span.core-mode", null, "—");
    const statusDot = h("i.core-sdot");
    const statusText = h("span.core-stext", null, "讀取中…");
    const clockEl = h("div.core-clock", null, "");
    const subText = h("span.core-sub-text", null, "");
    const sub = h("p.core-sub", null, subText);

    // 訊息單行捲動控制
    let subCycleMs = 5000;
    const measureMsg = () => {
      const over = subText.scrollWidth - sub.clientWidth;
      if (!sub.clientWidth || over <= 4) {
        sub.classList.remove("scroll"); subCycleMs = 5000; return;
      }
      const travel = Math.max(2, over / 40);
      const total = travel * 2 / 0.7;
      subText.style.setProperty("--core-sub-shift", `-${over}px`);
      subText.style.animationDuration = `${total}s`;
      sub.classList.add("scroll");
      subCycleMs = Math.max(5000, total * 1000);
    };
    const setMsg = (text) => {
      subText.textContent = text || "";
      sub.classList.remove("scroll");
      measureMsg();
    };
    const subRO = typeof ResizeObserver === "function" ? new ResizeObserver(() => {
      if (dead) return;
      const before = subCycleMs;
      measureMsg();
      if (subCycleMs !== before && msgT) { clearTimeout(msgT); msgT = setTimeout(nextMsg, subCycleMs); }
    }) : null;
    if (subRO) subRO.observe(sub);

    // ── 第一層：左側遙測與工作站算力（可點擊戰術觸發器） ──
    const bars = {};
    const barRow = (key, label, tone, onActivate) => {
      const fill = h("i" + (tone ? "." + tone : "")), val = h("span.core-val", null, "—");
      bars[key] = { fill, val };
      return h("button.core-bar.core-tactical", {
        type: "button",
        title: `點擊開啟 ${label} 戰術工作台`,
        onclick: launcher(onActivate),
      },
        h("div.core-bar-top", null,
          h("span.core-tactical-lbl", null, label, h("em.core-tactical-cue", null, " ↗")),
          val),
        h("div.core-track", null, fill));
    };

    const shadowVal = h("b", null, "—");
    const wkBox = h("div.core-wks", null, h("p.core-legend", null, "讀取中…"));
    const wkBar = (label, frac, text, tip, tone) => h("div.core-bar", { title: tip },
      h("div.core-bar-top", null, h("span", null, label), h("span.core-val", null, text)),
      h("div.core-track", null, h("i" + (tone ? "." + tone : ""), { style: { width: Math.round(clamp(frac, 0, 1) * 100) + "%" } })));

    function stationResearch(p) {
      const count = p.burst_count ?? (p.burst || p.burst_mib ? 1 : 0);
      if (count && !["screen", "optimize"].includes(p.burst)) return `研究 ${count}`;
      const limit = p.screen_slots == null ? "" : `/${p.screen_slots}`;
      return `篩選 ${p.burst === "screen" ? count : 0}${limit}` +
        (p.burst === "optimize" ? `・調優 ${count}` : "");
    }

    function renderWorkers(data) {
      if (!data) return;
      const pool = data.pool || [], workers = Object.fromEntries((data.workers || []).map((w) => [w.id, w]));
      const restore = rememberFocus(wkBox);
      FX.clear(wkBox);
      if (!pool.length) wkBox.appendChild(h("p.core-legend", null, "沒有工作站資料"));
      pool.forEach((p) => {
        const w = workers[p.id] || {};
        const online = p.id === "local" || w.state === "ready";
        const stateTxt = p.id === "local" ? "本機" : dispatchLabel(w);
        const kids = [h("div.core-wk-head", null, h("i", { class: "core-dot " + (online && p.usable !== false ? "ok" : "bad") }),
          h("b", null, WK_NAME[p.id] || p.id), h("span", null, stateTxt + " ▸"))];
        if (p.live_free_mib !== null && p.live_free_mib !== undefined && p.total_mib) {
          const used = p.total_mib - p.live_free_mib;
          const floor = gib(p.free_floor_mib || 0) + " GiB";
          const floorText = p.screen_free_floor_mib != null && p.screen_free_floor_mib !== p.free_floor_mib
            ? `一般保留 ${floor}，篩選保留 ${p.screen_free_floor_mib} MiB` : `安全下限 ${floor}`;
          kids.push(wkBar("記憶體", used / p.total_mib, `${gib(used)}／${gib(p.total_mib)} GiB`,
            `即時可用 ${gib(p.live_free_mib)} GiB，${floorText}`,
            p.live_free_mib < (p.free_floor_mib || 0) ? "hot" : "cyan"));
        }
        const usedB = p.used_mib || 0, budget = p.budget_mib || 0;
        kids.push(wkBar("算力預算", budget ? usedB / budget : 0, `${gib(usedB)}／${gib(budget)} GiB`,
          `影子管道 ${p.shadow || 0} 條（${gib(p.shadow_mib || 0)} GiB）` + (p.burst_mib ? `；研究運算 ${gib(p.burst_mib)} GiB` : "；目前沒有研究運算") +
          `；總記憶體 ${gib(p.total_mib || 0)} GiB，保留 ${gib(p.reserve_mib || 0)} GiB` +
          (w.resource_limits ? `，每項工作上限為 CPU ${w.resource_limits.cpu_percent}%、記憶體 ${gib(w.resource_limits.memory_mib)} GiB` : ""), ""));
        kids.push(h("div.core-wk-foot", null, `影子 ${p.shadow || 0}・${stationResearch(p)}` +
          (w.resource_limits ? `・單項 CPU ≤${w.resource_limits.cpu_percent}%` : "")));
        wkBox.appendChild(h("button.core-wk.core-wk-btn", {
          type: "button", "data-focus-key": "worker:" + p.id,
          title: "點擊進入算力與診斷工作台",
          onclick: launcher(() => openModal("compute", { wkId: p.id })),
        }, ...kids));
      });
      restore?.(dockButtons.compute);
    }

    const svcBox = h("div.core-svcs");

    function autoForm(d) {
      const st = S.st || {}, gen = st.gen || {}, svcs = (S.ops && S.ops.services) || [];
      const pool = (S.wk && S.wk.pool) || [], workers = (S.wk && S.wk.workers) || [];
      const short = [], full = [];
      if (d.cause === "unreachable" && d.mode === "critical") short.push("連不上平台");
      svcs.filter((x) => x.state !== "ready" && x.state !== "running").forEach((x) => short.push(x.name + "不在就緒"));
      workers.filter(dispatchIssue).forEach((w) => short.push(`${WK_NAME[w.id] || w.id} ${dispatchLabel(w)}`));
      pool.filter((x) => x.usable === false).forEach((x) => short.push(x.id + "不可用"));
      if (gen.max_parallel && (gen.running || 0) >= gen.max_parallel) full.push("生成並行已滿");
      pool.forEach((x) => {
        if (x.budget_mib && (x.used_mib || 0) >= x.budget_mib) full.push(x.id + "算力已滿");
        if (x.live_free_mib !== null && x.live_free_mib !== undefined && x.live_free_mib < (x.free_floor_mib || 0)) full.push(x.id + "記憶體不足");
      });
      if (d.mode === "critical") return ["wave", "嚴重異常：" + (d.notes[0] || short.concat(full)[0] || statusText.textContent.replace(/^預警・|^嚴重・/, ""))];
      if (short.length || full.length) return ["arc", "服務" + (short.length ? "不足：" + short.join("、") : "滿載：" + full.join("、"))];
      if (d.mode !== "normal") return ["wave", "不穩定：" + (d.notes[0] || statusText.textContent.replace(/^預警・|^嚴重・/, ""))];
      return ["octa", "一切正常"];
    }

    function syncFormView() {
      form = previewForm || autoFormState.form;
      if (ui.modalOpen && ui.modalTab === "diagnostics") renderModalBody();
    }

    // ── 中心全息舞台 + 四象限環繞戰術節點 ──
    const pulseRing = h("div.core-pulse-ring", { "aria-hidden": "true" });
    let scanPulseUntil = 0;
    function triggerScanPulse(playAudio) {
      if (dead) return;
      scanPulseUntil = performance.now() + 950;
      pulseRing.classList.remove("active");
      void pulseRing.offsetWidth;
      pulseRing.classList.add("active");
      clearTimeout(pulseT);
      pulseT = setTimeout(() => { if (!dead) pulseRing.classList.remove("active"); }, 960);
      if (playAudio) triggerSoundFx("scan");
    }

    const canvas = h("canvas.core-canvas", {
      "aria-label": "系統核心三維示意圖（點擊觸發掃描脈衝並開啟核心全息檢視）",
      role: "button",
      tabIndex: 0,
      onclick: launcher(() => {
        if (dead) return;
        triggerScanPulse(true);
        if (ui.modalOpen && ui.modalTab === "diagnostics") closeModal();
        else openModal("diagnostics");
      }),
      onkeydown: (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault?.();
          triggerScanPulse(true);
          openModal("diagnostics");
        }
      },
    });

    const eq = h("div.core-eq", null, ...Array.from({ length: 16 }, () => h("i")));
    const ringInner = h("div.core-ring-inner.booting", null, h("i.h"), h("i.v"), h("i.d1"), h("i.d2"),
      ...[0, 90, 180, 270].map((a) => h("b.core-tri", { style: { transform: `rotate(${a}deg)` } })));
    bootT = setTimeout(() => { if (!dead) ringInner.classList.remove("booting"); }, 750);

    const stage = h("div.core-stage", null,
      h("div.core-ring-outer"), ringInner, pulseRing,
      canvas, eq,
      h("div.core-readout", null, h("div", null, h("span", null, "穩定度"), stabEl), h("div", null, h("span", null, "運轉強度"), loadEl)));

    const makeOrbitalNode = (quad, tag, title, tab) => {
      const metaEl = h("span.core-orbit-meta", null, "待命");
      const dotEl = h("i.core-orbit-dot");
      const btn = h("button.core-orbit-node." + quad, {
        type: "button",
        title: `開啟 ${title} 戰術模組`,
        onclick: launcher(() => openModal(tab)),
      },
        h("span.core-orbit-top", null, dotEl, h("span.core-orbit-tag", null, tag)),
        h("strong.core-orbit-title", null, title),
        metaEl);
      return { btn, metaEl, dotEl };
    };
    const orbMarket = makeOrbitalNode("nw", "MARKET & BRIDGE", "行情與接收", "market");
    const orbResearch = makeOrbitalNode("ne", "RESEARCH PIPELINE", "策略研究流", "research");
    const orbShadow = makeOrbitalNode("sw", "SHADOW & RISK", "影子與風控", "shadow");
    const orbCompute = makeOrbitalNode("se", "NODES & DIAGNOSTICS", "算力與服務", "compute");

    const arena = h("div.core-arena", null,
      h("div.core-orbit-row.top", null, orbMarket.btn, orbResearch.btn),
      h("div.core-stage-slot", null, stage),
      h("div.core-orbit-row.bot", null, orbShadow.btn, orbCompute.btn));

    const subBtn = h("button.core-sub-btn", {
      type: "button",
      title: "點擊展開事件日誌與告警流",
      onclick: launcher(openEvents),
    },
      h("div.core-subhead-row", null,
        h("p.core-subhead", null, "系統訊息解析"),
        h("span.core-sub-cue", null, "事件流 ▾")),
      sub);

    // ── 第二層：浮動戰術彈窗工作台（core-modal） ──
    const modalTabsWrap = h("div.core-modal-tabs", { role: "tablist" });
    const modalTabBtns = MODAL_TABS.map(([key, label]) => {
      const btn = h("button.core-modal-tab", {
        type: "button",
        role: "tab",
        onclick: () => {
          if (ui.modalTab === key) return;
          ui.modalTab = key;
          refreshDetails();
          morphModalWindow(renderModal);
        },
      }, label);
      modalTabsWrap.appendChild(btn);
      return { key, label, btn };
    });
    const modalBody = h("div.core-modal-body");
    const modalCloseBtn = h("button.core-modal-close", {
      type: "button",
      "aria-label": "關閉戰術工作台",
      onclick: () => closeModal(),
    }, "✕ 關閉");
    const modalWindow = h("div.core-window", {
      role: "dialog",
      "aria-modal": "true",
      "aria-label": "系統核心工作台",
      onclick: (e) => e.stopPropagation?.(),
    },
      h("i.core-cn.tl"), h("i.core-cn.tr"), h("i.core-cn.bl"), h("i.core-cn.br"),
      h("div.core-window-head", null,
        h("div.core-window-brand", null,
          h("span.core-window-kicker", null, "系統核心工作台"),
          h("span.core-proto-tag", null, "多層互動介面")),
        modalCloseBtn),
      modalTabsWrap,
      modalBody);
    const modalBackdrop = h("div.core-modal", {
      hidden: true,
      onclick: () => closeModal(),
    }, modalWindow);

    // ── 第二層 B：事件日誌與告警流抽屜（core-events） ──
    const eventsBody = h("div.core-events-body");
    let eventHeightAnimation = null;
    const eventFilterBtns = [["all", "全部"], ["warning", "預警"], ["critical", "嚴重"]].map(([key, label]) => {
      const btn = h("button.core-filter-btn", {
        type: "button",
        onclick: () => { if (key !== ui.eventFilter) renderEventsDrawer(key); },
      }, label);
      return { key, label, btn };
    });
    const eventsDrawer = h("div.core-events", {
      hidden: true,
      role: "dialog",
      "aria-label": "事件日誌與告警流",
    },
      h("i.core-cn.tl"), h("i.core-cn.tr"), h("i.core-cn.bl"), h("i.core-cn.br"),
      h("div.core-events-head", null,
        h("div", null,
          h("span.core-window-kicker", null, "EVENT STREAM // 事件日誌與告警流"),
          h("strong.core-events-title", null, "即時狀態與警告追蹤")),
        h("div.core-events-filters", null, ...eventFilterBtns.map((f) => f.btn)),
        h("button.core-modal-close", { type: "button", onclick: () => closeEvents() }, "✕ 關閉")),
      eventsBody);

    // ── 第二層 C：服務戰術檢視小頁（core-svc-modal） ──
    const svcInspectorBody = h("div.core-svc-inspector-body");
    const svcCloseBtn = h("button.core-modal-close", { type: "button", onclick: () => closeServiceInspector() }, "✕ 關閉");
    const svcInspector = h("div.core-svc-modal", {
      hidden: true,
      onclick: () => closeServiceInspector(),
    },
      h("div.core-svc-window", {
        role: "dialog",
        "aria-modal": "true",
        "aria-label": "服務戰術檢視",
        onclick: (e) => e.stopPropagation?.(),
      },
        h("i.core-cn.tl"), h("i.core-cn.tr"), h("i.core-cn.bl"), h("i.core-cn.br"),
        h("div.core-window-head", null,
          h("div.core-window-brand", null,
            h("span.core-window-kicker", null, "SERVICE TACTICAL INSPECTOR // 服務戰術檢視"),
            h("span.core-proto-tag", null, "服務狀態與最近日誌")),
          svcCloseBtn),
        svcInspectorBody));

    // ── 第四層：J.A.R.V.I.S. 助手側邊抽屜（core-agent） ──
    const agentFeed = h("div.core-agent-feed");
    const agentInput = h("input.core-agent-input", {
      type: "text",
      maxlength: 2000,
      placeholder: "輸入指令或問題（如 /help、/scan、算力狀況…）",
      "aria-label": "向系統助手發送訊息",
    });
    const agentSendBtn = h("button.core-agent-send", { type: "submit" }, "發送");
    const agentForm = h("form.core-agent-form", {
      onsubmit: (e) => {
        e.preventDefault?.();
        const text = (agentInput.value || "").trim();
        if (!text) return;
        agentInput.value = "";
        submitAgentPrompt(text);
      },
    }, agentInput, agentSendBtn);

    const AGENT_CHIPS = [
      "系統目前有什麼異常或待處理？",
      "各工作站算力狀況如何？",
      "帶我去策略生成與篩選",
      "解釋穩定度與幾何形態規則",
      "如何檢查 MT4 橋接？",
    ];
    const agentChipsWrap = h("div.core-agent-chips", null,
      ...AGENT_CHIPS.map((q) => h("button.core-agent-chip", {
        type: "button",
        onclick: () => submitAgentPrompt(q),
      }, q)));

    const agentDrawer = h("aside.core-agent", {
      hidden: true,
      "aria-label": "系統助手",
    },
      h("i.core-cn.tl"), h("i.core-cn.tr"), h("i.core-cn.bl"), h("i.core-cn.br"),
      h("div.core-agent-head", null,
        h("div.core-agent-id", null,
          h("span.core-agent-orb", null, h("i")),
          h("div", null,
            h("div.core-agent-name", null, "系統助手"),
            h("div.core-agent-badge", null, "系統狀態與內部管理"))),
        h("button.core-modal-close", { type: "button", onclick: () => closeAgent() }, "✕")),
      agentChipsWrap,
      agentFeed,
      agentForm);

    // ── 第三層：底部戰術指令列（Command Dock） ──
    const dockBadges = {};
    const dockButtons = {};
    const dockBtn = (id, label, onClick, badgeKey) => {
      const badge = badgeKey ? h("span.core-dock-badge", { hidden: true }, "0") : null;
      if (badgeKey) dockBadges[badgeKey] = badge;
      const btn = h("button.core-dock-btn", {
        type: "button",
        onclick: launcher(onClick),
      }, h("span", null, label), badge);
      dockButtons[id] = btn;
      return btn;
    };
    const agentWakeBtn = h("button.core-dock-jarvis", {
      type: "button",
      title: "開啟系統助手（快捷鍵 ⌘K / Ctrl+K 或 /）",
      onclick: launcher(toggleAgent),
    }, h("i.core-jarvis-dot"), h("span", null, "系統助手"), h("kbd", null, "⌘K"));

    const commandDock = h("div.core-dock", null,
      h("div.core-dock-group", null,
        dockBtn("overview", "總覽", () => openModal("overview")),
        dockBtn("market", "行情", () => openModal("market")),
        dockBtn("research", "研究流", () => openModal("research"), "pending"),
        dockBtn("shadow", "影子風控", () => openModal("shadow")),
        dockBtn("compute", "算力診斷", () => openModal("compute"), "svc"),
        dockBtn("diagnostics", "全息檢視", () => openModal("diagnostics")),
        dockBtn("events", "事件流", () => openEvents(), "alerts")),
      agentWakeBtn);

    // ── 全屏（保留原行為契約） ──
    const fsEl = () => document.fullscreenElement || document.webkitFullscreenElement;
    let pseudoFs = false, fsAttempt = 0;
    const cancelFsFallback = () => { fsAttempt++; clearTimeout(fsT); fsT = 0; };
    const exitFs = () => {
      cancelFsFallback();
      try { Promise.resolve((document.exitFullscreen || document.webkitExitFullscreen).call(document)).catch(() => {}); } catch (_) { /* 忽略 */ }
    };
    const paintFs = () => {
      const on = fsEl() === root || pseudoFs;
      fsBtn.textContent = on ? "✕ 退出全屏" : "⛶ 全屏";
      root.classList.toggle("is-fs", on);
      root.classList.toggle("pseudo-fs", pseudoFs);
    };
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
      fsT = setTimeout(fallback, 700);
      try { Promise.resolve(r.call(root)).catch(fallback); } catch (_) { fallback(); }
    } }, "⛶ 全屏");
    const onFs = () => {
      if (dead) return;
      const active = fsEl() === root;
      if (active) { cancelFsFallback(); pseudoFs = false; }
      paintFs();
    };

    // ── 根節點組裝（嚴格保留 root.className === "core-hud"） ──
    const legend = h("p.core-legend", { title: [THEMES.normal.tip, THEMES.warning.tip, THEMES.critical.tip].join("。") },
      "綠＝正常　黃＝需留意　紅＝嚴重異常");
    const scanOverlay = h("div.core-scan", { hidden: !crt });
    const crtBtn = h("button.core-crt-btn", {
      type: "button",
      "aria-label": "老舊顯示器橫紋",
      "aria-pressed": crt ? "true" : "false",
      title: "切換老舊顯示器橫紋與 CRT 閃爍效果",
      onclick: () => toggleCrt(),
    }, crt ? "橫紋：開" : "橫紋：關");

    const root = h("div.core-hud", { "data-mode": "normal", "data-crt": crt ? "on" : "off" },
      scanOverlay,
      h("header.core-head", null,
        h("div.core-head-l", null, statusDot, h("div", null, h("div.core-title", null, "系統核心"), h("div.core-tag", null, "即時遙測"))),
        h("div.core-head-r", null, clockEl, h("div.core-head-row", null, modeEl, crtBtn, fsBtn))),
      h("div.core-grid", null,
        panel("", h("div", null, plate("遙測"),
          barRow("gen", "策略生成", "", () => openModal("research", { stage: "gen" })),
          barRow("screen", "策略篩選", "cyan", () => openModal("research", { stage: "screen" })),
          barRow("tune", "策略調優", "cyan", () => openModal("research", { stage: "tune" })),
          barRow("svc", "服務", "deep", () => openModal("compute")),
          barRow("frozen", "已凍結策略", "", () => openModal("research", { stage: "frozen" }))),
          h("button.core-sec.core-tactical-sec", { type: "button", title: "點擊開啟影子與風控工作台", onclick: launcher(() => openModal("shadow")) },
            h("div.core-sec-t", null, "影子運行", h("em.core-tactical-cue", null, " ↗")),
            h("div.core-shadow", null, shadowVal)),
          h("button.core-sec.core-tactical-sec", { type: "button", title: "點擊開啟總覽控制台", onclick: launcher(() => openModal("overview")) },
            h("div.core-sec-t", null, "系統狀態", h("em.core-tactical-cue", null, " ↗")),
            h("div.core-status", null, h("i.core-ping"), statusText)),
          h("div.core-sec", null, plate("工作站算力"), wkBox)),
        h("section.core-center", null, arena,
          h("div.core-subbox", null, subBtn)),
        panel("", h("div", null, plate("服務"), svcBox),
          h("div.core-sec.core-sfx", null, h("span", null, "音效"), soundBtn),
          legend)),
      commandDock,
      h("footer.core-foot", null, h("span", null, "外匯研究系統・系統核心"), h("span.core-foot-r", null, h("span", null, "影子運行・模擬"), h("a", { href: "#/risk" }, "組合帳戶風控 ↗"))),
      modalBackdrop,
      eventsDrawer,
      svcInspector,
      agentDrawer);
    main.appendChild(root);

    function paintCrt() {
      crtBtn.textContent = crt ? "橫紋：開" : "橫紋：關";
      crtBtn.classList.toggle("off", !crt);
      crtBtn.setAttribute("aria-pressed", crt ? "true" : "false");
      scanOverlay.hidden = !crt;
      root.dataset.crt = crt ? "on" : "off";
    }
    function toggleCrt() {
      if (dead) return;
      crt = !crt;
      try { localStorage.setItem("fx.core.crt", crt ? "1" : "0"); } catch (_) { /* 忽略 */ }
      paintCrt();
      beep(crt ? 1040 : 560, 0.05);
      if (ui.modalOpen && ui.modalTab === "diagnostics") renderModalBody();
    }
    paintCrt();

    // ── 視窗開啟 / 關閉 / 渲染邏輯 ──
    function clearModalMorph() {
      clearTimeout(morphT);
      morphT = 0;
      modalWindow.classList.remove("is-morphing");
      modalBody.classList.remove("is-entering");
      modalWindow.style.width = "";
      modalWindow.style.height = "";
      modalWindow.style.transition = "";
      modalWindow.style.overflow = "";
    }
    function morphModalWindow(renderFn) {
      if (dead || !ui.modalOpen || reduced() || typeof modalWindow.getBoundingClientRect !== "function") {
        modalWindow.dataset.tab = ui.modalTab;
        renderFn();
        return;
      }
      const before = modalWindow.getBoundingClientRect();
      const prevW = before.width, prevH = before.height;
      clearModalMorph();
      modalWindow.style.transition = "none";
      modalWindow.style.width = "";
      modalWindow.style.height = "";
      modalWindow.dataset.tab = ui.modalTab;
      renderFn();
      const after = modalWindow.getBoundingClientRect();
      const nextW = after.width, nextH = after.height;
      if (Math.abs(nextW - prevW) > 1 || Math.abs(nextH - prevH) > 1) {
        modalWindow.style.width = prevW + "px";
        modalWindow.style.height = prevH + "px";
        modalWindow.style.overflow = "hidden";
        void modalWindow.offsetHeight;
        modalWindow.style.transition = "";
        modalWindow.classList.add("is-morphing");
        modalBody.classList.add("is-entering");
        modalWindow.style.width = nextW + "px";
        modalWindow.style.height = nextH + "px";
        morphT = setTimeout(() => {
          if (!dead) clearModalMorph();
        }, 360);
      } else {
        modalWindow.style.transition = "";
        modalBody.classList.add("is-entering");
        morphT = setTimeout(() => {
          if (!dead) modalBody.classList.remove("is-entering");
        }, 260);
      }
    }
    function availableControls(host) {
      return Array.from(host.querySelectorAll?.("button, a[href], input, select, textarea, [tabindex]") || [])
        .filter((el) => !el.disabled && el.tabIndex !== -1 && !el.closest("[hidden], [inert]") && el.getClientRects().length);
    }
    const focusKey = (el) => el.dataset?.focusKey || el.getAttribute?.("href") || el.getAttribute?.("aria-label") || el.textContent;
    function rememberFocus(host) {
      const control = document.activeElement;
      if (!control || !hasNode(host, control)) return null;
      const key = focusKey(control);
      return (fallback) => {
        const target = hasNode(host, control) && !control.disabled && !control.closest?.("[hidden], [inert]") ? control
          : availableControls(host).find((el) => el.tagName === control.tagName && focusKey(el) === key) || fallback;
        target?.focus?.({ preventScroll: true });
      };
    }
    // Pointer clicks on buttons do not give them focus in every browser.
    function launcher(action) {
      return (event) => {
        event?.currentTarget?.focus?.({ preventScroll: true });
        action();
      };
    }
    function showOverlay(layer) {
      const exiting = closingOverlays.get(layer);
      if (layer.hidden || exiting) overlayOpeners.set(layer, rememberFocus(root));
      if (exiting) {
        closingOverlays.delete(layer);
        if (!reduced()) exiting.forEach((animation) => animation.reverse());
      }
      layer.inert = false;
      layer.hidden = false;
    }

    function hideOverlay(layer, fallback) {
      if (layer.hidden || closingOverlays.has(layer)) return;
      layer.inert = true;
      const restore = overlayOpeners.get(layer);
      overlayOpeners.delete(layer);
      if (restore) restore(fallback);
      else fallback?.focus?.({ preventScroll: true });
      // Reverse only the entrance, leaving tab transitions and live content alone.
      const animations = reduced() ? [] : (layer.getAnimations?.({ subtree: true }) || [])
        .filter((animation) => overlayAnimations.has(animation.animationName) && animation.currentTime > 0);
      if (!animations.length) {
        layer.hidden = true;
        return;
      }
      closingOverlays.set(layer, animations);
      animations.forEach((animation) => animation.reverse());
      const finish = () => {
        if (closingOverlays.get(layer) !== animations) return;
        closingOverlays.delete(layer);
        layer.hidden = true;
        // Let display:none release the filled animations before a same-frame reopen.
        void layer.offsetWidth;
      };
      Promise.all(animations.map((animation) => animation.finished)).then(finish, finish);
    }

    function openModal(tab, opts) {
      if (dead) return;
      if (ui.agentOpen) closeAgent();
      if (ui.eventsOpen) closeEvents();
      if (ui.svcInspectorId) closeServiceInspector();
      const wasOpen = ui.modalOpen;
      ui.modalOpen = true;
      ui.modalTab = tab || "overview";
      refreshDetails();
      if (opts && opts.stage) ui.researchStage = opts.stage;
      if (opts && opts.wkId) ui.selectedWkId = opts.wkId;
      showOverlay(modalBackdrop);
      if (wasOpen) {
        morphModalWindow(renderModal);
      } else {
        clearModalMorph();
        modalWindow.dataset.tab = ui.modalTab;
        renderModal();
      }
      syncDockState();
      modalCloseBtn.focus?.({ preventScroll: true });
    }
    function closeModal() {
      ui.modalOpen = false;
      hideOverlay(modalBackdrop, dockButtons[ui.modalTab]);
      syncDockState();
    }
    function openEvents() {
      if (dead) return;
      ui.eventsOpen = true;
      showOverlay(eventsDrawer);
      renderEventsDrawer();
      syncDockState();
      eventFilterBtns.find((filter) => filter.key === ui.eventFilter).btn.focus?.({ preventScroll: true });
    }
    function closeEvents() {
      ui.eventsOpen = false;
      hideOverlay(eventsDrawer, dockButtons.events);
      syncDockState();
    }
    function openServiceInspector(svcId) {
      if (dead) return;
      if (ui.agentOpen) closeAgent();
      if (ui.eventsOpen) closeEvents();
      ui.svcInspectorId = svcId;
      showOverlay(svcInspector);
      refreshDetails();
      renderServiceInspector();
      svcCloseBtn.focus?.({ preventScroll: true });
    }
    function closeServiceInspector() {
      ui.svcInspectorId = null;
      hideOverlay(svcInspector, ui.modalOpen ? modalCloseBtn : dockButtons.compute);
    }
    function openAgent() {
      if (dead) return;
      ui.agentOpen = true;
      showOverlay(agentDrawer);
      if (!ui.agentMessages.length) {
        ui.agentMessages.push({
          role: "agent",
          title: "系統助手已就緒",
          badge: "待命",
          text: "可以查詢服務和工作站、排查異常，或指定要執行的管理操作。送出前會顯示目標與參數。",
          actions: [
            { label: "執行核心掃描", fn: () => submitAgentPrompt("/scan") },
            { label: "開啟總覽控制台", fn: () => openModal("overview") },
          ],
        });
        renderAgentFeed();
      }
      syncDockState();
      agentInput.focus?.({ preventScroll: true });
    }
    function closeAgent() {
      ui.agentOpen = false;
      hideOverlay(agentDrawer, agentWakeBtn);
      syncDockState();
    }
    function toggleAgent() {
      if (ui.agentOpen) closeAgent(); else openAgent();
    }

    function syncDockState() {
      Object.entries(dockButtons).forEach(([id, btn]) => {
        const active = id === "events" ? ui.eventsOpen : (ui.modalOpen && ui.modalTab === id);
        btn.classList.toggle("on", active);
      });
      agentWakeBtn.classList.toggle("on", ui.agentOpen);
    }

    function renderModal() {
      modalTabBtns.forEach(({ key, btn }) => {
        const active = key === ui.modalTab;
        btn.classList.toggle("on", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      renderModalBody();
    }

    function loadDetail(path, force) {
      const entry = details.get(path) || {};
      if (entry.pending || (!force && entry.at && Date.now() - entry.at < 15000)) return;
      entry.pending = true;
      details.set(path, entry);
      FX.get(path).then((data) => { entry.data = data; entry.error = ""; })
        .catch((error) => { entry.error = error.message || "讀取失敗"; })
        .finally(() => {
          entry.at = Date.now();
          entry.pending = false;
          if (dead) return;
          if (ui.svcInspectorId && path === logPath(ui.svcInspectorId)) renderServiceInspector();
          if (ui.modalOpen && ((ui.modalTab === "shadow" && path === guardPath) ||
                (ui.modalTab === "research" && path === inboxPath))) renderModalBody();
        });
    }
    const guardPath = "/api/operations/shadow-guard", inboxPath = "/api/inbox/summary";
    const PARAM_LABELS = { code: "策略", codes: "策略", id: "對象", mode: "模式", revision: "目前版本", version: "顯示版本",
      request_id: "請求編號", worker: "工作站", target: "目標", pipeline: "影子管道", enabled: "開啟", action: "動作" };
    const logPath = (id) => "/api/operations/service-log/" + encodeURIComponent(id);
    function refreshDetails(force) {
      if (ui.svcInspectorId) loadDetail(logPath(ui.svcInspectorId), force);
      if (ui.modalOpen && ui.modalTab === "shadow") loadDetail(guardPath, force);
      if (ui.modalOpen && ui.modalTab === "research") loadDetail(inboxPath, force);
    }
    const card = (label, value, note) => h("div.core-card", null, h("span.core-card-k", null, label),
      h("b.core-card-v.sm", null, value ?? "—"), note ? h("span.core-card-sub", null, note) : null);
    const detailPanel = (title, ...children) => h("div.core-mod-panel", null, h("div.core-mod-title", null, title), ...children);
    const showTime = (time) => time ? FX.fmtTime(time, "sec") : "尚無紀錄";
    const stateLabel = (value) => value ? (FX.stateLabel ? FX.stateLabel(value) : value) : "待取得";

    function renderModalBody() {
      if (!ui.modalOpen) return;
      const restore = rememberFocus(modalBody);
      drawModalBody();
      restore?.(modalCloseBtn);
    }
    function drawModalBody() {
      FX.clear(modalBody);
      const st = S.st || {}, ops = S.ops || {}, wk = S.wk || {};
      const gen = st.gen || {}, sc = st.screen || {}, tune = st.tune || {};
      const svcs = ops.services || [], deps = ops.dependencies || [];
      const pool = wk.pool || [], workers = wk.workers || [];

      if (ui.modalTab === "overview") {
        const svcOk = svcs.filter((s) => s.state === "ready" || s.state === "running").length;
        const wkOnline = pool.filter((p) => p.id === "local" || (workers.find((w) => w.id === p.id) || {}).state === "ready").length;
        const pendingTotal = (gen.awaiting || 0) + (gen.needs_you || 0);
        const shadowSvc = svcs.find((s) => s.id === "shadow");
        const pendingList = [];
        svcs.filter((s) => !["ready", "running"].includes(s.state)).forEach((s) => pendingList.push(s.name + "：" + (s.error_summary || s.detail || s.state)));
        if (ops.shadow_portfolio?.error) pendingList.push(portfolioFault + "：" + ops.shadow_portfolio.error);
        if (gen.awaiting) pendingList.push(`生成裁定待決：${gen.awaiting} 項策略（${gen.awaiting_questions || 0} 題）`);
        if (gen.needs_you) pendingList.push(`策略生成待處理：${gen.needs_you} 項`);
        if (gen.paused) pendingList.push(`生成隊列暫停：${gen.pause_reason || "額度或外部因素"}`);
        if (shadowSvc && shadowSvc.pause_summary) pendingList.push(`影子巡檢暫停：${shadowSvc.pause_summary}`);
        if (st.bridge && st.bridge.level === "warn") pendingList.push("MT4 行情橋接回報警告");

        modalBody.appendChild(h("div.core-mod-grid", null,
          h("div.core-card", null,
            h("span.core-card-k", null, "核心穩定度"),
            h("b.core-card-v", null, `${S.d.stability}%`),
            h("span.core-card-sub", null, THEMES[S.d.mode].label)),
          h("div.core-card", null,
            h("span.core-card-k", null, "運轉強度"),
            h("b.core-card-v", null, `${Math.round(S.d.load * 100)}%`),
            h("span.core-card-sub", null, `形態：${FORMS.find((f) => f[0] === form)?.[1] || form}`)),
          h("div.core-card", null,
            h("span.core-card-k", null, "核心服務就緒"),
            h("b.core-card-v", null, svcs.length ? `${svcOk} / ${svcs.length}` : "—"),
            h("span.core-card-sub", null, deps.length ? `依賴項目 ${deps.length} 項` : "讀取中")),
          h("div.core-card", null,
            h("span.core-card-k", null, "算力工作站"),
            h("b.core-card-v", null, pool.length ? `${wkOnline} / ${pool.length}` : "—"),
            h("span.core-card-sub", null, "派工就緒／全部節點"))));

        modalBody.appendChild(h("div.core-mod-panel", null,
          h("div.core-mod-title", null, "待裁定與優先留意項目"),
          pendingList.length
            ? h("ul.core-mod-list", null, ...pendingList.map((txt) => h("li", null, txt)))
            : h("p.core-mod-empty", null, !S.st || !S.ops ? "等待系統狀態…" : pendingTotal ? `尚有 ${pendingTotal} 項待處理` : "目前沒有生成待裁定或服務異常。"),
          h("div.core-mod-actions", null,
            h("a.core-deep-link", { href: "#/gen" }, "前往策略生成裁定 ↗"),
            h("button.core-action-btn", { type: "button", onclick: () => openModal("diagnostics") }, "檢視穩定度分解"))));

        modalBody.appendChild(h("div.core-mod-panel", null,
          h("div.core-mod-title", null, "全站模組快速跳轉矩陣"),
          h("div.core-route-grid", null,
            ...SITE_ROUTES.map((r) => h("a.core-nav-tile", { href: r.href },
              h("strong", null, r.label, h("span", null, " ↗")),
              h("span.core-nav-desc", null, r.desc))))));
        return;
      }

      if (ui.modalTab === "market") {
        const bridge = st.bridge || {}, cot = ops.cot_report || {};
        const sources = bridge.sources || [], relays = svcs.filter((s) => s.id.startsWith("relay-"));
        modalBody.appendChild(detailPanel("MT4 橋接與即時來源・" + (BRIDGE[bridge.level] || "待取得"),
          sources.length ? h("div.core-mod-grid", null, ...sources.map((src) =>
            card(src.server || src.id, src.state_label || src.state, [src.instance, src.session_status].filter(Boolean).join("・"))))
            : h("p.core-mod-empty", null, S.st ? "目前沒有回報中的行情來源。" : "正在讀取來源…")));
        modalBody.appendChild(detailPanel("SSH 行情轉接",
          relays.length ? h("div.core-mod-grid", null, ...relays.map((s) => card(s.name, stateLabel(s.state),
            [s.detail, s.last_success_utc && "最近成功 " + showTime(s.last_success_utc)].filter(Boolean).join("・"))))
            : h("p.core-mod-empty", null, "尚無轉接服務資料"),
          connectionPanel(true)));
        modalBody.appendChild(detailPanel("COT 持倉報告", h("div.core-mod-grid", null,
          card("查詢", stateLabel(cot.poll?.state)), card("同步", stateLabel(cot.sync?.state)),
          card("最近核實的報告日期", cot.latest_verified_release?.report_date), card("資料拉取", stateLabel(ops.pull?.state)))));
        modalBody.appendChild(h("div.core-mod-actions", null, h("a.core-deep-link", { href: "#/live" }, "前往實時接收頁 ↗"),
          h("a.core-deep-link", { href: "#/data" }, "前往歷史數據頁 ↗")));
        return;
      }

      if (ui.modalTab === "research") {
        const inbox = details.get(inboxPath) || {}, counts = inbox.data?.counts || {};
        const serviceProblem = inbox.data?.generation_service ? FX.generationProblem(inbox.data) : "";
        const countByStage = {
          inbox: counts.ideas == null ? "等待收件統計" : counts.ideas + " 個想法",
          gen: `運行 ${gen.running || 0}・排隊 ${gen.queued || 0}`,
          screen: `運行 ${sc.running || 0}・排隊 ${sc.queued || 0}`,
          tune: `運行 ${tune.running || 0}・排隊 ${tune.queued || 0}${tunePauseLabel(tune)}`,
          frozen: `${gen.frozen || 0}／${gen.total || 0}`,
        };
        modalBody.appendChild(h("div.core-pipe-flow", null,
          ...RESEARCH_STAGES.map((stg, idx) => h("button.core-pipe-node" + (ui.researchStage === stg.key ? ".on" : ""), {
            type: "button", "data-focus-key": "research-stage:" + stg.key,
            onclick: () => { ui.researchStage = stg.key; morphModalWindow(renderModalBody); },
          },
            h("span.core-pipe-idx", null, `0${idx + 1} // ${stg.en}`),
            h("strong", null, stg.title),
            h("span.core-pipe-stat", null, countByStage[stg.key])))));

        const curStage = RESEARCH_STAGES.find((s) => s.key === ui.researchStage) || RESEARCH_STAGES[1];
        const detailKids = [
          h("div.core-mod-title", null, `${curStage.title}（${curStage.en}）階段檢視`),
          h("p.core-mod-desc", null, curStage.desc),
        ];
        if (serviceProblem && ["inbox", "gen"].includes(curStage.key)) detailKids.push(h("p.core-mod-desc", { role: "status" }, serviceProblem));

        if (curStage.key === "gen") {
          detailKids.push(h("div.core-mod-grid", null,
            h("div.core-card", null, h("span.core-card-k", null, "並行任務"), h("b.core-card-v", null, `${gen.running || 0} / ${gen.max_parallel || 0}`)),
            h("div.core-card", null, h("span.core-card-k", null, "排隊中"), h("b.core-card-v", null, `${gen.queued || 0}`)),
            h("div.core-card", null, h("span.core-card-k", null, "待裁定／處理"), h("b.core-card-v", null, `${(gen.awaiting || 0) + (gen.needs_you || 0)}`)),
            h("div.core-card", null, h("span.core-card-k", null, "佇列狀態"), h("b.core-card-v.sm", null, serviceProblem || inbox.error ? "等待更新" : gen.paused ? "已暫停" : "正常運行"))));
        } else if (curStage.key === "screen") {
          const active = sc.active || [];
          detailKids.push(active.length
            ? h("ul.core-mod-list", null, ...active.map((a) => {
              const p = a.progress_detail && a.progress_detail.total ? ` (${a.progress_detail.completed || 0}/${a.progress_detail.total})` : "";
              return h("li", null, `${a.name || a.code}：${a.progress || a.message || a.state || "運行中"}${p}`);
            }))
            : h("p.core-mod-empty", null, "目前沒有執行中的篩選任務；可在策略篩選頁啟動新批次或檢視歷史篩選矩陣。"));
        } else if (curStage.key === "tune") {
          const active = tune.active || [];
          detailKids.push(active.length
            ? h("ul.core-mod-list", null, ...active.map((a) => h("li", null,
              `${a.name || a.strategy}：${tuneStatus(a)}`)))
            : h("p.core-mod-empty", null, "目前沒有執行中的參數調優任務。"));
        } else if (curStage.key === "frozen") {
          detailKids.push(h("div.core-mod-grid", null,
            h("div.core-card", null, h("span.core-card-k", null, "已凍結策略"), h("b.core-card-v", null, `${gen.frozen || 0}`)),
            h("div.core-card", null, h("span.core-card-k", null, "策略總庫"), h("b.core-card-v", null, `${gen.total || 0}`))));
        } else {
          detailKids.push(h("div.core-mod-grid", null, card("來源檔案", counts.files), card("群組", counts.groups),
            card("想法", counts.ideas), card("重複", counts.duplicates)),
            h("p.core-mod-desc", null, inbox.error || ("上次掃描 " + showTime(inbox.data?.scanned_at))));
        }

        detailKids.push(h("div.core-mod-actions", null,
          ...(curStage.key === "tune" ? (tune.active || []).filter((a) => a.strategy).map((a) =>
            h("a.core-deep-link", { href: "#/strategies/" + encodeURIComponent(a.strategy) }, a.name || a.strategy)) : []),
          h("a.core-deep-link", { href: curStage.href }, `前往 ${curStage.title} ↗`),
          h("a.core-deep-link", { href: "#/runs" }, "回測列表 ↗")));
        modalBody.appendChild(h("div.core-mod-panel", null, ...detailKids));
        return;
      }

      if (ui.modalTab === "shadow") {
        const entry = details.get(guardPath) || {}, account = entry.data || {};
        const members = Object.entries(account.included || {});
        const current = RISK_MODES.find((m) => m.key === account.mode);
        modalBody.appendChild(h("div.core-mod-grid", null,
          card("組合模擬淨值（美元）", account.equity == null ? null : FX.num(account.equity, 2)),
          card("納入影子管道", account.revision == null ? null : members.filter(([, on]) => on).length),
          card("模擬持倉", account.open_positions), card("最近觀測", showTime(account.observed_at))));
        modalBody.appendChild(detailPanel("組合模擬帳戶的人工護欄",
          h("p.core-mod-desc", null, "模式作用於此組合的新增風險。減倉、平倉與保護性出場會繼續處理。"),
          h("div.core-risk-pills", null, ...RISK_MODES.map((m) =>
            h("button.core-risk-pill" + (m.key === account.mode ? ".on." + m.tone : ""), {
              type: "button", "aria-pressed": String(m.key === account.mode),
              disabled: ui.guardBusy || !canChangeGuard(m, account.revision),
              onclick: () => changeGuard(m, account.revision),
            }, m.label))),
          h("p.core-mod-desc", { role: "status" }, account.enabled === false ? "組合帳戶已停用" :
            current ? "目前人工模式：" + current.label + "。" + current.desc : "等待帳戶確認模式…"),
          entry.error ? h("p.core-mod-desc", { role: "alert" }, "無法更新帳戶狀態：" + entry.error) : null,
          account.error ? h("p.core-mod-desc", { role: "alert" }, "巡檢資料異常：" + account.error) : null,
          h("p.core-mod-desc", null, account.revision == null ? "" :
            "自動護欄：" + (account.halted ? "已停入場" : account.daily_locked ? "當日已鎖定" :
              account.ready ? "監控中" : "等待來源就緒")),
          ui.guardNotice ? h("p.core-mod-desc", { role: "status" }, ui.guardNotice) : null));
        modalBody.appendChild(detailPanel("影子來源", members.length ? h("ul.core-mod-list", null,
          ...members.map(([id, on]) => h("li", null, h("a.core-deep-link.sm", { href: "#/shadow/" + encodeURIComponent(id) }, id), on ? " 已納入" : " 已排除")))
          : h("p.core-mod-empty", null, "尚無來源紀錄")));
        modalBody.appendChild(h("div.core-mod-actions", null, h("a.core-deep-link", { href: "#/shadow" }, "前往影子運行頁 ↗"),
          h("a.core-deep-link", { href: "#/risk" }, "前往帳戶風控頁 ↗")));
        return;
      }

      if (ui.modalTab === "compute") {
        modalBody.appendChild(h("div.core-mod-panel", null,
          h("div.core-mod-title", null, "算力節點叢集狀態"),
          pool.length
            ? h("div.core-mod-grid", null, ...pool.map((p) => {
              const w = workers.find((x) => x.id === p.id) || {};
              const selected = ui.selectedWkId === p.id;
              return h("div.core-card" + (selected ? ".is-selected" : ""), null,
                h("span.core-card-k", null, WK_NAME[p.id] || p.id),
                h("b.core-card-v.sm", null, p.id === "local" ? "本機運行" : dispatchLabel(w)),
                h("span.core-card-sub", null, `算力 ${gib(p.used_mib)}/${gib(p.budget_mib)} GiB・影子 ${p.shadow || 0}・${stationResearch(p)}` +
                  (p.live_free_mib != null ? `・可用記憶體 ${gib(p.live_free_mib)} GiB` : "")));
            }))
            : h("p.core-mod-empty", null, "尚無工作站資料")));

        modalBody.appendChild(h("div.core-mod-panel", null,
          h("div.core-mod-title", null, "受控服務快速檢視"),
          svcs.length
            ? h("div.core-svc-chips", null, ...svcs.map((s) => {
              const ok = s.state === "ready" || s.state === "running";
              return h("button.core-svc-chip", {
                type: "button", "data-focus-key": "inspect-service:" + s.id,
                onclick: launcher(() => openServiceInspector(s.id)),
              }, h("i", { class: "core-dot " + (ok ? "ok" : "bad") }), h("span", null, s.name));
            }))
            : h("p.core-mod-empty", null, "讀取服務中…")));

        modalBody.appendChild(detailPanel("系統連線檢查", connectionPanel(false)));
        return;
      }

      if (ui.modalTab === "diagnostics") {
        const genRatio = gen.max_parallel ? (gen.running || 0) / gen.max_parallel : 0;
        const scRatio = clamp((sc.running || 0) / 2, 0, 1);
        const tuneRatio = clamp(tune.running || 0, 0, 1);

        modalBody.appendChild(h("div.core-mod-two", null,
          h("div.core-mod-panel", null,
            h("div.core-mod-title", null, `穩定度構成明細（目前 ${S.d.stability}%）`),
            S.d.breakdown.length
              ? h("ul.core-mod-list", null, ...S.d.breakdown.map((line) => h("li", null, line)))
              : h("p.core-mod-empty", null, "無扣分項，基礎穩定度 100%")),
          h("div.core-mod-panel", null,
            h("div.core-mod-title", null, `運轉強度公式（目前 ${Math.round(S.d.load * 100)}%）`),
            h("p.core-mod-desc", null, "公式：clamp(生成並行比例 × 0.6 + 篩選執行 × 0.5 + 調優執行 × 0.4, 0, 1)"),
            h("div.core-kv", null,
              h("span", null, "生成權重項 (×0.6)"), h("b", null, `${Math.round(genRatio * 60)}%`),
              h("span", null, "篩選權重項 (×0.5)"), h("b", null, `${Math.round(scRatio * 50)}%`),
              h("span", null, "調優權重項 (×0.4)"), h("b", null, `${Math.round(tuneRatio * 40)}%`)))));

        modalBody.appendChild(h("div.core-mod-panel", null,
          h("div.core-mod-title", null, "全息幾何形態預覽與自適應控制"),
          h("p.core-mod-desc", null, previewForm
            ? `預覽檢視：${FORM_RULE[previewForm]}（自動判定：${autoFormState.why}）`
            : `系統自動判定：${autoFormState.why}`),
          h("div.core-diag-forms", null,
            h("button.core-action-btn" + (previewForm === null ? ".on" : ""), {
              type: "button", "aria-pressed": String(previewForm === null),
              onclick: () => { previewForm = null; syncFormView(); beep(520, 0.06); },
            }, "自動跟隨"),
            ...FORMS.map(([k, lbl]) => h("button.core-action-btn" + (previewForm === k ? ".on" : ""), {
              type: "button", title: FORM_RULE[k], "aria-pressed": String(previewForm === k),
              onclick: () => { previewForm = k; syncFormView(); beep(680, 0.06); },
            }, `預覽：${lbl}`)))));

        modalBody.appendChild(h("div.core-mod-panel", null,
          h("div.core-mod-title", null, "HUD 音效合成器測試面板"),
          h("p.core-mod-desc", null, sound ? "目前音效為「開啟」狀態，可直接測試系統合成音。" : "目前音效為「關閉」狀態，請先於右側面板開啟音效再試聽。"),
          h("div.core-mod-actions", null,
            h("button.core-action-btn", { type: "button", onclick: () => triggerSoundFx("boot") }, "♪ 測試開機音"),
            h("button.core-action-btn", { type: "button", onclick: () => triggerSoundFx("warn") }, "♪ 測試預警音"),
            h("button.core-action-btn", { type: "button", onclick: () => triggerSoundFx("confirm") }, "♪ 測試確認音"),
            h("button.core-action-btn" + (crt ? ".on" : ".ghost"), { type: "button", "data-focus-key": "diagnostic-crt", onclick: () => toggleCrt() }, crt ? "▣ 顯示器橫紋：開" : "▢ 顯示器橫紋：關"))));
      }
    }

    function connectionLines(report, workersOnly) {
      return (report?.results || []).filter((r) => !workersOnly || r.id.startsWith("worker:")).map((r) =>
        r.name + "・" + (r.ok === true ? "通過" : r.ok === false ? "失敗" : "未啟用") +
        (r.ms == null ? "" : "・" + r.ms + " ms") + "　" + (r.detail || ""));
    }
    function connectionPanel(workersOnly) {
      const lines = connectionLines(ui.connection, workersOnly);
      return h("div", null, h("div.core-mod-actions", null, h("button.core-action-btn", {
        type: "button", disabled: ui.scanning, onclick: () => runConnectionCheck().catch(() => {}),
      }, ui.scanning ? "檢查進行中…" : "執行連線檢查")),
      ui.connectionError ? h("p.core-mod-desc", { role: "alert" }, ui.connectionError) : null,
      ui.connection ? h("p.core-mod-desc", null, "檢查時間 " + showTime(ui.connection.checked_at)) : null,
      h("pre.core-terminal", null, lines.join("\n") || (ui.scanning ? "等待各項探測回報…" : "尚未執行檢查")));
    }
    function runConnectionCheck() {
      if (scanRequest) return scanRequest;
      ui.scanning = true;
      ui.connectionError = "";
      renderModalBody();
      scanRequest = FX.post("/api/operations/connectivity", {}).then((report) => {
        if (!dead) ui.connection = report;
        return report;
      }).catch((err) => {
        if (!dead) ui.connectionError = "連線檢查失敗：" + err.message;
        throw err;
      }).finally(() => {
        scanRequest = null;
        ui.scanning = false;
        if (!dead) renderModalBody();
      });
      return scanRequest;
    }
    function canChangeGuard(mode, revision) {
      const entry = details.get(guardPath), account = entry?.data;
      if (entry?.error || account?.enabled !== true || !Number.isSafeInteger(revision) ||
          revision < 0 || revision !== account.revision) return false;
      const current = RISK_MODES.findIndex((m) => m.key === account.mode), next = RISK_MODES.indexOf(mode);
      return current >= 0 && next >= 0 && next !== current && (!account.error || next > current);
    }
    async function changeGuard(mode, revision) {
      if (ui.guardBusy || dead || !canChangeGuard(mode, revision)) return;
      ui.guardBusy = true;
      ui.guardNotice = "";
      renderModalBody();
      const body = { mode: mode.key, revision };
      try {
        if (!await FX.confirmCoreAction("組合模擬帳戶・" + mode.label, guardPath, body) || dead) return;
        if (!canChangeGuard(mode, revision)) { ui.guardNotice = "帳戶狀態已更新，請重新確認。"; return; }
        const data = await FX.post(guardPath, body);
        if (dead) return;
        details.set(guardPath, { data, at: Date.now() });
        ui.guardNotice = "帳戶已套用 " + mode.label;
      } catch (error) {
        ui.guardNotice = error.message;
      } finally {
        ui.guardBusy = false;
        if (!dead) { refreshDetails(true); renderModalBody(); }
      }
    }

    function renderEventsDrawer(filter = ui.eventFilter) {
      const restore = rememberFocus(eventsBody);
      const resizing = filter !== ui.eventFilter || eventHeightAnimation?.playState === "running";
      // Capture the displayed height before releasing an in-flight resize to measure the new content.
      const fromHeight = resizing && !reduced() && typeof eventsDrawer.animate === "function"
        ? eventsDrawer.offsetHeight : 0;
      eventHeightAnimation?.cancel();
      eventHeightAnimation = null;
      ui.eventFilter = filter;
      eventFilterBtns.forEach(({ key, btn }) => {
        const selected = key === filter;
        btn.classList.toggle("on", selected);
        btn.setAttribute("aria-pressed", String(selected));
      });
      FX.clear(eventsBody);
      const all = buildEvents(S.st, S.ops, S.wk, S.unreachable);
      const filtered = filter === "all" ? all : all.filter((ev) => ev.level === filter);
      if (!filtered.length) {
        eventsBody.appendChild(h("p.core-mod-empty", null, "此篩選條件下目前沒有事件紀錄。"));
      }
      filtered.forEach((ev) => {
        const lvlLabel = ev.level === "critical" ? "嚴重" : ev.level === "warning" ? "預警" : "正常";
        const eventKey = [ev.source, ev.svcId || ev.wkId || ev.title].join(":");
        eventsBody.appendChild(h("div.core-event-item." + ev.level, null,
          h("div.core-event-top", null,
            h("span.core-event-badge." + ev.level, null, lvlLabel),
            h("span.core-event-src", null, ev.source),
            h("strong", null, ev.title)),
          h("p.core-event-detail", null, ev.detail),
          h("div.core-event-acts", null,
            ev.svcId
              ? h("button.core-action-btn.sm", { type: "button", "data-focus-key": eventKey, onclick: () => { closeEvents(); openServiceInspector(ev.svcId); } }, "檢視服務")
              : ev.tab
                ? h("button.core-action-btn.sm", { type: "button", "data-focus-key": eventKey, onclick: () => { closeEvents(); openModal(ev.tab, { stage: ev.stage, wkId: ev.wkId }); } }, "開啟工作台")
                : null,
            ev.href ? h("a.core-deep-link.sm", { href: ev.href, "data-focus-key": eventKey }, "前往頁面 ↗") : null)));
      });
      if (fromHeight) {
        const toHeight = eventsDrawer.offsetHeight;
        if (fromHeight !== toHeight) {
          eventHeightAnimation = eventsDrawer.animate(
            [{ height: fromHeight + "px" }, { height: toHeight + "px" }],
            { duration: 260, easing: "ease-in-out" });
        }
      }
      restore?.(eventFilterBtns.find((f) => f.key === filter).btn);
    }

    function renderServiceInspector() {
      const restore = rememberFocus(svcInspectorBody);
      drawServiceInspector();
      restore?.(svcCloseBtn);
    }
    function drawServiceInspector() {
      FX.clear(svcInspectorBody);
      const svcs = (S.ops && S.ops.services) || [];
      const deps = (S.ops && S.ops.dependencies) || [];
      const s = svcs.find((x) => x.id === ui.svcInspectorId);
      if (!s) {
        svcInspectorBody.appendChild(h("p.core-mod-empty", null, "找不到此服務的即時資料。"));
        return;
      }
      const ok = s.state === "ready" || s.state === "running";
      svcInspectorBody.appendChild(h("div.core-svc-hero", null,
        h("div.core-svc-hero-l", null,
          h("i", { class: "core-dot " + (ok ? "ok" : "bad") }),
          h("div", null,
            h("strong", null, s.name),
            h("span", null, `狀態：${stateLabel(s.state)}`))),
        h("span.core-proto-pill", null, stateLabel(s.state))));

      svcInspectorBody.appendChild(h("div.core-mod-panel", null,
        h("div.core-mod-title", null, "服務即時遙測明細"),
        h("div.core-kv", null,
          h("span", null, "狀態說明"), h("b", null, s.detail || s.state || "—"),
          h("span", null, "最近成功回報"), h("b", null, showTime(s.last_success_utc)),
          h("span", null, "成功定義"), h("b", null, s.success_meaning || "—"),
          s.pause_summary ? h("span", null, "暫停摘要") : null,
          s.pause_summary ? h("b", null, s.pause_summary) : null,
          s.error_summary ? h("span", null, "異常摘要") : null,
          s.error_summary ? h("b", null, s.error_summary) : null)));

      if (s.heartbeat_state || s.heartbeat_age_s != null) svcInspectorBody.appendChild(detailPanel("最近心跳",
        h("p.core-mod-desc", null, [s.heartbeat_state, s.heartbeat_age_s == null ? "" : s.heartbeat_age_s + " 秒前",
          s.source_server].filter(Boolean).join("・"))));
      if (deps.length) svcInspectorBody.appendChild(detailPanel("全平台依賴",
        h("div.core-dep-row", null, ...deps.map((dep) => h("span.core-dep-chip." +
          (["available", "ready"].includes(dep.state) ? "ok" : "bad"), null, (dep.name || dep.id) + "・" + stateLabel(dep.state))))));
      const entry = details.get(logPath(s.id)) || {}, streams = entry.data?.streams;
      svcInspectorBody.appendChild(detailPanel("服務日誌",
        entry.error ? h("p.core-mod-desc", { role: "alert" }, "無法更新日誌：" + entry.error) : null,
        ...(streams ? Object.entries(streams).map(([key, log]) => h("div", null,
          h("p.core-mod-desc", null, (key === "err" ? "標準錯誤" : "標準輸出") +
            (log.updated ? "・" + showTime(log.updated) : "")),
          h("pre.core-terminal", null, log.lines?.join("\n") ||
            ({ missing: "尚無日誌檔", unavailable: "無法讀取日誌" }[log.state] || "尚無日誌內容")))) :
          [h("p.core-mod-empty", null, entry.error ? "尚無可顯示的日誌" : "正在讀取日誌…")]),
        h("button.core-action-btn", { type: "button", disabled: entry.pending,
          onclick: () => { loadDetail(logPath(s.id), true); renderServiceInspector(); } }, "更新日誌")));

      svcInspectorBody.appendChild(h("div.core-mod-actions", null,
        h("a.core-deep-link", { href: "#/system" }, "前往完整系統頁 ↗"),
        h("button.core-action-btn", { type: "button", onclick: () => { closeServiceInspector(); openModal("compute"); } }, "在算力與診斷中查看"),
        h("button.core-action-btn.ghost", { type: "button", onclick: () => closeServiceInspector() }, "關閉小頁")));
    }

    function openManagedForm(href) {
      if (dead || !/^#\/(?:[\w/%?.=,:-]*)$/.test(href)) return;
      if (managedForm) managedForm.remove();
      const dlg = h("dialog.core-managed", { "aria-label": "內部管理表單" });
      const close = () => { dlg.close(); dlg.remove(); managedForm = null; agentInput.focus?.(); };
      dlg.addEventListener("cancel", (e) => { e.preventDefault(); close(); });
      dlg.append(h("div.core-managed-head", null, h("strong", null, "內部管理表單"),
        h("button.btn", { type: "button", onclick: close }, "返回助手")),
        h("iframe", { title: "控制台原有管理表單", src: "/?core-workbench=1" + href }));
      root.appendChild(dlg);
      managedForm = dlg;
      dlg.showModal();
    }
    function proposalActions(msg, proposal) {
      if (!proposal) return;
      if (proposal.kind === "open") { msg.actions = [{ label: "開啟頁面 ↗", href: proposal.href }]; return; }
      if (proposal.kind === "form") {
        msg.actions = [{ label: "開啟管理表單", fn: () => openManagedForm(proposal.href) }]; return;
      }
      if (proposal.kind !== "confirm") return;
      msg.badge = "待確認";
      // 只顯示白話的操作與參數；原始請求內容收在「詳情」。
      const bodyLines = Object.entries(proposal.body || {}).filter(([k, v]) => k !== "expected" && v !== null && v !== undefined && v !== "")
        .map(([k, v]) => "・" + (PARAM_LABELS[k] || k) + "：" + (typeof v === "object" ? JSON.stringify(v) : String(v)));
      msg.params = [proposal.label, ...bodyLines].join("\n");
      msg.paramsRaw = JSON.stringify(proposal.body ?? {}, null, 2);
      const batch = /^\/api\/batches\/([^/]+)\/(pause|resume|cancel)$/.exec(proposal.path);
      const confirmLabel = proposal.path === "/api/shadow/_auto" ? "確認整庫建立並指派" : "確認執行";
      const systemPage = { label: "查看系統頁批次控制 ↗", href: "#/system" };

      function showBatchResult(result, error) {
        const receipt = result?.receipt, row = result?.batch, latest = row?.control_receipt;
        const { request_id: requestId, version } = proposal.body;
        const batchId = decodeURIComponent(batch[1]), action = batch[2];
        const item = { batchId, action, version, receipt };
        const stepList = (steps) => Array.isArray(steps) && steps.every((s) => typeof s === "string" && s);
        const matches = (proposal.target == null || proposal.target === batchId) &&
          FX.batchReceiptMatches(requestId, item, row?.id) &&
          (receipt.round == null || row?.round == null || receipt.round === row.round) &&
          stepList(receipt.completed_steps) && stepList(receipt.pending_steps);
        msg.receipt = result == null ? "" : JSON.stringify(result, null, 2);
        msg.text = result?.message || result?.error || error?.message || "批次控制尚未取得可核實的收條。";
        if (matches && !error && result.ok === true && receipt.state === "complete" && !receipt.pending_steps.length) {
          msg.badge = "已完成";
          return;
        }
        msg.actions = [systemPage];
        msg.badge = "請核對收條";
        if (!matches) return;
        const describe = (steps) => steps.map(FX.batchStepLabel).join("、") || "無";
        msg.text += "\n已完成：" + describe(receipt.completed_steps) + "\n待處理：" + describe(receipt.pending_steps);
        if (receipt.failed_step) msg.text += "\n失敗步驟：" + FX.batchStepLabel(receipt.failed_step);
        if ((error && error.status !== 409) || !["pending", "partial"].includes(receipt.state) || result.ok !== false ||
            !FX.validPendingBatchReceipt(requestId, item, row?.id) || row?.stale ||
            ["stale", "fault", "unknown"].includes(row?.freshness) || row?.control?.available === false) return;
        if (latest && (!FX.validPendingBatchReceipt(requestId, { ...item, receipt: { ...receipt, ...latest } }, row.id) ||
            (latest.round != null && row.round != null && latest.round !== row.round) ||
            (latest.state != null && latest.state !== receipt.state) ||
            ["completed_steps", "pending_steps"].some((key) => latest[key] != null &&
              JSON.stringify(latest[key]) !== JSON.stringify(receipt[key])))) return;
        msg.badge = "部分完成";
        offer(true);
      }
      function offer(retry) {
        function consume() {
          if (dead || msg.actions !== actions || !ui.agentMessages.includes(msg)) return false;
          msg.actions = [];
          return true;
        }
        const actions = [{ label: retry ? "確認續做未完成步驟" : confirmLabel, fn: async () => {
          if (!consume()) return;
          msg.badge = "執行中";
          renderAgentFeed();
          try {
            const isProbe = proposal.path === "/api/operations/connectivity";
            const result = isProbe ? await runConnectionCheck() : await FX.post(proposal.path, proposal.body);
            if (dead) return;
            if (batch) showBatchResult(result);
            else {
              msg.badge = isProbe && result.ok === false ? "有項目未通過" : "已收到回覆";
              msg.text = isProbe ? connectionLines(result, false).join("\n") :
                (result.message || "控制台已回覆「" + proposal.label + "」。");
              if (!isProbe) msg.receipt = JSON.stringify(result, null, 2);
              if (proposal.path === guardPath) details.set(guardPath, { data: result, at: Date.now() });
            }
            refreshDetails(true);
          } catch (err) {
            if (dead) return;
            if (batch) showBatchResult(err.body, err);
            else { msg.badge = "失敗"; msg.text = err.message || "控制台未回覆"; }
          }
          renderAgentFeed();
        } }, { label: retry ? "取消續做" : "取消", fn: () => {
          if (!consume()) return;
          msg.badge = retry ? "已取消續做" : "已取消";
          if (retry) msg.actions = [systemPage];
          else msg.text = "已取消這次操作。";
          renderAgentFeed();
        } }];
        msg.actions = actions;
      }
      offer(false);
    }
    async function submitAgentPrompt(text) {
      if (dead || ui.agentBusy) return;
      if (!ui.agentOpen) openAgent();
      const history = ui.agentMessages.filter((m) => m.role === "user" || m.history).slice(-6).map((m) =>
        ({ role: m.role, text: m.text.slice(0, 1000) }));
      const msg = { role: "agent", title: "系統助手", text: "正在讀取系統狀態…", history: true };
      ui.agentMessages.push({ role: "user", text }, msg);
      if (ui.agentMessages.length > 30) ui.agentMessages = ui.agentMessages.slice(-30);
      ui.agentBusy = true; agentSendBtn.disabled = true; agentInput.disabled = true;
      renderAgentFeed();
      try {
        const cmd = text.trim();
        if (cmd === "/help") {
          msg.text = "輸入系統問題或指定的管理操作。/scan 提出連線檢查，/open 可開啟總覽、行情、研究、影子、算力或全息工作台。";
        } else if (cmd === "/scan") {
          msg.text = "檢查本機、已登記的工作站和外部資料服務的連線。";
          proposalActions(msg, { kind: "confirm", path: "/api/operations/connectivity", label: "系統連線檢查", body: {} });
        } else if (cmd.startsWith("/open ")) {
          const name = cmd.slice(6).trim().toLowerCase();
          const key = ({ "總覽": "overview", "行情": "market", "研究": "research", "影子": "shadow",
            "算力": "compute", "全息": "diagnostics" })[name] || name;
          if (MODAL_TABS.some(([k]) => k === key)) { openModal(key); msg.text = "已開啟工作台。"; }
          else msg.text = "找不到這個工作台。輸入 /help 可查看名稱。";
        } else {
          const response = await FX.post("/api/operations/assistant", { question: text, history });
          if (dead) return;
          msg.text = response.answer;
          proposalActions(msg, response.proposal);
        }
      } catch (err) { msg.text = "助手暫時無法完成這次查詢。" + (err.message || ""); }
      finally {
        ui.agentBusy = false;
        if (!dead) {
          agentSendBtn.disabled = false; agentInput.disabled = false; renderAgentFeed();
          if (ui.agentOpen && !ui.modalOpen) agentInput.focus?.();
        }
      }
    }

    function renderAgentFeed() {
      FX.clear(agentFeed);
      ui.agentMessages.forEach((msg) => {
        if (msg.role === "user") {
          agentFeed.appendChild(h("div.core-agent-msg.user", null, h("span", null, msg.text)));
          return;
        }
        const acts = (msg.actions || []).length
          ? h("div.core-agent-acts", null, ...msg.actions.map((a) => a.href
            ? h("a.core-deep-link.sm", { href: a.href }, a.label)
            : h("button.core-action-btn.sm", { type: "button", onclick: a.fn }, a.label)))
          : null;
        agentFeed.appendChild(h("div.core-agent-msg.agent", null,
          h("div.core-agent-card-head", null,
            h("strong", null, msg.title),
            msg.badge ? h("span.core-proto-pill", null, msg.badge) : null),
          h("p", null, msg.text),
          msg.params ? h("pre.core-agent-params", null, msg.params) : null,
          msg.paramsRaw ? h("details", null, h("summary", null, "詳情"), h("pre.core-agent-params", null, msg.paramsRaw)) : null,
          msg.receipt ? h("details", null, h("summary", null, "詳情：控制台回覆"), h("pre.core-agent-params", null, msg.receipt)) : null,
          acts));
      });
      if (typeof agentFeed.scrollTop === "number" && typeof agentFeed.scrollHeight === "number") {
        agentFeed.scrollTop = agentFeed.scrollHeight;
      }
    }

    // ── 鍵盤快速鍵管理（含完整 destroy 清理） ──
    const onKey = (e) => {
      if (dead || !e || e.defaultPrevented || managedForm || document.querySelector?.("dialog.core-review[open]")) return;
      const topLayer = ui.agentOpen ? agentDrawer : ui.eventsOpen ? eventsDrawer :
        ui.svcInspectorId ? svcInspector : ui.modalOpen ? modalBackdrop : null;
      if (e.key === "Tab" && topLayer) {
        const controls = availableControls(topLayer);
        const first = controls[0], last = controls.at(-1);
        const active = document.activeElement;
        if (first && (!hasNode(topLayer, active) || active === (e.shiftKey ? first : last))) {
          e.preventDefault();
          (e.shiftKey ? last : first).focus();
        }
        return;
      }
      if (e.key === "Escape") {
        if (ui.agentOpen) { closeAgent(); return; }
        if (ui.eventsOpen) { closeEvents(); return; }
        if (ui.svcInspectorId) { closeServiceInspector(); return; }
        if (ui.modalOpen) { closeModal(); return; }
        if (pseudoFs && !closingOverlays.size) { cancelFsFallback(); setPseudo(false); }
        return;
      }
      if ((e.metaKey || e.ctrlKey) && (e.key === "k" || e.key === "K")) {
        e.preventDefault?.();
        toggleAgent();
        return;
      }
      if (e.key === "/" && !e.metaKey && !e.ctrlKey && !e.altKey && !isTypingTarget(e.target)) {
        e.preventDefault?.();
        if (!ui.agentOpen) openAgent();
      }
    };
    const onDocPointerDown = (e) => {
      if (dead || !ui.agentOpen || !e) return;
      if (managedForm || e.target?.closest?.("dialog.core-review") || hasNode(agentDrawer, e.target) || hasNode(agentWakeBtn, e.target)) return;
      closeAgent();
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onDocPointerDown, true);
    document.addEventListener("fullscreenchange", onFs);
    document.addEventListener("webkitfullscreenchange", onFs);

    // ── 套用狀態 ──
    function setBar(key, frac, text) {
      const b = bars[key]; b.fill.style.width = Math.round(clamp(frac, 0, 1) * 100) + "%"; b.val.textContent = text;
    }

    function updateOrbitalAndDockBadges(st, svcs, d) {
      const gen = st.gen || {}, sc = st.screen || {}, bridge = st.bridge || {};
      const brLvl = bridge.level || "off";
      orbMarket.metaEl.textContent = `橋接：${BRIDGE[brLvl] || brLvl}`;
      orbMarket.dotEl.className = "core-orbit-dot " + (brLvl === "warn" ? "warn" : brLvl === "ok" ? "ok" : "idle");

      const activeResearch = (gen.running || 0) + (sc.running || 0);
      const pendingResearch = (gen.awaiting || 0) + (gen.needs_you || 0);
      orbResearch.metaEl.textContent = activeResearch ? `運行 ${activeResearch}・待處理 ${pendingResearch}` : `待處理 ${pendingResearch}・凍結 ${gen.frozen || 0}`;
      orbResearch.dotEl.className = "core-orbit-dot " + (gen.paused || pendingResearch ? "warn" : activeResearch ? "ok" : "idle");

      const sh = svcs.find((s) => s.id === "shadow");
      const shBad = sh && sh.state !== "ready" && sh.state !== "running";
      const portfolio = S.ops?.shadow_portfolio;
      const guardBad = portfolio?.halted || portfolio?.mode === "halted" || !!portfolio?.error;
      const guardWarn = portfolio?.mode === "reduce_only" || portfolio?.daily_locked || portfolio?.ready === false;
      const guardLabel = portfolio?.error ? "帳戶觀測異常" : guardBad ? "組合已停入場" :
        portfolio?.daily_locked ? "組合當日已鎖定" : portfolio?.mode === "reduce_only" ? "組合只減倉" :
        portfolio?.ready ? "組合護欄監控中" : portfolio?.enabled ? "等待來源就緒" : "影子巡檢服務就緒";
      orbShadow.metaEl.textContent = shBad ? "巡檢服務異常" : portfolio?.error ? guardLabel :
        sh?.pause_summary ? "巡檢暫停" : sh ? guardLabel : "等待巡檢狀態";
      orbShadow.dotEl.className = "core-orbit-dot " + (shBad || guardBad ? "bad" : sh?.pause_summary || guardWarn ? "warn" : sh ? "ok" : "idle");

      const ok = svcs.filter((s) => s.state === "ready" || s.state === "running").length;
      orbCompute.metaEl.textContent = svcs.length ? `服務 ${ok}/${svcs.length}` : "探測中";
      orbCompute.dotEl.className = "core-orbit-dot " + (svcs.length && ok < svcs.length ? "bad" : d.mode === "warning" ? "warn" : "ok");

      if (dockBadges.pending) {
        dockBadges.pending.textContent = String(pendingResearch);
        dockBadges.pending.hidden = !pendingResearch;
      }
      if (dockBadges.svc) {
        dockBadges.svc.textContent = svcs.length ? `${ok}/${svcs.length}` : "—";
        dockBadges.svc.hidden = !svcs.length;
      }
      const alertCount = buildEvents(S.st, S.ops, S.wk, S.unreachable).filter((e) => e.level !== "normal").length;
      if (dockBadges.alerts) {
        dockBadges.alerts.textContent = String(alertCount);
        dockBadges.alerts.hidden = !alertCount;
      }
    }

    function apply(tick) {
      const raw = derive(S.st, S.ops, S.unreachable);
      hold = settleMode(hold, raw, !!tick);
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
      if (nf !== autoFormState.form && !previewForm) beep(600, 0.05);
      autoFormState = { form: nf, why };
      form = previewForm || nf;
      if (lastMode !== null && lastMode !== d.mode) beep(d.mode === "critical" ? 1200 : d.mode === "warning" ? 750 : 440, 0.15);
      lastMode = d.mode;
      if (S.ops && !S.shown) {
        S.shown = true; S.msgIdx = 0; setMsg(S.msgs[0]);
        if (msgT) { clearTimeout(msgT); msgT = setTimeout(nextMsg, subCycleMs); }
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
      const restore = rememberFocus(svcBox);
      FX.clear(svcBox);
      svcs.forEach((s) => {
        const lv = s.state === "ready" || s.state === "running" ? "ok" : "bad";
        svcBox.appendChild(h("button.core-svc", {
          type: "button", "data-focus-key": "service:" + s.id,
          title: `${s.detail || s.state}（點擊開啟服務戰術檢視小頁）`,
          onclick: launcher(() => openServiceInspector(s.id)),
        }, h("span.core-svc-name", null, s.name), h("span.core-svc-right", null, h("em.core-svc-cue", null, "檢視"), h("i", { class: "core-dot " + lv }))));
      });
      if (!svcs.length) svcBox.appendChild(h("p.core-legend", null, S.unreachable ? "連不上平台" : "讀取中…"));
      restore?.(dockButtons.compute);

      updateOrbitalAndDockBadges(st, svcs, d);
      if (ui.modalOpen) renderModalBody();
      if (ui.eventsOpen) renderEventsDrawer();
      if (ui.svcInspectorId) renderServiceInspector();
    }

    const onStatus = (e) => { if (!dead) { S.st = e.detail; apply(); } };
    document.addEventListener("fx-status", onStatus);
    // 頁面隱藏時暫停輪詢，回到前台立即重取（與其他頁一致）。
    const opsPoll = FX.visiblePoll(async (signal) => {
      try {
        const o = await FX.get("/api/operations", { signal });
        if (dead || signal.aborted) return 0;
        S.ops = o; S.unreachable = false;
      } catch (_) {
        if (dead || signal.aborted) return 0;
        S.unreachable = true;
      }
      apply(true); refreshDetails();
      return 10000;
    });
    opsPoll.refresh();
    const wkPoll = FX.visiblePoll(async (signal) => {
      try {
        const w = await FX.get("/api/shadow/workers", { signal });
        if (dead || signal.aborted) return 0;
        S.wk = w; renderWorkers(w); apply();
      } catch (_) {
        if (dead || signal.aborted) return 0;
        FX.fill(wkBox, h("p.core-legend", null, "讀不到工作站狀態"));
      }
      return 20000;
    });
    wkPoll.refresh();
    const nextMsg = () => {
      if (dead) return;
      S.msgIdx = (S.msgIdx + 1) % Math.max(1, S.msgs.length);
      sub.classList.add("fade");
      msgT = setTimeout(() => {
        setMsg(S.msgs[S.msgIdx % S.msgs.length]); sub.classList.remove("fade");
        msgT = setTimeout(nextMsg, subCycleMs);
      }, 260);
    };
    const tick = () => { if (!dead) clockEl.textContent = FX.fmtTime(Date.now() / 1000, "sec") + " " + FX.tzLabel(); };
    tick(); clockT = setInterval(tick, 1000);
    document.addEventListener("fx-tz", tick);
    apply(); setMsg(S.msgs[0]);
    msgT = setTimeout(nextMsg, subCycleMs);

    // ── 均衡條 ──
    let vol = 0;
    eqT = setInterval(() => {
      const inst = (100 - S.d.stability) / 100, busy = S.d.load > 0.08 || inst > 0.3;
      for (const b of eq.children) b.style.height = (busy ? Math.max(4, Math.floor(Math.random() * 26 * Math.max(vol, inst))) : 4) + "px";
    }, 70);

    // ── 3D 全息畫布 ──
    const ctx = canvas.getContext("2d");
    let W = 0, H = 0;
    const resize = () => {
      if (dead) return;
      const r = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
      W = r.width; H = r.height;
      canvas.width = Math.max(1, Math.round(W * dpr)); canvas.height = Math.max(1, Math.round(H * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };
    const ro = window.ResizeObserver ? new ResizeObserver(resize) : null;
    if (ro) ro.observe(canvas); else window.addEventListener?.("resize", resize);
    resize();

    const V = [{ x: 0, y: -1.6, z: 0 }, { x: 1, y: 0, z: 0 }, { x: 0, y: 0, z: 1 }, { x: -1, y: 0, z: 0 }, { x: 0, y: 0, z: -1 }, { x: 0, y: 1.6, z: 0 }];
    const E = [[0, 1], [0, 2], [0, 3], [0, 4], [5, 1], [5, 2], [5, 3], [5, 4], [1, 2], [2, 3], [3, 4], [4, 1]];
    const TILT = (20 * Math.PI) / 180;
    const hexRgb = (hx) => [1, 3, 5].map((i) => parseInt(hx.slice(i, i + 2), 16));
    const mix = { o: 1, a: 0, w: 0 }, colNow = hexRgb(THEMES.normal.color);
    let nodeA = 1, rotY = 0, phase = 0, spinS = 0.01, bob = 0, tiltNow = TILT, zoom = 1;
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
      const ease = rm ? 1 : 0.035, tgt = { o: form === "octa" ? 1 : 0, a: form === "arc" ? 1 : 0, w: form === "wave" ? 1 : 0 };
      for (const k of ["o", "a", "w"]) mix[k] += (tgt[k] - mix[k]) * ease;
      const tc = hexRgb(THEMES[d.mode].color);
      for (let i = 0; i < 3; i++) colNow[i] += (tc[i] - colNow[i]) * (rm ? 1 : 0.04);
      const color = `rgb(${colNow.map(Math.round).join(",")})`;
      const nowMs = performance.now();
      const bt = rm ? BOOT_END : nowMs - bootT0;
      if (bt < BOOT_END) {
        const g = clamp((bt - BOOT_GROW) / (BOOT_END - BOOT_GROW), 0, 1), e = 1 - (1 - g) ** 3;
        zoom = 0.08 + 0.92 * e;
        tiltNow = TILT + (68 * Math.PI / 180 - TILT) * (1 - e);
        ctx.clearRect(0, 0, W, H);
        const dotA = clamp((bt - BOOT_DOT) / 200, 0, 1) * (1 - g);
        if (dotA > 0) {
          ctx.globalAlpha = dotA; ctx.fillStyle = "#ffffff"; ctx.shadowBlur = 12; ctx.shadowColor = color;
          ctx.beginPath(); ctx.arc(W / 2, H / 2, 3, 0, Math.PI * 2); ctx.fill(); ctx.shadowBlur = 0; ctx.globalAlpha = 1;
        }
        if (bt < BOOT_GROW) return;
      } else { zoom = 1; tiltNow = TILT; }
      const pulseBoost = scanPulseUntil > nowMs && !rm ? Math.sin(((scanPulseUntil - nowMs) / 950) * Math.PI) * 0.14 : 0;
      bob = rm ? 0 : Math.sin(Date.now() * (Math.PI * 2 / 5000)) * Math.min(W, H) * 0.015;
      if (d.load > 0.08) {
        phase += 0.08 + 0.12 * d.load;
        vol = clamp((Math.sin(phase) * 0.45 + Math.sin(phase * 2.3) * 0.35 + 0.5) * (0.4 + 0.6 * d.load), 0, 1);
      } else vol = Math.sin(Date.now() * 0.003) * 0.05 + 0.02;
      const target = Math.min(0.4, (0.01 + 0.3 * d.load ** 2) * (1 + 1.5 * (1 - clamp(d.stability / 100, 0, 1)))) + pulseBoost * 0.4;
      spinS += (target - spinS) * 0.02;
      const spin = spinS * (rm ? 0.3 : 1);
      rotY += spin;
      const inst = rm ? 0 : clamp((70 - d.stability) / 70, 0, 1);
      const ex = 1 + vol * 0.22 + pulseBoost;
      const t = Date.now() * 0.004;
      const pts = V.map((v, i) => {
        let x = v.x * ex, y = v.y, z = v.z * ex;
        if (inst > 0) {
          if (i >= 1 && i <= 4) { const k = 1 + inst * 0.45 * Math.sin(t + i * 1.9) + inst * (i % 2 ? 0.25 : -0.2); x *= k; z *= k; }
          const j = inst * 0.25; x += (Math.random() - 0.5) * j; y += (Math.random() - 0.5) * j; z += (Math.random() - 0.5) * j;
        }
        const q = transform({ x, y, z }); return project(q.x, q.y, q.z);
      });
      const fade = clamp(1 - (spin - 0.05) * 3.5, 0.25, 1);
      nodeA = clamp((fade - 0.8) / 0.2, 0, 1);
      if (fade >= 1) ctx.clearRect(0, 0, W, H);
      else { ctx.save(); ctx.globalCompositeOperation = "destination-out"; ctx.fillStyle = `rgba(0,0,0,${fade})`; ctx.fillRect(0, 0, W, H); ctx.restore(); }
      drawMorph(pts, color, inst, d.mode);
    }
    function nodes(pts, grow, k = 1) {
      const al = nodeA * k;
      if (al <= 0.01) return;
      ctx.fillStyle = `rgba(255,255,255,${al})`;
      pts.forEach((p, i) => {
        if (i === 0 || i === 5) return;
        ctx.beginPath(); ctx.arc(p.x, p.y, (2.5 + grow) * (p.scale / 100), 0, Math.PI * 2); ctx.fill();
      });
    }
    function drawMorph(pts, color, inst, mode) {
      const W_O = mix.o, W_A = mix.a, W_W = mix.w, SEG = 16, time = Date.now() * 0.015;
      ctx.lineWidth = W_O * (mode === "critical" ? 2.8 : 2.0) + W_A * 2.0 + W_W * 1.8;
      ctx.strokeStyle = color; ctx.shadowColor = color;
      ctx.shadowBlur = W_O * (10 + vol * 20) + W_A * (12 + vol * 22) + W_W * (10 + vol * 15);
      const bulge = W_A * (0.45 + vol * 0.4 + inst * 0.3), ampBase = W_W * (4 + vol * 18 + inst * 15);
      const cx0 = W / 2, cy0 = H / 2 + bob;
      E.forEach(([a, b]) => {
        if (inst > 0.4 && Math.random() < inst * 0.3 * W_O) return;
        const p1 = pts[a], p2 = pts[b], mx = (p1.x + p2.x) / 2, my = (p1.y + p2.y) / 2;
        const qx = mx + (mx - cx0) * bulge, qy = my + (my - cy0) * bulge;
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
      dead = true;
      cancelAnimationFrame(raf);
      opsPoll.destroy(); wkPoll.destroy(); clearTimeout(msgT);
      clearTimeout(bootT); clearTimeout(fsT); clearTimeout(pulseT);
      clearModalMorph();
      eventHeightAnimation?.cancel();
      closingOverlays.forEach((animations) => animations.forEach((animation) => animation.cancel()));
      closingOverlays.clear();
      overlayOpeners.clear();
      // Settle pending confirmations (including iframe requests) as a cancellation before unmount.
      root.dispatchEvent?.(new Event("fx-core-dispose"));
      if (managedForm) managedForm.remove();
      details.clear();
      if (subRO) subRO.disconnect();
      clearInterval(clockT); clearInterval(eqT);
      document.removeEventListener("fullscreenchange", onFs);
      document.removeEventListener("webkitfullscreenchange", onFs);
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onDocPointerDown, true);
      document.removeEventListener("click", unlock, true);
      document.removeEventListener("keydown", unlock, true);
      if (audio && audio.state !== "closed" && !audioClose) {
        try { audioClose = Promise.resolve(audio.close()).catch(() => {}); } catch (_) { audioClose = Promise.resolve(); }
      }
      if (fsEl() === root) exitFs();
      document.removeEventListener("fx-status", onStatus);
      document.removeEventListener("fx-tz", tick);
      if (ro) ro.disconnect(); else window.removeEventListener?.("resize", resize);
      return audioClose;
    } };
  };
})();
