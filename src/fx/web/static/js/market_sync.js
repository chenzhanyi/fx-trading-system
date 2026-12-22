/* 工作站研究行情：共用讀寫合約與核對規則。頁面各自管理輪詢和呈現。 */
(function () {
  "use strict";
  const FX = window.FX;
  const CACHE_PATH = "/api/screen/cache";
  const cacheActive = (job) => job.state === "queued" || job.state === "syncing";
  const hasRevision = (value) => typeof value === "string" && value.trim() !== "";

  async function read(options) {
    const data = await FX.get(CACHE_PATH, options);
    if (!Array.isArray(data?.symbols) || data.symbols.some((item) => !item?.symbol)) throw new Error("同步品種清單格式有誤。");
    if (!Array.isArray(data.jobs) || data.jobs.some((job) => !job?.worker || (job.symbols && !Array.isArray(job.symbols)))) {
      throw new Error("同步紀錄格式有誤。");
    }
    for (const key of ["sync_workers", "auto_sync_workers", "auto_symbols"]) {
      if (key in data && (!Array.isArray(data[key]) || data[key].some((id) => typeof id !== "string" || !id))) {
        throw new Error("工作站同步設定格式有誤。");
      }
    }
    return { auto_sync_workers: [], auto_symbols: [], ...data };
  }

  function submit({ workers, symbols }) {
    return FX.post(CACHE_PATH, { workers, symbols });
  }

  function eligible(snapshot) {
    return snapshot?.sync_workers ?? snapshot?.auto_sync_workers ?? [];
  }

  function subscriptionRequest(snapshot, id) {
    if (!eligible(snapshot).includes(id) || snapshot.config_error || snapshot.auto_error ||
        snapshot.jobs.some((job) => job.worker === id && cacheActive(job))) return null;
    const symbols = snapshot.auto_symbols.filter((s) =>
      snapshot.symbols.some((item) => item.symbol === s && item.files > 0 && hasRevision(item.revision)));
    return symbols.length ? { workers: [id], symbols } : null;
  }

  function withJobs(snapshot, added) {
    const ids = new Set(added.map((job) => job.id));
    return { ...snapshot, jobs: [...added, ...snapshot.jobs.filter((job) => !ids.has(job.id))] };
  }

  function cacheJobTime(job) { return job?.updated || job?.finished || job?.created || job?.started || null; }

  function currentSymbolResult(item, attempt, success, subscribed, configError) {
    if (!(item.files > 0)) {
      return { label: "本機無來源檔", tone: "warn", consistent: false, currentAttempt: attempt, timeLabel: success ? "上次核對" : null, timeJob: success };
    }
    if (attempt && cacheActive(attempt)) {
      return { label: attempt.state === "queued" ? "排隊中" : "同步中", tone: attempt.state === "queued" ? "idle" : "run",
        consistent: false, active: true, currentAttempt: attempt, timeLabel: success ? "上次核對" : null, timeJob: success };
    }
    if (subscribed && (!attempt || (attempt.trigger === "auto" && attempt.state === "cancelled"))) {
      return { label: "等待自動同步", tone: "idle", consistent: false, waiting: true,
        timeLabel: success ? "上次核對" : null, timeJob: success };
    }
    if (subscribed && attempt?.trigger === "auto" && attempt.retry_after && ["error", "interrupted"].includes(attempt.state)) {
      return { label: "等待自動重試", tone: "warn", consistent: false, failed: true, retrying: true,
        currentAttempt: attempt, timeLabel: success ? "上次核對" : null, timeJob: success };
    }
    if (attempt && ["error", "interrupted", "cancelled"].includes(attempt.state)) {
      const label = attempt.state === "error" ? "同步失敗" : "同步中斷";
      return { label, tone: attempt.state === "error" ? "fault" : "warn", consistent: false, failed: true, currentAttempt: attempt,
        timeLabel: success ? "上次核對" : "尚未核對", timeJob: success };
    }
    if (!attempt) return { label: "尚未核對", tone: "idle", consistent: false, currentAttempt: null, timeLabel: null, timeJob: null };
    if (attempt.state !== "done") {
      return { label: "狀態未確認", tone: "warn", consistent: false, unknown: true, currentAttempt: attempt,
        timeLabel: success ? "上次核對" : "完成", timeJob: success || attempt };
    }
    const verified = attempt.verified_revisions?.[item.symbol];
    if (configError || !hasRevision(item.revision)) {
      return { label: "版本待核對", tone: "warn", consistent: false, currentAttempt: attempt, needsRecheck: true, timeLabel: "完成", timeJob: attempt };
    }
    if (attempt.recheck_due || (item.selection_version != null &&
        (attempt.selection_versions?.[item.symbol] ?? "") !== item.selection_version)) {
      return { label: "待重新核對", tone: "warn", consistent: false, currentAttempt: attempt,
        needsRecheck: true, timeLabel: "上次核對", timeJob: attempt };
    }
    if (verified === item.revision) {
      return { label: "上次核對一致", tone: "ok", consistent: true, currentAttempt: attempt, timeLabel: "核對", timeJob: attempt };
    }
    if (hasRevision(verified)) {
      return { label: "本機資料已變更／待核對", tone: "warn", consistent: false, currentAttempt: attempt, needsRecheck: true, timeLabel: "上次核對", timeJob: attempt };
    }
    return { label: "待重新核對", tone: "warn", consistent: false, currentAttempt: attempt, needsRecheck: true, timeLabel: "完成", timeJob: attempt };
  }

  // jobs 由新到舊。只用同一台、同一品種的最近嘗試，舊的成功紀錄只供查看。
  function station(snapshot, workerId, { enabled = true, subscribedOnly = false } = {}) {
    const { jobs: syncJobs, symbols: manifest, auto_sync_workers: autoWorkers = [],
      auto_symbols: autoSymbols = [], config_error: configError } = snapshot;
    let legacy = false;
    const stationJobs = syncJobs.filter((job) => job.worker === workerId);
    const recent = stationJobs.slice(0, 5);
    const active = stationJobs.find(cacheActive);
    // A removed subscription must not keep the station in a failed state.
    const following = autoWorkers.includes(workerId);
    let symbols = manifest;
    if (subscribedOnly || following) {
      symbols = autoSymbols.map((symbol) => manifest.find((item) => item.symbol === symbol) || { symbol, files: 0 });
    }
    if (!subscribedOnly && following) {
      const manual = manifest.filter((item) => {
        const last = stationJobs.find((job) => job.symbols?.includes(item.symbol));
        return !autoSymbols.includes(item.symbol) && last && last.trigger !== "auto";
      });
      symbols.push(...manual);
    }
    const results = symbols.map((item) => {
      const related = stationJobs.filter((job) => (job.symbols || []).includes(item.symbol));
      const attempt = related[0] || null;
      const success = related.find((job) => job.state === "done") || null;
      const successRevision = success?.verified_revisions?.[item.symbol];
      if (!configError && item.files > 0 && hasRevision(item.revision) && success && !hasRevision(successRevision)) legacy = true;
      return { item, result: currentSymbolResult(item, attempt, success, following && autoSymbols.includes(item.symbol), configError) };
    });
    const verifiedCount = results.filter(({ result }) => result.consistent).length;
    const hasCurrentFailure = results.some(({ result }) => result.failed);
    const hasCurrentActive = results.some(({ result }) => result.active);
    const hasCurrentUnknown = results.some(({ result }) => result.unknown);
    let stationLabel = "尚未核對", stationTone = "idle";
    if (!enabled) { stationLabel = "工作站已停用"; }
    else if (active || hasCurrentActive) { stationLabel = active?.state === "queued" ? "有任務排隊" : "同步中"; stationTone = active?.state === "queued" ? "idle" : "run"; }
    else if (hasCurrentFailure && results.every(({ result }) => !result.failed || result.retrying)) { stationLabel = "等待自動重試"; stationTone = "warn"; }
    else if (hasCurrentFailure && verifiedCount > 0) { stationLabel = "部分已核對"; stationTone = "warn"; }
    else if (hasCurrentFailure) { stationLabel = results.some(({ result }) => result.failed && result.tone === "fault") ? "同步失敗" : "同步中斷"; stationTone = results.some(({ result }) => result.tone === "fault") ? "fault" : "warn"; }
    else if (hasCurrentUnknown) { stationLabel = "狀態未確認"; stationTone = "warn"; }
    else if (configError) { stationLabel = "設定待確認"; stationTone = "warn"; }
    else if (symbols.some((item) => !(item.files > 0))) { stationLabel = "等待主控行情"; stationTone = "warn"; }
    else if (results.some(({ result }) => result.waiting)) { stationLabel = "等待自動同步"; }
    else if (symbols.length && verifiedCount === symbols.length) { stationLabel = "已核對一致"; stationTone = "ok"; }
    else if (verifiedCount) { stationLabel = "部分已核對"; stationTone = "warn"; }
    else if (results.some(({ result }) => result.needsRecheck)) { stationLabel = "待重新核對"; stationTone = "warn"; }
    const relevantAttempts = results.map(({ result }) => result.currentAttempt).filter(Boolean);
    const currentAttempt = active || relevantAttempts.find((job) => ["error", "interrupted", "cancelled"].includes(job.state)) ||
      relevantAttempts[0] || (!symbols.length ? stationJobs[0] : null) || null;
    return { recent, active, following, results, stationLabel, stationTone, currentAttempt, legacy };
  }

  FX.marketSync = Object.freeze({ read, submit, withJobs, station, eligible, subscriptionRequest,
    active: cacheActive, jobTime: cacheJobTime });
})();
