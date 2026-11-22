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
  const lsGet = (k, d) => { try { return localStorage.getItem(k) || d; } catch (_) { return d; } };
  const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch (_) { /* 忽略 */ } };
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
    let form = lsGet("fx.core.form", "octa");
    if (!FORMS.some((f) => f[0] === form)) form = "octa";
    let sound = false, audio = null, lastMode = null, dead = false;
    let raf = 0, pollT = 0, msgT = 0, clockT = 0;

    // ── 結構 ──
    const canvas = h("canvas.core-canvas", { "aria-label": "系統核心三維示意圖", role: "img" });
    const stabEl = h("b.core-big", null, "—"), loadEl = h("b.core-big", null, "—");
    const modeEl = h("span.core-mode", null, "—");
    const clockEl = h("span.core-clock", null, "");
    const sub = h("div.core-sub", null, "");
    const bars = {};
    const barRow = (key, label) => {
      const fill = h("i"), val = h("span.core-val", null, "—");
      bars[key] = { fill, val };
      return h("div.core-bar", null, h("div.core-bar-top", null, h("span", null, label), val), h("div.core-track", null, fill));
    };
    const svcBox = h("div.core-svcs");
    const wkBox = h("div.core-wks", null, h("p.core-legend", null, "讀取中…"));
    const WK_NAME = { local: "本機（Mac）", "windows-office": "辦公室工作站", "windows-mt4": "家裡工作站" };
    const gib = (mib) => FX.num(mib / 1024, 1);
    const wkBar = (label, frac, text, tip, hot) => h("div.core-bar" + (hot ? ".hot" : ""), { title: tip },
      h("div.core-bar-top", null, h("span", null, label), h("span.core-val", null, text)),
      h("div.core-track", null, h("i", { style: { width: Math.round(clamp(frac, 0, 1) * 100) + "%" } })));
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
            p.live_free_mib < (p.free_floor_mib || 0)));
        }
        const usedB = (p.used_mib || 0), budget = p.budget_mib || 0;
        const research = p.burst_mib ? 1 : 0;
        kids.push(wkBar("算力預算", budget ? usedB / budget : 0, `${gib(usedB)}／${gib(budget)} GiB`,
          `影子管道 ${p.shadow || 0} 條（${gib(p.shadow_mib || 0)} GiB）` + (p.burst_mib ? `；研究運算 ${gib(p.burst_mib)} GiB` : "；目前沒有研究運算") +
          `；總記憶體 ${gib(p.total_mib || 0)} GiB，保留 ${gib(p.reserve_mib || 0)} GiB` +
          (w.resource_limits ? `；工作站上限 CPU ${w.resource_limits.cpu_percent}%、單項 ${gib(w.resource_limits.memory_mib)} GiB` : ""), false));
        kids.push(h("div.core-wk-foot", null, `影子 ${p.shadow || 0}・研究 ${research}` +
          (w.resource_limits ? `・CPU 上限 ${w.resource_limits.cpu_percent}%` : "")));
        wkBox.appendChild(h("div.core-wk", null, ...kids));
      });
    }
    const formBtns = FORMS.map(([k, label]) => h("button.core-btn", { type: "button", "data-k": k, onclick: () => { form = k; lsSet("fx.core.form", k); paintForms(); } }, label));
    const paintForms = () => formBtns.forEach((b) => b.classList.toggle("on", b.dataset.k === form));
    const soundBtn = h("button.core-btn", { type: "button", onclick: () => {
      sound = !sound;
      if (sound) { try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); beep(660, 0.1); } catch (_) { sound = false; } }
      soundBtn.textContent = "音效：" + (sound ? "開" : "關"); soundBtn.classList.toggle("on", sound);
    } }, "音效：關");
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
    const root = h("div.core-hud", { "data-mode": "normal" },
      h("div.core-head", null, h("div", null, h("div.core-title", null, "系統核心"), h("div.core-tag", null, "研究與影子運行狀態監視")),
        h("div.core-head-r", null, modeEl, clockEl)),
      h("div.core-grid", null,
        h("section.core-col", null, h("div.core-plate", null, "遙測"),
          barRow("gen", "策略生成"), barRow("screen", "策略篩選"), barRow("svc", "服務"), barRow("frozen", "已凍結策略"),
          h("div.core-shadow", null, h("span", null, "影子運行"), h("b", null, "—")),
          h("div.core-plate", null, "工作站算力"), wkBox),
        h("section.core-center", null, h("div.core-stage", null, canvas,
          h("div.core-readout", null, h("div", null, h("span", null, "穩定度"), stabEl), h("div", null, h("span", null, "運轉強度"), loadEl))),
          sub),
        h("section.core-col", null, h("div.core-plate", null, "幾何形態"), h("div.core-btns", null, formBtns),
          h("div.core-plate", null, "服務"), svcBox,
          h("div.core-plate", null, "控制"), h("div.core-btns", null, soundBtn), legend)));
    main.appendChild(root);
    paintForms();
    const shadowVal = root.querySelector(".core-shadow b");
    stabEl.parentElement.title = "穩定度計算"; // 之後由 apply 更新

    // ── 套用狀態 ──
    function setBar(key, frac, text) {
      const b = bars[key]; b.fill.style.width = Math.round(clamp(frac, 0, 1) * 100) + "%"; b.val.textContent = text;
    }
    function apply() {
      const d = derive(S.st, S.ops, S.unreachable);
      S.d = d; S.msgs = buildMessages(S.st, S.ops, S.unreachable);
      const th = THEMES[d.mode];
      root.dataset.mode = d.mode; root.style.setProperty("--core-c", th.color); root.style.setProperty("--core-dim", th.dim);
      modeEl.textContent = th.label; modeEl.title = th.tip;
      stabEl.textContent = d.stability + "%"; loadEl.textContent = Math.round(d.load * 100) + "%";
      stabEl.parentElement.title = d.breakdown.join("\n") || "";
      loadEl.parentElement.title = "生成並行比例×0.6＋篩選執行中×0.5（上限 100%）";
      if (lastMode !== null && lastMode !== d.mode) beep(d.mode === "critical" ? 220 : d.mode === "warning" ? 440 : 880, 0.18);
      lastMode = d.mode;
      if (S.ops && !S.shown) { S.shown = true; S.msgIdx = 0; sub.textContent = S.msgs[0]; }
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
    let wkT = null;
    const pollWk = () => {
      FX.get("/api/shadow/workers").then(renderWorkers).catch(() => { FX.fill(wkBox, h("p.core-legend", null, "讀不到工作站狀態")); })
        .finally(() => { if (!dead) wkT = setTimeout(pollWk, 20000); });
    };
    pollWk();
    msgT = setInterval(() => {
      S.msgIdx = (S.msgIdx + 1) % Math.max(1, S.msgs.length);
      sub.classList.add("fade");
      setTimeout(() => { sub.textContent = S.msgs[S.msgIdx % S.msgs.length]; sub.classList.remove("fade"); }, 260);
    }, 5000);
    const tick = () => { clockEl.textContent = FX.fmtTime(Date.now() / 1000, "sec") + " " + FX.tzLabel(); };
    tick(); clockT = setInterval(tick, 1000);
    document.addEventListener("fx-tz", tick);
    apply(); sub.textContent = S.msgs[0];

    // ── 畫布 ──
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

    const V = [[0, -1.35, 0], [1, 0, 0], [0, 0, 1], [-1, 0, 0], [0, 0, -1], [0, 1.35, 0]];
    const E = [[0, 1], [0, 2], [0, 3], [0, 4], [5, 1], [5, 2], [5, 3], [5, 4], [1, 2], [2, 3], [3, 4], [4, 1]];
    const TILT = (20 * Math.PI) / 180;
    let rotY = 0, phase = 0, vol = 0, volS = 0, loadS = 0, stabS = 100, last = performance.now();
    const proj = (x, y, z) => { const pz = z + 4.2, k = Math.min(W, H) * 0.62 / pz; return [x * k + W / 2, y * k + H / 2 - 6]; };
    const xf = (x, y, z) => {
      const c = Math.cos(rotY), s = Math.sin(rotY), x1 = x * c + z * s, z1 = -x * s + z * c;
      const ct = Math.cos(TILT), st = Math.sin(TILT);
      return [x1, y * ct - z1 * st, y * st + z1 * ct];
    };
    function frame(now) {
      if (dead) return;
      raf = requestAnimationFrame(frame);
      const dt = Math.min(0.05, (now - last) / 1000); last = now;
      const rm = reduced(), th = THEMES[S.d.mode];
      loadS += (S.d.load - loadS) * Math.min(1, dt * 2); stabS += (S.d.stability - stabS) * Math.min(1, dt * 2);
      const busy = loadS > 0.08;
      if (busy) { phase += (0.08 + 0.2 * loadS) * dt * 60 * (rm ? 0.4 : 1); vol = clamp((Math.sin(phase) * 0.45 + Math.sin(phase * 2.3) * 0.35 + 0.5) * (0.35 + 0.65 * loadS), 0, 1); }
      else vol = Math.sin(now * 0.0015) * 0.05 + 0.06;
      volS += (vol - volS) * Math.min(1, dt * 10);
      rotY += (0.25 + 1.6 * loadS) * dt * (rm ? 0.3 : 1);
      const unstable = clamp((70 - stabS) / 70, 0, 1) * (rm ? 0 : 1);
      ctx.clearRect(0, 0, W, H);
      ctx.save();
      if (unstable > 0.2) ctx.translate((Math.random() - 0.5) * 5 * unstable, (Math.random() - 0.5) * 5 * unstable);
      ctx.strokeStyle = th.color; ctx.fillStyle = th.color; ctx.shadowColor = th.color;
      drawRadar(now, th);
      if (form === "octa") drawOcta(unstable); else if (form === "arc") drawArc(unstable); else drawWave(now, unstable);
      drawEq(now);
      ctx.restore();
    }
    function drawRadar(now, th) {
      const cx = W / 2, cy = H / 2 - 6, R = Math.min(W, H) * 0.46;
      ctx.shadowBlur = 0; ctx.lineWidth = 1; ctx.globalAlpha = 0.22;
      for (let i = 1; i <= 3; i++) { ctx.beginPath(); ctx.arc(cx, cy, (R * i) / 3, 0, Math.PI * 2); ctx.stroke(); }
      ctx.beginPath(); ctx.moveTo(cx - R, cy); ctx.lineTo(cx + R, cy); ctx.moveTo(cx, cy - R); ctx.lineTo(cx, cy + R); ctx.stroke();
      const a = reduced() ? 0 : (now * 0.0008) % (Math.PI * 2);
      if (!reduced()) {
        ctx.globalAlpha = 0.35; ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(cx + Math.cos(a) * R, cy + Math.sin(a) * R); ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }
    function drawOcta(unstable) {
      const sq = 1 + volS * 0.3, st = 1 - volS * 0.12, pts = V.map((v) => {
        let x = v[0] * sq, y = v[1] * st, z = v[2] * sq;
        if (unstable > 0) { const j = 0.1 * unstable; x += (Math.random() - 0.5) * j; y += (Math.random() - 0.5) * j; z += (Math.random() - 0.5) * j; }
        return proj(...xf(x, y, z));
      });
      ctx.lineWidth = 1.8; ctx.shadowBlur = 8 + volS * 16; ctx.lineJoin = "round";
      E.forEach(([a, b]) => {
        if (unstable > 0.3 && Math.random() < unstable * 0.5) return;   // 斷邊
        ctx.beginPath(); ctx.moveTo(pts[a][0], pts[a][1]); ctx.lineTo(pts[b][0], pts[b][1]); ctx.stroke();
      });
      pts.forEach((p) => { ctx.beginPath(); ctx.arc(p[0], p[1], 2.6, 0, Math.PI * 2); ctx.fill(); });
    }
    function drawArc(unstable) {
      ctx.lineWidth = 1.5; ctx.shadowBlur = 6 + volS * 14;
      for (let r = 0; r < 6; r++) {
        const tilt = (r / 6) * Math.PI, amp = 1.15 + volS * 0.3;
        ctx.beginPath();
        for (let i = 0; i <= 48; i++) {
          const t = (i / 48) * Math.PI * 2;
          let x = Math.cos(t) * amp, y = Math.sin(t) * amp * 1.1, z = 0;
          const x2 = x * Math.cos(tilt), z2 = x * Math.sin(tilt);
          if (unstable > 0) { x = x2 + (Math.random() - 0.5) * 0.08 * unstable; } else x = x2;
          const p = proj(...xf(x, y, z2 + z));
          if (i === 0) ctx.moveTo(p[0], p[1]); else ctx.lineTo(p[0], p[1]);
        }
        if (unstable > 0.3 && Math.random() < unstable * 0.4) continue;
        ctx.stroke();
      }
    }
    function drawWave(now, unstable) {
      ctx.lineWidth = 2; ctx.shadowBlur = 8 + volS * 14;
      const cy = H / 2 - 6, amp = H * (0.08 + 0.3 * volS), n = 90;
      for (let k = 0; k < 2; k++) {
        ctx.globalAlpha = k ? 0.4 : 1; ctx.beginPath();
        for (let i = 0; i <= n; i++) {
          const f = i / n, env = Math.sin(f * Math.PI);
          const y = cy + Math.sin(f * 12 + phase * (k ? 0.7 : 1) + now * 0.002) * amp * env * (k ? 0.6 : 1)
            + (unstable ? (Math.random() - 0.5) * 22 * unstable : 0);
          const x = W * 0.06 + f * W * 0.88;
          if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }
    function drawEq(now) {
      const n = 28, bw = W / (n * 1.6), gap = bw * 0.6, base = H - 8, x0 = (W - n * (bw + gap)) / 2;
      ctx.shadowBlur = 0; ctx.globalAlpha = 0.75;
      for (let i = 0; i < n; i++) {
        const k = 0.15 + 0.85 * Math.abs(Math.sin(i * 0.7 + phase * 0.8 + (reduced() ? 0 : now * 0.001)));
        const hh = (4 + k * (6 + volS * 34 + loadS * 18));
        ctx.fillRect(x0 + i * (bw + gap), base - hh, bw, hh);
      }
      ctx.globalAlpha = 1;
    }
    raf = requestAnimationFrame(frame);

    return { destroy() {
      dead = true; cancelAnimationFrame(raf); clearTimeout(pollT); clearTimeout(wkT); clearInterval(msgT); clearInterval(clockT);
      document.removeEventListener("fx-status", onStatus); document.removeEventListener("fx-tz", tick);
      if (ro) ro.disconnect(); else window.removeEventListener("resize", resize);
      if (audio) { try { audio.close(); } catch (_) { /* 忽略 */ } }
    } };
  };
})();
