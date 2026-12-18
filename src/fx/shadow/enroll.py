"""Automatically enrol screened strategies into shadow running.

Only simulation pipelines are created, through the same registration path as the manual
"加入影子運行" button. Decisions are read from files on every scan (no backtests) and every
state change is appended to ``_auto_enroll.log.jsonl`` next to the shadow ledgers.

Eligibility (all must hold, fail closed):
  * the strategy is frozen and its sheet/code still match ``凍結.json``;
  * ``篩選記錄.json`` says ``passed: true`` for exactly that version and both fingerprints;
  * the shared freeze/engine/spec check used by manual registration passes;
  * when ``_篩選總表.json`` covers this exact version, the strategy is one of its survivors
    (correlation dedupe). If the table does not cover it, it is eligible and the reason says so;
  * (2026-12-16 ruling) the current frozen version has passed the family second round (holdout)
    — the lifecycle is first round → correlation dedupe → second round → shadow → mount. This gate only
    blocks creating *new* pipelines: pipelines that already exist are never torn down or re-judged.
    Legacy five-gate passes never enter the second round, so they are no longer auto-enrolled.

Manual registration (the console's "加入影子運行" button, ``fx shadow add``) stays the human exception
path and is not gated here; a strategy shadowed that way still cannot be mounted or packaged without
the second-round check or a written special approval.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread

from .runner import ID_RE, check_registrable, journals, register

STATE_NAME = "_auto_enroll.json"
LOG_NAME = "_auto_enroll.log.jsonl"
LOCK_NAME = ".auto-enroll.lock"
RECORD_NAME = "篩選記錄.json"
SUMMARY_NAME = "_篩選總表.json"
LOCAL = "local"
# Optional extra hard caps per station (shadow.auto_enroll.max_per_worker). The real constraint is the
# compute ledger (fx.compute_pool): memory budget per station, light stations hold one item.
DEFAULT_CAPS: dict = {}
DEFAULTS = {"enabled": True, "interval_s": 60, "max_pipelines": 12}

_thread_lock = Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _int(value, name, low):
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise ValueError(f"shadow.auto_enroll.{name} 須為不小於 {low} 的整數")
    return value


def auto_settings(cfg: dict) -> dict:
    """Validated ``shadow.auto_enroll`` with defaults. ``max_per_worker`` is an optional extra cap."""
    raw = ((cfg.get("shadow") or {}).get("auto_enroll")) or {}
    if not isinstance(raw, dict):
        raise ValueError("shadow.auto_enroll 須為映射")
    enabled = raw.get("enabled", DEFAULTS["enabled"])
    if not isinstance(enabled, bool):
        raise ValueError("shadow.auto_enroll.enabled 須為布林值")
    caps = dict(DEFAULT_CAPS)
    given = raw.get("max_per_worker", {}) or {}
    if not isinstance(given, dict):
        raise ValueError("shadow.auto_enroll.max_per_worker 須為工作站 → 上限映射")
    for worker, cap in given.items():
        if not isinstance(worker, str):
            raise ValueError("shadow.auto_enroll.max_per_worker 鍵須為工作站代號")
        caps[worker] = _int(cap, f"max_per_worker.{worker}", 0)
    sources = raw.get("sources", {}) or {}
    if not isinstance(sources, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in sources.items()):
        raise ValueError("shadow.auto_enroll.sources 須為品種 → 行情來源代號映射")
    return {"enabled": enabled, "interval_s": _int(raw.get("interval_s", DEFAULTS["interval_s"]), "interval_s", 10),
            "max_pipelines": _int(raw.get("max_pipelines", DEFAULTS["max_pipelines"]), "max_pipelines", 0),
            "max_per_worker": caps, "sources": dict(sources)}


# ── shared creation path (manual add and auto enrolment) ───────────────────────
def default_execution(cfg: dict, symbol: str | None) -> dict:
    """Effective settings used by manual and automatic console registrations."""
    from ..backtest import CostModel, Sizing

    bt = cfg["backtest"]
    floor = (bt.get("spread_floor_pips") or {}).get(symbol)
    return {"cost": CostModel(bt["cost_model"], bt.get("spread_pips"), bt.get("slippage_pips", 0),
                              commission_usd_per_lot=bt.get("commission_usd_per_lot", 0.0),
                              trade_through_pips=bt.get("trade_through_pips", 0.0), spread_floor_pips=floor),
            "sizing": Sizing(bt["sizing"], lots=bt["lots"], risk_pct=bt["risk_pct"]),
            "initial_balance": bt["initial_balance"], "warmup_days": bt["warmup_days"]}


def register_default(root: Path, name: str, code_dir: Path, source: str, cfg: dict, symbols: dict, *,
                     expected_version: int | None = None, source_run: str | None = None,
                     expected_deps_sha256: str | None = None, expected_quote_digits: int | None = None):
    """Register a pipeline with the console's default balance, sizing, cost and warm-up."""
    symbol = None
    if cfg["backtest"].get("spread_floor_pips"):
        from ..stratgen.sheet import SHEET_NAME, parse
        symbol = parse(code_dir / SHEET_NAME).info_value("品種")
    return register(root, name, code_dir, source, symbols=symbols, **default_execution(cfg, symbol),
                    source_digits=(cfg.get("shadow") or {}).get("source_digits", {}),
                    expected_version=expected_version, source_run=source_run, expected_deps_sha256=expected_deps_sha256,
                    expected_quote_digits=expected_quote_digits)


