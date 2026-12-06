"""Re-evaluate the documented legacy stop of one registered first round."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import fcntl
import json
from pathlib import Path

import main_batch_screening as screening
from fx.operations.batches import FIRST_ROUND_HOLD, batch_control_lock, legacy_stop_keys
from fx.screen.v2_correlation import CODE_RE, _atomic_json
from fx.screen.v2_rules import canonical_hash


IDENTITY = ("version", "sheet_sha256", "code_sha256")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    require(not path.is_symlink(), f"無法核對符號連結 {path.name}")
    return json.loads(path.read_bytes())


def require_controls_clear(co, controls):
    require(not any((p / flag).exists() for p in (controls, co.STATE_DIR) for flag in ("CANCEL", "PAUSE")),
            "此批仍在暫停或取消狀態")


def completed_review(checkpoint, number, review_id):
    completed = (checkpoint.get("completed") or {}).get(str(number)) or {}
    if previous := completed.get("first_round_halt_review"):
        require(review_id in (None, previous["review_id"]), "本次覆核與已保存裁定不同")
        return {**previous, "state": "already_reconciled", "applied": False}
    return None


def validate_plan(root, report, batch):
    book = read(root / ".cache/inbox/轉換計劃.json")
    plans = [plan for plan in [book.get("active"), *book["history"]]
             if plan and plan["id"] == report["plan_id"]]
    require(len(plans) == 1, "無法唯一核對原生成計劃")
    plan = plans[0]
    require(plan["state"] == report["generation_state"]
            and plan["settings"].get("origin_family_ids") == batch["family_ids"]
            and plan["settings"].get("source_fingerprints") == {
                k: v["fingerprint"] for k, v in batch["idea_snapshots"].items()},
            "原生成計劃與批次鎖定的來源不符")
    def identities(items):
        return [(i["key"], i.get("code"), i["status"]) for i in items]
    require(identities(plan["items"]) == identities(report["items"])
            and [i["key"] for i in plan["items"]] == batch["keys"]
            and set(report["screen"]) == set(batch["keys"]), "原生成計劃或停批報告的項目不符")
    return plan


def checked_score(directory, current, family, batch_sha256):
    from fx.screen.core import read_record

    require(not (directory / "篩選記錄.json").is_symlink(), f"{directory.name} 首輪收據不是一般檔案")
    rec = read_record(directory)
    require(rec and rec.get("ruleset_id") == "two_round_v2" and rec.get("code") == directory.name
            and all(rec.get(k) == current[k] for k in IDENTITY)
            and rec.get("family_id") == family and rec.get("lineage", {}).get("family_id") == family
            and not rec.get("cancelled_batch_sha256") and rec.get("pending_batch_sha256") in (None, batch_sha256)
            and rec.get("published_batch_sha256") in (None, batch_sha256),
            f"{directory.name} 尚缺原凍結版本的兩輪制首輪收據")
    return rec


def inspect(co, report, batch, held):
    plan = validate_plan(co.FORMAL_ROOT, report, batch)
    source = co.verify_batch_still_eligible(batch, allow_imported_plan_id=plan["id"])
    screen, items, score_ids = deepcopy(report["screen"]), [], {}
    for item in report["items"]:
        key, code = item["key"], item.get("code")
        row = screen[key]
        require(row.get("code") == code, f"{key} 篩選收據的代號與計劃不同")
        if item["status"] != "done":
            continue
        require(isinstance(code, str) and CODE_RE.fullmatch(code), f"{key} 策略代號不符")
        directory = co.FORMAL_ROOT / "strategies" / code
        saved = item.get("freeze_evidence") or {}
        current = co.verified_freeze(code)
        require(current and all(current.get(field) and current[field] == saved.get(field) for field in IDENTITY),
                f"{code} 現行凍結與批次原版不符")
        family, fingerprint = batch["family_ids"][key], batch["idea_snapshots"][key]["fingerprint"]
        origin = read(directory / "流程狀態.json").get("origin") or {}
        require(screening.source_matches(origin, key, family, fingerprint, report["plan_id"]),
                f"{code} 現行來源、家族、指紋或計劃不符")
        if key in held:
            full_current = read(directory / "凍結.json")["current"]
            require(full_current.get("screen_v2") is None and saved.get("screen_v2") is None,
                    f"{code} 原停點不是舊版凍結")
            meta, result = screening.legacy_batch_outcome(directory, full_current, key, family, fingerprint)
            decision = result.get("legacy_disposition")
            detail = co.json_request(f"/api/screen/{code}/job")
            reason = (result or {}).get("reason") or "已核准資格，等待原版首輪收據"
            state = (decision or {}).get("status") or "pending"
            preview = {"key": key, "code": code, "version": current["version"], "status": state, "reason": reason}
            items.append(preview)
            if not screening.legacy_job_observed(detail, current["version"]):
                screen[key] = {**row, "state": "held", "reason": "原版首輪派工狀態仍待確認"}
            elif meta and detail.get("state") == "done" and detail.get("record_state") == "current":
                rec = checked_score(directory, current, family, batch["sha256"])
                require(rec["lineage"].get("classification") == meta["classification"], f"{code} 首輪分類不符")
                fields = ("version", "symbol", "timeframe", "stopped_at", "first_round_passed",
                          "statistical_passed", "lineage", "gates", "screened_at")
                screen[key] = {**{k: rec.get(k) for k in fields}, "code": code, "family_id": family,
                    "classification": meta["classification"], "family_n": co.family_n_from_record(rec),
                    "state": "already_screened", "category": "screen_record_present",
                    "job_id": detail.get("id"), "dispatch_worker": detail.get("worker"),
                    "worker_requested": detail.get("worker_requested"), "legacy_disposition": decision}
                preview["reason"] = "已核對原版首輪收據，待整批裁定"
            elif meta:
                screen[key] = {**row, "state": "held", "reason": reason}
            else:
                screen[key] = result
            if screen[key]["state"] == "held":
                preview.update(status="pending" if state == "qualified" else state, reason=screen[key]["reason"])
            row = screen[key]
        if row["state"] in ("done", "already_screened"):
            rec = checked_score(directory, current, family, batch["sha256"])
            require(row.get("version") == current["version"] and row.get("screened_at") == rec.get("screened_at"),
                    f"{code} 與原版的首輪結果時間不符")
            # These native statistical inputs survive a crash halfway through cohort publication.
            score_ids[code] = {k: rec.get(k) for k in (*IDENTITY, "symbol", "timeframe", "family_id",
                "screened_at", "rules_hash", "submission_request_id", "round1", "correlation_series")}
            score_ids[code]["gates"] = {gate: value for gate, value in (rec.get("gates") or {}).items()
                                        if gate not in ("A4", "correlation")}
    problem, details = co.terminal_hold_reason(plan, batch, screen)
    return screen, items, score_ids, source, problem, details


def run(co, batch_number, review_id=None):
    """Preview or apply under the same namespace lock the live coordinator uses."""
    from fx.screen.legacy_review import disposition_lock

    require(co.NAMESPACE == "main" and type(batch_number) is int and batch_number > 0, "請指定登記的主批")
    # Checkpoints are atomically replaced. Replaying a completed decision is a read even
    # while the next batch is in a long scheduler tick under the namespace lock.
    if saved := completed_review(co.load_checkpoint(), batch_number, review_id):
        return saved
    with (co.STATE_DIR / "coordinator.lock").open("a+") as lock, ExitStack() as locks:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("批次協調器忙碌，請稍後再核對") from None
        cp = co.load_checkpoint()
        if saved := completed_review(cp, batch_number, review_id):
            return saved
        completed = (cp.get("completed") or {}).get(str(batch_number), {})
        halt = cp.get("halted") or {}
        require(not completed and not cp.get("active_batch") and cp.get("next_batch") == batch_number
                and halt.get("batch") == batch_number and halt.get("reason") == FIRST_ROUND_HOLD,
                "這一批的首輪停點已變更")
        manifest = co.load_manifest()
        batch = next((b for b in manifest["batches"] if b["number"] == batch_number), None)
        require(batch and cp.get("manifest_sha256") == manifest["manifest_sha256"], "登記清單與停點不符")
        report_path = co.REPORTS / f"batch-{batch_number:02d}.json"
        require(Path(halt.get("report", "")) == report_path, "停點引用的批次報告不符")
        controls = co.cohort_control_dir(batch)
        require_controls_clear(co, controls)
        report = read(report_path)
        backup = controls / "first-round-halt-report.json"
        if prior := report.get("first_round_halt_review"):
            report = read(backup)
            require(canonical_hash(report) == prior["original_report_sha256"], "停批原報告備份與覆核收據不符")
        require(report.get("batch") == batch_number and report.get("batch_sha256") == batch["sha256"]
                and report.get("manifest_sha256") == manifest["manifest_sha256"]
                and report.get("keys") == batch["keys"] and report.get("stopped_at") == FIRST_ROUND_HOLD
                and report.get("source_locks") == {k: {**v, "family_id": batch["family_ids"][k]}
                    for k, v in batch["idea_snapshots"].items()}
                and (report.get("old_ledger_integrity") or {}).get("ok") is True,
                "停批報告與原清單、來源或保護帳本收據不符")
        held = legacy_stop_keys(report)
        require(held and set(report.get("screen_items_requiring_review") or ()) == set(held),
                "停批項目含其他待核實來源或派工問題")
        if review_id is not None:
            for code in sorted(report["screen"][key]["code"] for key in held):
                require(isinstance(code, str) and CODE_RE.fullmatch(code), "原停點的策略代號不符")
                locks.enter_context(disposition_lock(co.FORMAL_ROOT / "strategies" / code))
        screen, items, scores, source, problem, details = inspect(co, report, batch, held)
        result = {"batch": batch_number, "items": items, "applied": False}
        if problem:
            require(review_id is None, "仍有首輪收據待確認，請重新覆核")
            return {**result, "state": "blocked", "reason": problem, **details}
        baseline = report["old_ledgers_before"]
        current = co.snapshot_old_ledgers()
        require(baseline and baseline.get("sha256") and set(baseline["sha256"]) == set(current["sha256"]),
                "保護帳本基線不完整")
        integrity = co.check_old_ledger_integrity(baseline, current)
        require(integrity["ok"], "保護帳本寫入仍待核實")
        original = canonical_hash(report)
        digest = canonical_hash([original, {key: screen[key]["legacy_disposition"] for key in held}, scores])
        result["review_id"] = digest
        if review_id is None:
            return {**result, "state": "ready"}
        require(review_id == digest, "首輪處置或收據已變更，請重新覆核")
        # Flush out any control admitted before the halt. Once the namespace is halted, no
        # new first-round control can be admitted. Keep the shared control lock off slow
        # cohort publication and shadow/ledger observations so other controls stay available.
        with batch_control_lock(co.FORMAL_ROOT, wait=False):
            require_controls_clear(co, controls)
            if backup.exists():
                require(canonical_hash(read(backup)) == original, "停批報告的既有備份不同")
            else:
                _atomic_json(backup, report)
        busy = screening.finalize_batch_results(co.FORMAL_ROOT / "strategies", batch["sha256"], screen)
        require(busy != "cohort_busy", "同組另一批次的首輪裁定待完成，請稍後重試")
        problem, details = co.terminal_hold_reason({"state": report["generation_state"], "items": report["items"]}, batch, screen)
        require(not problem, f"{problem}：{', '.join(details.get('screen_items_requiring_review', []))}")
        shadow = co.wait_for_shadow_evidence(screen, ledger_baseline=baseline)
        require(not any(row.get("old_ledger_changed_files_at_observation") for row in shadow.values()),
                "影子管道出現時，保護帳本寫入尚未核實")
        current = co.snapshot_old_ledgers()
        integrity = co.check_old_ledger_integrity(baseline, current)
        require(integrity["ok"], "整批裁定時，保護帳本寫入尚未核實")
        receipt = {"batch": batch_number, "items": items, "review_id": digest,
                   "original_report_sha256": original, "original_reason": report["stopped_at"],
                   "backup": str(backup), "reviewed_at": co.now()}
        report.update(first_round_halt_review=receipt, screen=screen, source_validation=source, stopped_at=None,
            screen_category_counts=dict(Counter(row.get("category", row["state"]) for row in screen.values())),
            old_ledgers_after=current, old_ledger_integrity=integrity, shadow_evidence=shadow,
            second_round_pending={key: {"state": "waiting_for_shadow_qualification"}
                for key, row in screen.items() if row.get("first_round_passed") is True})
        report.pop("screen_items_requiring_review", None)
        with batch_control_lock(co.FORMAL_ROOT, wait=False):
            require_controls_clear(co, controls)
            co.write_report(report)
            cp.setdefault("completed", {})[str(batch_number)] = {"plan_id": report["plan_id"], "report": str(report_path),
                "batch_sha256": batch["sha256"], "first_round_halt_review": receipt}
            cp.update(next_batch=batch_number + 1, active_batch=None)
            cp.pop("halted")
            co.save_checkpoint(cp)
        return {**receipt, "state": "reconciled", "applied": True}


SETTLE_REQUEUE_REASON = "停批後未能同批裁定，已改待同組下次裁定"


def settle_pending_scores(co, batch_number, review_id=None):
    """Exit for a stopped batch whose first-round scores are still pending (review 2026-12-06 #8).

    Covers stops other than the documented legacy stop (missing screening receipt, key-set
    mismatch, cohort_unverified, ...). Intact scores are adjudicated with their batch; scores
    that cannot be (changed freeze, refusal naming them) are re-queued for the next cohort
    decision of their symbol/class. A cancelled batch settles through the cancellation path.
    Preview first; apply with the returned review id.
    """
    from fx.screen import batch_state
    from fx.screen.core import (ScreenRefused, cancel_batch_scores, finalize_batch_cohorts,
                                pending_batch_scores, release_pending_scores)
    from fx.screen.v2_correlation import CorrelationCohortError

    require(type(batch_number) is int and batch_number > 0, "請指定登記的批次")
    with (co.STATE_DIR / "coordinator.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("批次協調器忙碌，請稍後再核對") from None
        cp = co.load_checkpoint()
        halt = cp.get("halted") or {}
        require(halt.get("batch") == batch_number and not cp.get("active_batch"), "這一批目前不是停批狀態")
        require(halt.get("reason") != FIRST_ROUND_HOLD, "舊版停點請改用 --first-round-review 覆核")
        manifest = co.load_manifest()
        batch = next((b for b in manifest["batches"] if b["number"] == batch_number), None)
        require(batch and cp.get("manifest_sha256") == manifest["manifest_sha256"], "登記清單與停點不符")
        digest = batch["sha256"]
        strategies = co.FORMAL_ROOT / "strategies"
        pending = pending_batch_scores(strategies, digest)
        cancelled = batch_state.cancellation_requested(strategies.parent / ".cache", digest)
        intact, stale = {}, {}
        for code, record in pending.items():
            current = co.verified_freeze(code)
            same = current and all(current.get(k) == record.get(k) for k in IDENTITY)
            (intact if same else stale)[code] = record
        identities = {code: {k: record.get(k) for k in (*IDENTITY, "screened_at")} for code, record in pending.items()}
        digest_id = canonical_hash([digest, halt.get("reason"), cancelled, identities, sorted(stale)])
        preview = {"batch": batch_number, "batch_sha256": digest, "halt_reason": halt.get("reason"),
                   "pending": sorted(pending), "adjudicate": sorted(intact), "requeue": sorted(stale),
                   "cancelled": cancelled, "review_id": digest_id, "applied": False}
        if review_id is None:
            return {**preview, "state": "ready" if pending else "nothing_pending"}
        require(review_id == digest_id, "待裁定的首輪成績已變更，請重新預覽")
        settled, requeued = {}, {code: "凍結版本已改變" for code in stale}
        if cancelled:
            settled = cancel_batch_scores(strategies, digest, sorted(pending))
            outcome = "cancelled"
        else:
            remaining = dict(intact)
            while remaining:
                try:
                    settled = finalize_batch_cohorts(strategies, digest,
                                                     {code: rec["version"] for code, rec in remaining.items()})
                    break
                except BlockingIOError:
                    return {**preview, "state": "busy", "reason": "同組另一批次的首輪裁定待完成，請稍後重試"}
                except (ScreenRefused, CorrelationCohortError) as exc:
                    named = [code for code in remaining if str(exc).startswith(f"{code}：")]
                    for code in named or list(remaining):
                        requeued[code] = str(exc)[:500]
                        remaining.pop(code)
            if requeued:
                release_pending_scores(strategies, digest, sorted(requeued), reason=SETTLE_REQUEUE_REASON)
            outcome = "adjudicated"
        receipt = {"review_id": digest_id, "outcome": outcome, "settled_at": co.now(),
                   "adjudicated": {code: bool((rec or {}).get("first_round_passed")) for code, rec in settled.items()},
                   "requeued": requeued}
        cp = co.load_checkpoint()
        cp.setdefault("halted", {}).setdefault("pending_scores_settlements", []).append(receipt)
        co.save_checkpoint(cp)
        return {**preview, **receipt, "state": "settled", "applied": True}
