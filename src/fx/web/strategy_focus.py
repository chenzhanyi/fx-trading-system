"""Project the next formal step from existing decisions. Catalog reads never submit work."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
import sqlite3

from ..screen import batch_state, tune_gate
from ..screen.core import read_record, validation_pending_path
from ..screen.diagnose_sources import ERROR_LABELS, READ_ERRORS, document, identity, job_receipts, sheet_info
from ..screen.v2_holdout_status import second_round_verdict
from ..screen.v2_lineage import frozen_metadata
from ..shadow.readonly import pipeline_ids
from ..shadow.runner import journal_for, registration_symbols
from ..stratgen.freeze import effective_deps, read_freeze
from .api import RERUN_TFS, ApiError, _file_stat_signature
from .device_links import simulated_source
from .feed_provenance import _stamp, shadow_directory
from .formal_tuning import _Registry
from .projection_shadow import SHADOW_STALE_SECONDS

PROJECTION_ERRORS = READ_ERRORS + (ApiError,)


def _focus(group, label, reason, href, action, subgroup=None, *, attention=False):
    result = dict(group=group, label=label, reason=reason, href=href, action=action)
    if subgroup:
        result["subgroup"] = subgroup
    if attention:
        result["attention"] = True
    return result


def _other(row, subgroup, label, reason="", *, page="strategies", action="查看策略", attention=False):
    return _focus("other", label, reason, f"#/{page}/{row['code']}", action, subgroup, attention=attention)


def _screen(row, label, reason, *, attention=False):
    return _focus("screen", label, reason, f"#/screen/{row['code']}", "查看篩選", attention=attention)


def _tune(row, label, reason, *, attention=False):
    return _focus("tune", label, reason, f"#/screen/{row['code']}?view=tuning", "查看正式調優", attention=attention)


def _initial(row):
    code, lc = row["code"], row["lifecycle"]
    gen = (row.get("gen") or {}).get("state")
    if (row.get("builtin") or lc == "builtin" or code in {"ma_cross_demo", "xau_ma_acceptance"}
            or (row.get("name") or "").endswith(("（測試專用）", "（示例）"))):
        return _other(row, "示例與驗收", "內置或驗收示例", "供系統示範與驗收。")
    if gen == "eliminated":
        return _other(row, "淘汰", "生成流程已淘汰", page="gen", action="查看生成紀錄")
    if gen in ("zero_trades", "tunable_failed"):
        return _other(row, "待重調", "需要重新調整", "校驗沒有成交。" if gen == "zero_trades" else "轉調參未通過。",
                      page="gen", action="查看生成紀錄")
    if gen in ("skipped", "cancelled", "engine_gap"):
        return _other(row, "擱置", "生成流程已停下", (row.get("gen") or {}).get("label") or "",
                      page="gen", action="查看生成紀錄")
    if row.get("unstable") or row.get("load_error") or lc in ("load_error", "mismatch"):
        return _other(row, "待確認", "策略版本待確認", "請核對規則單與程式。", attention=True)
    if row["freeze"].get("status") != "frozen":
        return _other(row, "草稿", "草稿尚未凍結", "待完成實現、校驗及凍結。")
    if row["freeze"].get("deps_changed"):
        return _other(row, "待確認", "凍結後有改動", "需重新核對引擎與校驗結果。", attention=True)
    screen = row["screen"]
    if (lc == "historical" or screen.get("legacy_disposition") in {"preserved", "closed", "deferred", "review"}
            or screen.get("state") == "current" and screen.get("ruleset_id") != "two_round_v2"):
        return _other(row, "舊版", "舊版篩選或處置", "沿用此版本的既有紀錄。", page="screen", action="查看舊版紀錄")
    if lc in ("eliminated", "redundant"):
        reason = "與已保留的策略重複。" if lc == "redundant" else row["lifecycle_label"]
        return _other(row, "淘汰", "本版篩選未通過", reason, page="screen", action="查看篩選結果")
    if lc == "batch_cancelled":
        return _other(row, "擱置", "所屬篩選批次已取消", page="screen", action="查看篩選")
    if lc == "undecided":
        return _other(row, "待確認", "篩選尚無定論", page="screen", action="核對篩選紀錄")
    return None


class _Evidence:
    def __init__(self, server):
        self.server = server
        self.app = server.app
        self.root = self.app.strategies_dir.parent
        self.settings = server.console.settings or {}
        self.now = datetime.now(timezone.utc)
        self.tune_reason = tune_gate.list_tune_reason_reader()

    @cached_property
    def registry(self):
        return _Registry.load(self.root)

    @cached_property
    def jobs(self):
        return job_receipts(self.app.runs_dir, set(), project_root=self.root)[0]

    @cached_property
    def validation_uses(self):
        path = self.server.console.validation_log
        if path.is_symlink():
            raise ValueError("驗證紀錄待核對")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return set()
        fields = (line.split("\t") for line in lines)
        return {(f[1], f[3], f[4]) for f in fields if len(f) >= 5}

    def research(self, candidates):
        # Read a single receipt on a detail page. Catalogs share one research snapshot.
        remote = getattr(self.server, "research", None)
        if remote is not None:
            view = remote.snapshot()
            if not view.get("available"):
                return {}, []
            tune = view.get("tune") or {}
            if len(candidates) == 1:
                row, current, _ = candidates[0]
                code = row["code"]
                status, receipt = remote.request("GET", f"/api/screen/{code}/tuning")
                if status != 200 or receipt.get("code") != code or identity(receipt) != identity(current):
                    return {}, []
                return {code: receipt}, tune.get("active") or []
            _, data = remote.request("GET", "/api/screen")
            rows = data["strategies"]
        else:
            rows = [dict(code=r["code"], freeze=r["freeze"], record_state=r["screen"]["state"], tune_required=reason)
                    for r, _, reason in candidates]
            self.server.formal_tuning.catalog(rows)
            tune = self.server.optimizer.summary()
        by_code = {r["code"]: r for r in rows}
        formal = {}
        for row, current, reason in candidates:
            source = by_code.get(row["code"]) or {}
            freeze = source.get("freeze") or {}
            if (freeze.get("status") == "frozen" and freeze.get("version") == current["version"]
                    and source.get("record_state") == row["screen"]["state"] and source.get("tune_required") == reason):
                formal[row["code"]] = source.get("formal_tuning")
        return formal, tune.get("active") or []

    @cached_property
    def pipelines(self):
        root = shadow_directory(self.server)
        found, complete = [], True
        for name in pipeline_ids(root):
            try:
                # Journal.info selects just the registration and current status in one
                # mode=ro statement. No quote/trade scan, replay, or full ledger copy.
                cfg, status = journal_for(root, name).info()
                if not isinstance(cfg, dict) or cfg.get("id") != name or not isinstance(status, dict):
                    raise ValueError("影子管道紀錄不符")
            except (OSError, ValueError, TypeError, sqlite3.Error):
                complete = False
                continue
            found.append((name, cfg, status))
        return found, complete

    @cached_property
    def report(self):
        from ..live.auto_preview import latest_report
        return latest_report(self.app.data_dir)

    @cached_property
    def symbols(self):
        return registration_symbols()

    @cached_property
    def tradable(self):
        return self.server.live_mounts._tradable()

    def mount_proof(self, row, current, second, name, start, as_of):
        # The scheduled report records the five existing mount decisions before the
        # account-specific preview checks. Its overall trial verdict has different rules.
        cutoff = _stamp(self.report.get("cutoff"))
        if (cutoff is None or cutoff > self.now or self.report.get("slot") != self.now.date().isoformat()
                or cutoff.date() != self.now.date()):
            return False
        code, version = row["code"], current["version"]
        for item in self.report.get("candidates", ()):
            if (item.get("pipeline"), item.get("strategy"), item.get("symbol")) != (
                    name, f"{code}:v{version}", row["symbol"]):
                continue
            proof = item.get("evidence") or {}
            observed = _stamp(proof.get("as_of"))
            if (observed is None or not start <= observed <= as_of
                    or not 0 <= (cutoff - observed).total_seconds() <= SHADOW_STALE_SECONDS
                    or not second.get("reservation_id")
                    or (proof.get("family"), proof.get("reservation_id")) != (second.get("family_id"), second["reservation_id"])
                    or proof.get("program_sha256") != current["code_sha256"]
                    or proof.get("engine_sha256") != current["deps"]["combined"]
                    or not batch_state.valid_digest(proof.get("shadow_sha256"))
                    or not batch_state.valid_digest(proof.get("audit_sha256"))):
                continue
            required = {"frozen", "screen", "holdout", "shadow", "symbol"}
            checks = [c for c in item["checks"] if c.get("key") in required]
            if len(checks) == len(required) and {c["key"] for c in checks if c.get("passed") is True} == required:
                return True
        return False

    def second_round(self, row):
        # These are verdict receipts only. No historical market data or holdout execution.
        section = dict(self.settings.get("screen_v2") or {})
        for key in ("family_ledger", "second_round_audit", "cohort_dir"):
            if section.get(key) and not Path(section[key]).is_absolute():
                path = Path(section[key])
                section[key] = str(self.app.data_dir.joinpath(*path.parts[1:]) if path.parts[:1] == ("data",)
                                   else self.root / path)
        return second_round_verdict(row["code"], row["freeze"]["version"], settings={"screen_v2": section})

    def current_candidate(self, row, current):
        from ..screen import v2_correlation as cohort
        from ..shadow.runner import check_registrable
        directory = self.app.strategies_dir / row["code"]
        files = (directory / "篩選記錄.json", directory / "凍結.json")
        before = tuple(_file_stat_signature(p.stat()) for p in files)
        rec = read_record(directory) or {}
        if (identity(rec) != identity(current) or not batch_state.valid_digest(rec.get("rules_hash"))
                or rec.get("first_round_passed") is not True
                or rec.get("passed") is not True or rec.get("symbol") != row["symbol"]
                or rec.get("ruleset_id") != "two_round_v2"):
            return None
        _, checked, symbol, timeframe = check_registrable(directory, self.symbols, expected_version=current["version"])
        if identity(checked) != identity(current) or (symbol, timeframe) != (row["symbol"], row["timeframe"]):
            return None
        lineage = rec.get("lineage") or {}
        kind = cohort._class_from_record(rec)
        symbol, kind = cohort._identity(row["symbol"], kind)
        raw = Path((self.settings.get("screen_v2") or {}).get("cohort_dir") or "data/screen_v2/cohorts")
        root = (self.app.data_dir.joinpath(*raw.parts[1:]) if raw.parts[:1] == ("data",) else self.root / raw)
        # The qualification tests are pure reads. Instead of creating or waiting for the
        # writer's lock, verify the same published files bracket the catalog observation.
        artifact = root / f"{symbol}-{kind}.json"
        artifact_before = _file_stat_signature(artifact.stat())
        ok, _ = cohort._is_current_candidate_locked(
            row["code"], symbol, rec.get("family_id") or lineage.get("family_id"), f"{row['code']}:v{current['version']}",
            rec.get("rules_hash"), kind, strategies_dir=directory.parent, cohort_dir=root)
        if (ok and before == tuple(_file_stat_signature(p.stat()) for p in files)
                and artifact_before == _file_stat_signature(artifact.stat())
                and not batch_state.cohort_publisher(self.root / ".cache", root, symbol, kind)):
            return rec
        return None


def _after_first(row, current, evidence):
    candidate = evidence.current_candidate(row, current)
    if not candidate:
        return _other(row, "待確認", "首輪候選資格待核對", page="screen", action="核對篩選")
    second = evidence.second_round(row)
    if second.get("passed") is not True:
        state = second.get("state")
        if state in ("none", "reserved"):
            return _screen(row, "等待第二輪結論" if state == "reserved" else "待第二輪驗證", "本版已通過首輪及相關性去重。")
        return _other(row, "淘汰" if state == "failed" else "待確認",
                      "第二輪未通過" if state == "failed" else "第二輪紀錄待核對",
                      second.get("detail", ""), page="screen", action="查看篩選")
    admitted = _stamp(second.get("completed_at"))
    first = _stamp(candidate.get("screened_at"))
    family = candidate.get("family_id") or (candidate.get("lineage") or {}).get("family_id")
    if (not second.get("reservation_id") or second.get("symbol") != row["symbol"]
            or not family or second.get("family_id") != family
            or first is None or admitted is None or not first <= admitted <= evidence.now):
        return _other(row, "待確認", "第二輪收據待核對", "需確認當版的家族與完成時間。", page="screen", action="核對篩選")
    pipes, complete = evidence.pipelines
    observing = stale = None
    for name, cfg, status in pipes:
        if ((cfg.get("strategy"), cfg.get("version"), cfg.get("symbol")) !=
            (row["code"], current["version"], row["symbol"])
                or cfg.get("simulated") is True or cfg.get("test") or name.startswith(("test-", "drill-"))
                or simulated_source(cfg.get("source"), cfg)
                or simulated_source(status.get("last_bar_source"), {})):
            continue
        stale = name
        engine = (effective_deps(current) or {}).get("combined")
        if (cfg.get("simulated") is not False or not cfg.get("source") or cfg.get("timeframe") != row["timeframe"]
                or not engine
                or (cfg.get("sheet_sha256"), cfg.get("code_sha256"), cfg.get("deps_sha256")) !=
                (current["sheet_sha256"], current["code_sha256"], engine)):
            continue
        last = _stamp(status.get("last_bar_time"))
        as_of = _stamp(status.get("as_of"))
        start = _stamp(cfg.get("start"))
        if (status.get("state") not in {"current", "running", "active", "ok"} or None in (last, as_of, start)
                or not admitted <= start <= last <= as_of <= evidence.now
                or (evidence.now - last).total_seconds() > SHADOW_STALE_SECONDS):
            continue
        observing = name
        try:
            if (engine == (current.get("deps") or {}).get("combined") and row["symbol"] in evidence.tradable
                    and evidence.mount_proof(row, current, second, name, start, as_of)):
                return _focus("live", "可評估實盤", "今日報告已核對本版的五項掛載條件。", "#/real", "查看掛載資格")
        except READ_ERRORS:
            pass  # A missing mount report cannot invalidate a separately verified observation.
    if observing:
        return _focus("observing", "影子觀察中", "本版已收到即時行情，掛載資格仍待確認。", f"#/shadow/{observing}", "查看影子管道")
    if stale:
        return _focus("other", "影子狀態待確認", "當版管道的回報或指紋待核對。", f"#/shadow/{stale}", "核對影子管道", "待確認",
                      attention=True)
    if not complete:
        return _other(row, "待確認", "影子登記待確認", "部分影子帳本暫時無法讀取。")
    return _focus("shadow", "可進影子", "本版已通過首輪、去重與第二輪驗證。",
                  f"#/strategies/{row['code']}", "查看影子登記")


def _formal(row, current, reason, formal, active_tune, evidence):
    code, version = row["code"], current["version"]
    if not formal:
        return _other(row, "待確認", "正式進度待確認", "等待研究派工回報當版紀錄。", page="screen", action="核對正式進度")
    phase = formal.get("state")
    if phase in {"first_batch_fail", "candidate_not_selected"}:
        return _focus("other", "正式調優未選出參數", "此版已停在首批調優。", f"#/screen/{code}?view=tuning", "查看調優紀錄", "淘汰")
    check = (code, current["sheet_sha256"], current["code_sha256"])
    if (check in evidence.validation_uses or validation_pending_path(evidence.server.console.validation_log, *check).exists()):
        return _other(row, "待確認", "本版驗證紀錄待核對", "已有驗證段使用或預約紀錄。", page="screen", action="核對篩選")
    if reason is None and phase in {"screen", "done"}:
        jobs = evidence.jobs.get((code, identity(current)), [])
        job = jobs[-1] if jobs else {}
        state, cause = job.get("state"), job.get("cause")
        if state in {"queued", "running"}:
            return _screen(row, "正式篩選已派工", "本版正在排隊或執行。")
        if state == "interrupted" or state == "error" and cause not in {"eligibility", "validation", "program", "unknown"}:
            return _screen(row, "正式篩選中斷", ERROR_LABELS.get(cause, "上次執行中斷") + "，需核對後接續。", attention=True)
        if state or phase == "done":
            return _other(row, "待確認", "送篩結果待核對", "已有派工紀錄，尚未核實當版結果。",
                          page="screen", action="核對篩選")
        return _screen(row, "已選參，待正式篩選", "本版已有正式選參收據。")
    if reason == tune_gate.REASON:
        if phase in {"grid", "error"}:
            match, fault = evidence.registry.find(code, current)
            if formal.get("grid_progress") and (not match or fault):
                return _other(row, "待確認", "原調優批次待核對", page="screen", action="核對正式進度")
            if match and not fault:
                stage = match[2]
                if stage.get("phase") != phase:
                    return _other(row, "待確認", "正式調優紀錄更新中", page="screen", action="核對正式進度")
                grid = stage.get("grid") or {}
                progress = formal.get("grid_progress")
                if progress:
                    if (not grid.get("batch_id") or not grid.get("client_ref")
                            or (progress.get("id"), progress.get("client_ref")) != (grid["batch_id"], grid["client_ref"])
                            or phase == "error" and (stage.get("resume") or {}).get("job") != "grid"):
                        return _other(row, "待確認", "正式調優紀錄更新中", page="screen", action="核對正式進度")
                else:
                    worker = next((b for b in active_tune if (b.get("id"), b.get("strategy"), b.get("version")) ==
                                   (grid.get("batch_id"), code, version)), {})
                    progress = {"status": worker.get("status"), "memory": "記憶體" in str(worker.get("message"))}
                if blocked := progress.get("retry_blocked_reason"):
                    return _tune(row, "原調優批次無法接續", blocked, attention=True)
                if progress.get("status") == "paused":
                    why = "工作站記憶體不足，等待恢復。" if progress.get("memory") else "等待工作站恢復。"
                    return _tune(row, "正式調優暫停", why, attention=True)
                if phase == "error" and stage.get("resume"):
                    if progress.get("status") in {"running", "queued"}:
                        return _tune(row, "原批次正在重試", "等待工作站回傳結果。")
                    return _tune(row, "正式調優中斷", "部分候選回測失敗，請查看原批次。", attention=True)
        if phase in {"waiting", "pending", "grid", "scan", "mark", "retune", "review", "manual", "auto_off"}:
            return _tune(row, formal["label"], "等待啟動自動派工。" if phase == "auto_off" else "本版可沿正式調優流程推進。",
                         attention=phase in {"review", "auto_off"})
    return _focus("other", formal.get("label") or "正式進度待確認", "需核對原批次及當版紀錄。",
                  f"#/screen/{code}?view=tuning", "核對正式進度", "待確認", attention=phase in {"paused", "error", "refused"})


def attach(server, rows):
    evidence = _Evidence(server)
    pending = []
    for row in rows:
        try:
            initial = _initial(row)
            if initial:
                row["focus"] = initial
                continue
            directory = evidence.app.strategies_dir / row["code"]
            if directory.is_symlink() or (directory / "凍結.json").is_symlink():
                raise ValueError("凍結目錄或紀錄不符")
            current = (read_freeze(directory) or {}).get("current")
            if not identity(current) or current["version"] != row["freeze"].get("version"):
                raise ValueError("凍結紀錄不符")
            flow = document(directory / "流程狀態.json") or {}
            blocked = flow.get("tunable_blocked") or {}
            meta = current.get("screen_v2") or {}
            reason = evidence.tune_reason(directory, current["version"]) if meta.get("classification") == "B" else None
            if (blocked.get("version"), blocked.get("code_sha256")) == (current["version"], current["code_sha256"]):
                row["focus"] = _other(row, "待重調", "轉調參未通過", "保留原凍結版，等待重新調整。",
                                     page="gen", action="查看生成紀錄")
            elif reason == tune_gate.EXCLUDED_REASON:
                row["focus"] = _focus("other", "首批調優未通過", "首批沒有找到表現穩定的參數組合，本版不會自動送篩。",
                                     f"#/screen/{row['code']}?view=tuning", "查看調優紀錄", "淘汰")
            elif row["lifecycle"] == "pending_cohort":
                row["focus"] = _screen(row, "等待相關性去重", "本版仍在首輪篩選流程。")
            elif row["lifecycle"] == "passed":
                row["focus"] = _after_first(row, current, evidence)
            elif not current.get("screen_v2"):
                row["focus"] = _other(row, "舊版", "舊版尚待處置", "缺少當版兩輪制分類。", page="screen", action="查看舊版紀錄")
            elif frozen_metadata(row["code"], current, check_sources=True)["classification"] == "A":
                row["focus"] = _other(row, "待重調", "待轉成可調版本", "此版參數固定，轉版後再進正式調優。")
            elif (row.get("verify") or {}).get("current") is not True or row["verify"].get("passed") is not True:
                row["focus"] = _other(row, "待確認", "當版校驗待確認")
            else:
                pending.append((row, current, reason))
        except PROJECTION_ERRORS:
            row["focus"] = _other(row, "待確認", "當版證據待確認", "請核對策略及原始紀錄。")
    if not pending:
        return
    try:
        catalog, active_tune = evidence.research(pending)
    except PROJECTION_ERRORS:
        catalog, active_tune = {}, []
    for row, current, reason in pending:
        try:
            row["focus"] = _formal(row, current, reason, catalog.get(row["code"]), active_tune, evidence)
        except PROJECTION_ERRORS:
            row["focus"] = _other(row, "待確認", "正式進度待確認", page="screen", action="核對正式進度")


def _manual_tuning_available(row, frozen):
    """Only offer extra research on a verified, adjustable version that has stopped advancing."""
    focus, freeze, verify = row["focus"], row["freeze"], row.get("verify") or {}
    if (focus.get("group") != "other" or focus.get("subgroup") not in {"淘汰", "待重調"}
            or not row.get("has_code") or row.get("timeframe") not in RERUN_TFS
            or row.get("load_error") or row.get("unstable") or freeze.get("deps_changed")
            or freeze.get("trades_conflict") or freeze.get("simulation_unverified")
            or verify.get("current") is not True or verify.get("passed") is not True):
        return False
    try:
        meta = frozen_metadata(row["code"], frozen, check_sources=True)
    except PROJECTION_ERRORS:
        return False
    source = meta.get("source_evidence") or meta["family_source_evidence"]
    return meta["classification"] == "B" and source.get("tunable_parameters") is True


def generation_progress(server, detail):
    """Read the formal verdict for the current rulesheet shown by the generation owner."""
    try:
        code = detail["code"]
        service = detail.get("generation_service")
        if service is not None and (service.get("available") is not True or service.get("state") != "running"
                                    or not detail.get("expected")):
            return None
        directory = server.console.strategy_dir(code)
        if directory.name != code or not isinstance(detail.get("sheet"), str):
            return None
        files = [directory / n for n in ("規則單.md", "strategy.py", "凍結.json", "流程狀態.json")]
        if any(p.is_symlink() for p in files):
            return None
        before = tuple(_file_stat_signature(p.stat()) for p in files)
        doc = document(directory / "凍結.json") or {}
        frozen = doc.get("current")
        if not identity(frozen) or doc.get("code") != code or sheet_info(detail["sheet"])[1] != frozen["sheet_sha256"]:
            return None
        row = server.console._read_strategy(directory, {}, lint_mode="skip")
        gen = row.get("gen") or {}
        if (row["freeze"].get("status") != "frozen" or row["version"] != frozen["version"]
                or row["freeze"].get("version") != frozen["version"] or not detail.get("updated")
                or gen.get("state") not in ("frozen", "freezable") or gen.get("updated") != detail["updated"]):
            return None
        attach(server, [row])
        if before == tuple(_file_stat_signature(p.stat()) for p in files):
            return {"version": frozen["version"], "timeframe": row.get("timeframe"),
                    "symbol": row.get("symbol"), "can_explore": _manual_tuning_available(row, frozen),
                    **row["focus"]}
    except PROJECTION_ERRORS + (sqlite3.Error, IndexError, OverflowError):
        pass
    return None