def live_symbol_ok(view: dict, source: str, symbol: str) -> bool:
    """The manual add check: the chosen source has delivered live bars for this symbol."""
    sources = [s for s in ((view or {}).get("sources") or ()) if isinstance(s, dict)]
    if not sources:
        return False

    def _has_bar(src_row: dict) -> bool:
        return any(s.get("symbol") == symbol and s.get("last_bar") for s in (src_row.get("symbols") or ()))

    # 1) Direct match on source ID.
    if any(s.get("id") == source and _has_bar(s) for s in sources):
        return True

    # 2) Legacy account → workstation mapping compatibility.
    try:
        from ..data import config
        ws_map = (config.settings().get("bridge") or {}).get("source_workstations") or {}
    except Exception:
        ws_map = {}
    if isinstance(ws_map, dict) and source in ws_map:
        ws = ws_map[source]
        if any((s.get("id") == ws or s.get("workstation") == ws) and _has_bar(s) for s in sources):
            return True

    # 3) Master-bar served source priority chain match.
    try:
        from ..master.adapters import served_sources
        from ..master.policy import apply_live_collection, load_policy
        policy = load_policy()
        if not os.environ.get("FX_MASTER_POLICY"):
            policy = apply_live_collection(policy)
    except Exception:
        policy = None
    if policy is not None and source in served_sources(policy) and (policy.get("serve") or {}).get(symbol):
        priority = set(policy.get("priority") or ())
        if any(s.get("id") in priority and _has_bar(s) for s in sources):
            return True

    return False


def pipeline_id(code: str, version: int, symbol: str) -> str:
    name = f"auto-{code.replace('_', '-')}-v{version}-{symbol.lower()}"
    if ID_RE.fullmatch(name):
        return name
    digest = hashlib.sha256(f"{code}|{version}|{symbol}".encode()).hexdigest()[:10]
    return f"auto-{code.replace('_', '-')[:24].rstrip('-')}-{digest}-v{version}"[:48]


# ── eligibility ────────────────────────────────────────────────────────────────
def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"__unreadable__": True}


def second_round_gate(code: str, version) -> tuple[bool, str]:
    """新管道的第二輪前置：當前凍結版本須已在家族裡通過第二輪保留段驗證（只讀權威記錄）。"""
    from ..screen.v2_holdout_status import second_round_verdict
    try:
        verdict = second_round_verdict(code, version)
    except Exception as exc:                         # noqa: BLE001 — 讀不出來 ⟹ 不加入
        return False, f"第二輪記錄讀不出來：{type(exc).__name__}"
    if verdict.get("passed") is True:
        return True, verdict.get("detail") or "第二輪保留段驗證通過"
    return False, "等第二輪保留段驗證通過才加入影子：" + (verdict.get("detail") or "尚未通過")


def evaluate(code_dir: Path, symbols: dict, summary) -> dict | None:
    """Return None when the strategy has no screening record, else a decision dict.

    ``{"ok": True, version, symbol, timeframe, note}`` or ``{"ok": False, version, reason}``.
    """
    from ..stratgen.freeze import freeze_status, read_freeze

    record = _read_json(code_dir / RECORD_NAME)
    if record is None:
        return None
    frozen = read_freeze(code_dir)
    current = frozen.get("current") if isinstance(frozen, dict) else None
    version = current.get("version") if isinstance(current, dict) else None
    if not isinstance(current, dict) or isinstance(version, bool) or not isinstance(version, int):
        return {"ok": False, "version": None, "reason": "未凍結"}
    status = freeze_status(code_dir)
    if status["status"] != "frozen":
        return {"ok": False, "version": version, "reason": f"規則單或程式與凍結版本 v{version} 不一致"}
    if not isinstance(record, dict) or record.get("__unreadable__"):
        return {"ok": False, "version": version, "reason": "篩選記錄無法讀取"}
    if record.get("version") != version:
        return {"ok": False, "version": version,
                "reason": f"篩選記錄是 v{record.get('version')}，目前凍結版本是 v{version}，需重新篩選"}
    if (record.get("sheet_sha256") != current.get("sheet_sha256")
            or record.get("code_sha256") != current.get("code_sha256")):
        return {"ok": False, "version": version, "reason": "篩選記錄的規則單或程式指紋與凍結版本不一致"}
    ruleset_id = record.get("ruleset_id")
    if ruleset_id == "two_round_v2":
        rules_hash = record.get("rules_hash")
        if not isinstance(rules_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", rules_hash):
            return {"ok": False, "version": version, "reason": "兩輪制篩選記錄缺少有效規則指紋"}
        if record.get("first_round_passed") is not True:
            return {"ok": False, "version": version, "reason": "兩輪制第一輪未明確標記合格"}
    elif ruleset_id not in (None, "legacy_five_gate_v1"):
        return {"ok": False, "version": version, "reason": "篩選記錄的規則版本無法辨識"}
    if record.get("passed") is not True:
        stopped = record.get("stopped_at")
        return {"ok": False, "version": version,
                "reason": "未通過篩選" + (f"（停在門 {stopped}）" if stopped is not None else "")}
    try:
        _, _, symbol, timeframe = check_registrable(code_dir, symbols, expected_version=version)
    except (ValueError, KeyError, OSError) as exc:
        return {"ok": False, "version": version, "reason": f"不符合影子運行條件：{exc}"}
    code = code_dir.name
    if ruleset_id == "two_round_v2":
        from ..data import config
        from ..screen.v2_correlation import is_current_candidate

        lineage = record.get("lineage") or {}
        family_id = record.get("family_id") or lineage.get("family_id")
        raw_cohort_dir = (config.settings().get("screen_v2") or {}).get("cohort_dir")
        cohort_dir = Path(raw_cohort_dir) if raw_cohort_dir else None
        if cohort_dir is not None and not cohort_dir.is_absolute():
            cohort_dir = config.ROOT / cohort_dir
        current_candidate, reason = is_current_candidate(
            code, symbol=record.get("symbol"), family_id=family_id,
            version_id=f"{code}:v{version}", rules_hash=record.get("rules_hash"),
            strategies_dir=code_dir.parent, cohort_dir=cohort_dir)
        if not current_candidate:
            return {"ok": False, "version": version,
                    "reason": "兩輪制目前批次候選身份未核驗：" + str(reason)}
        note = "兩輪制目前同品種同類別cohort候選"
        return {"ok": True, "version": version, "symbol": symbol, "timeframe": timeframe, "note": note}

    entry = ((summary or {}).get("strategies") or {}).get(code) if isinstance(summary, dict) else None
    covers = (isinstance(entry, dict) and entry.get("version") == version
              and entry.get("sheet_sha256") == current.get("sheet_sha256")
              and entry.get("code_sha256") == current.get("code_sha256"))
    if covers:
        if code not in (summary.get("survivors") or []):
            corr = entry.get("correlation")
            label = corr.get("label") if isinstance(corr, dict) and corr.get("kept") is False else None
            return {"ok": False, "version": version,
                    "reason": "相關性去重未保留：" + (label or entry.get("result") or "篩選總表未列為倖存")}
        note = "篩選總表：相關性去重後保留"
    else:
        note = "篩選總表未涵蓋此版本，未做相關性去重"
    return {"ok": True, "version": version, "symbol": symbol, "timeframe": timeframe, "note": note}


# ── persistent state and audit log ─────────────────────────────────────────────
def read_state(root: Path) -> dict:
    state = _read_json(root / STATE_NAME)
    if not isinstance(state, dict) or state.get("__unreadable__"):
        state = {}
    state.setdefault("enrolled", {})
    state.setdefault("decisions", {})
    return state


def _write_state(root: Path, state: dict):
    fd, tmp = tempfile.mkstemp(prefix=".auto-enroll-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, root / STATE_NAME)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _log(root: Path, entry: dict):
    with (root / LOG_NAME).open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


@contextmanager
def _scan_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with _thread_lock, (root / LOCK_NAME).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def _screening_idle(code: str, lock_dir: Path | None):
    """Yield False while a screening run holds this strategy's lock (records may be mid-write)."""
    path = None if lock_dir is None else lock_dir / f"strategy-{hashlib.sha256(code.encode()).hexdigest()}.lock"
    if path is None or not path.is_file():
        yield True
        return
    with path.open("r") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _screen_lock_dir() -> Path | None:
    try:
        from ..screen.core import _validation_lock_dir, validation_log_path
        return _validation_lock_dir(validation_log_path(None).resolve())
    except Exception:
        return None


# ── counting and placement ─────────────────────────────────────────────────────
def _worker_of(pipeline: str, assignments: dict, hosts: dict) -> str:
    worker = assignments.get(pipeline)
    host = hosts.get(worker) if worker else None
    return worker if host is not None and getattr(host, "enabled", False) else LOCAL


def _counts(ids, assignments, hosts) -> dict:
    counts = {}
    for pid in ids:
        w = _worker_of(pid, assignments, hosts)
        counts[w] = counts.get(w, 0) + 1
    return counts


def place(inventory, hosts: dict, load: dict, cfg: dict, caps: dict | None = None, *, bursts=None,
          local_total=None, local_free=None, pending=None) -> tuple[str | None, str]:
    """Pick a station through the compute ledger: a usable Windows workstation with room, else the
    Mac with room, else None and the reason. ``load`` maps station → pipelines running there;
    ``pending`` maps station → MiB placed earlier in this scan (not yet in its live free memory)."""
    from ..compute_pool import choose_shadow_station, pool_settings

    extra = {} if local_free is None else {"local_free": local_free()}
    return choose_shadow_station(inventory, hosts, load, pool_settings(cfg), caps=caps, bursts=bursts,
                                 local_total=local_total, pending=pending, **extra)


# ── scan ────────────────────────────────────────────────────────────────────────
def scan(root: Path, strategies_dir: Path, cfg: dict, symbols: dict, *, inventory=None, hosts=None,
         bridge_view=None, screen_lock_dir="auto", bursts=None, local_total=None, local_free=None) -> dict:
    """Run one enrolment pass and return the current view. Safe to call concurrently / after restarts."""
    from .assignments import assign, read_assignments

    settings = auto_settings(cfg)
    hosts = hosts or {}
    lock_dir = _screen_lock_dir() if screen_lock_dir == "auto" else screen_lock_dir
    with _scan_lock(root):
        state = read_state(root)
        state.update(enabled=settings["enabled"], last_scan=_now())
        if not settings["enabled"]:
            _write_state(root, state)
            return view(root, cfg, hosts=hosts, state=state)
        existing = {}
        for journal in journals(root):
            config, _ = journal.info()
            existing[(config["strategy"], config["version"], config["symbol"])] = config["id"]
        ids = list(existing.values())
        assignments = read_assignments(root)
        load = None      # station → pipelines actually running there; computed with the first inventory
        pending = {}     # station → MiB placed in this scan (live free memory does not include it yet)
        legacy_summary = _read_json(strategies_dir / SUMMARY_NAME)
        old = state["decisions"]
        decisions = {}
        inv_cache, view_cache = [], []

        def decide(key, event, **fields):
            row = {"status": event, **fields}
            prev = old.get(key) or {}
            decisions[key] = {**row, "since": prev.get("since") if (prev.get("status"), prev.get("reason")) ==
                              (event, fields.get("reason")) and prev.get("since") else _now()}
            if (prev.get("status"), prev.get("reason")) != (event, fields.get("reason")):
                _log(root, {"at": _now(), "event": event, **fields})

        from ..strategies.loader import CODE_RE
        candidates = []
        for code_dir in sorted(strategies_dir.iterdir()) if strategies_dir.is_dir() else []:
            if not CODE_RE.fullmatch(code_dir.name) or code_dir.is_symlink() or not code_dir.is_dir():
                continue
            record = _read_json(code_dir / RECORD_NAME)
            if record is None:
                continue
            at = record.get("screened_at") if isinstance(record, dict) else None
            candidates.append((str(at or ""), code_dir.name, code_dir))
        for _, code, code_dir in sorted(candidates):
            with _screening_idle(code, lock_dir) as idle:
                if not idle:
                    if code in {k.split("@")[0] for k in old}:   # keep the last known decision
                        decisions.update({k: v for k, v in old.items() if k.split("@")[0] == code})
                    continue
                record = _read_json(code_dir / RECORD_NAME)
                v2_record = isinstance(record, dict) and record.get("ruleset_id") == "two_round_v2"
                summary = None if v2_record else legacy_summary
                unreadable_summary = isinstance(summary, dict) and summary.get("__unreadable__")
                result = evaluate(code_dir, symbols, None if unreadable_summary else summary)
                if result is None:
                    continue
                version = result["version"]
                key = f"{code}@v{version}" if version is not None else f"{code}@-"
                base = {"strategy": code, "version": version}
                if not result["ok"]:
                    decide(key, "skipped", **base, reason=result["reason"])
                    continue
                if unreadable_summary:
                    decide(key, "pending", **base, reason="篩選總表暫時無法讀取，稍後再判斷相關性")
                    continue
                symbol = result["symbol"]
                base["symbol"] = symbol
                pid = pipeline_id(code, version, symbol)
                have = existing.get((code, version, symbol))
                if have is not None:
                    if have == pid and pid not in state["enrolled"]:
                        state["enrolled"][pid] = {**base, "pipeline": pid, "at": _now(), "note": "重啟後補記"}
                        decide(key, "enrolled", **base, pipeline=pid, reason="已存在，重啟後補記")
                    elif have in state["enrolled"]:
                        prev = old.get(key) or {}
                        keep = {k: prev[k] for k in ("source", "worker") if k in prev}
                        decide(key, "enrolled", **base, pipeline=have, **keep,
                               reason=prev.get("reason") if prev.get("status") == "enrolled" else "已自動加入")
                    else:
                        decide(key, "existing", **base, pipeline=have, reason=f"已有同版本管道 {have}（非自動加入）")
                    continue
                r2_ok, r2_why = second_round_gate(code, version)
                if not r2_ok:
                    decide(key, "pending" if v2_record else "skipped", **base,
                           reason=r2_why if v2_record else "舊制通過不進第二輪，不再自動加入影子（要上線須升版本走兩輪制）")
                    continue
                source = settings["sources"].get(symbol)
                if not source:
                    decide(key, "pending", **base, reason=f"未設定 {symbol} 的自動加入行情來源")
                    continue
                if bridge_view is not None and not view_cache:
                    view_cache.append(bridge_view())
                if bridge_view is not None and not live_symbol_ok(view_cache[0], source, symbol):
                    decide(key, "pending", **base, reason=f"來源 {source} 目前沒有 {symbol} 的實時行情")
                    continue
                if len(ids) >= settings["max_pipelines"]:
                    decide(key, "pending", **base, reason=f"已達總管道上限（{settings['max_pipelines']}）")
                    continue
                if not inv_cache:
                    inv_cache.append(list(inventory() if callable(inventory) else (inventory or [])))
                rows = inv_cache[0]
                if any(r.get("state") == "checking" and hosts.get(r.get("id")) is not None for r in rows):
                    decide(key, "pending", **base, reason="工作站狀態檢查中，稍後再分配")
                    continue
                if load is None:
                    from ..compute_pool import shadow_load
                    load = shadow_load(ids, assignments, hosts, rows)
                worker, why = place(rows, hosts, load, cfg, settings["max_per_worker"], bursts=bursts,
                                    local_total=local_total, local_free=local_free, pending=pending)
                if worker is None:
                    decide(key, "pending", **base, reason=why)
                    continue
                try:
                    register_default(root, pid, code_dir, source, cfg, symbols, expected_version=version)
                except (ValueError, OSError, KeyError) as exc:
                    decide(key, "pending", **base, reason=f"建立管道失敗：{exc}")
                    continue
                note = result["note"]
                if worker != LOCAL:
                    try:
                        assign(root, hosts, pid, worker)
                    except ValueError as exc:
                        worker, note = LOCAL, f"{note}；指派 {worker} 失敗，改由 Mac 運行：{exc}"
                ids.append(pid)
                load.setdefault(worker, []).append(pid)
                from ..compute_pool import pool_settings
                pending[worker] = pending.get(worker, 0) + pool_settings(cfg)["cost_mib"]["shadow_pipeline"]
                existing[(code, version, symbol)] = pid
                state["enrolled"][pid] = {**base, "pipeline": pid, "source": source, "worker": worker,
                                          "at": _now(), "note": note}
                decide(key, "enrolled", **base, pipeline=pid, source=source, worker=worker, reason=note)
        state["decisions"] = decisions
        _write_state(root, state)
        return view(root, cfg, hosts=hosts, state=state)


def view(root: Path, cfg: dict, *, hosts=None, state=None) -> dict:
    """Counts vs caps plus pending/skipped reasons, for the listing API and the page."""
    from .assignments import read_assignments

    hosts = hosts or {}
    try:
        settings = auto_settings(cfg)
        error = None
    except ValueError as exc:
        settings, error = {"enabled": False, "max_pipelines": 0, "max_per_worker": {}, "sources": {},
                           "interval_s": DEFAULTS["interval_s"]}, str(exc)
    state = read_state(root) if state is None else state
    ids = [j.directory.name for j in journals(root)]
    try:
        assignments = read_assignments(root)
    except ValueError:
        assignments = {}
    counts = _counts(ids, assignments, hosts)
    caps = settings["max_per_worker"]
    workers = {w: {"count": counts.get(w, 0), "cap": cap} for w, cap in caps.items() if w == LOCAL or w in hosts}
    for w, n in counts.items():
        workers.setdefault(w, {"count": n, "cap": caps.get(w)})
    workers.setdefault(LOCAL, {"count": 0, "cap": caps.get(LOCAL)})
    decisions = state.get("decisions", {})
    pick = lambda status: [dict(v, key=k) for k, v in sorted(decisions.items()) if v.get("status") == status]
    return {"enabled": settings["enabled"], "error": error, "interval_s": settings["interval_s"],
            "total": {"count": len(ids), "cap": settings["max_pipelines"]}, "workers": workers,
            "sources": settings["sources"], "last_scan": state.get("last_scan"),
            "auto": sorted(state.get("enrolled", {})), "pending": pick("pending"), "skipped": pick("skipped")}


def annotate(rows: list[dict], root: Path, strategies_dir: Path) -> list[dict]:
    """Tag listing rows with ``auto`` and, when a newer frozen version exists, ``older_version``."""
    from ..stratgen.freeze import read_freeze

    auto = read_state(root).get("enrolled", {})
    current = {}
    for row in rows:
        config = row["config"]
        code = config.get("strategy")
        if code not in current:
            fz = read_freeze(strategies_dir / code) if isinstance(code, str) and code else None
            cur = fz.get("current") if isinstance(fz, dict) else None
            current[code] = cur.get("version") if isinstance(cur, dict) else None
        newer = current[code]
        row["auto"] = config.get("id") in auto
        row["newer_version"] = newer if isinstance(newer, int) and newer > config.get("version", 0) else None
    return rows


class AutoEnroller:
    """Background periodic scan started with the console."""

    def __init__(self, run_scan, interval_s):
        self._run, self._interval = run_scan, interval_s
        self._stop = Event()
        self._thread = None
        self.last_error = None

    def start(self):
        self._thread = Thread(target=self._loop, daemon=True, name="shadow-auto-enroll")
        self._thread.start()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self._run()
                self.last_error = None
            except Exception as exc:          # never kill the console over a scan
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self._interval())

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
