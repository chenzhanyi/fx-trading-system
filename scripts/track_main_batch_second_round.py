#!/usr/bin/env python3
"""Restartable read-only qualification tracker and guarded second-round runner."""
from __future__ import annotations

import argparse
import calendar
import contextlib
import copy
import datetime as dt
import fcntl
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
FORMAL_ROOT = pathlib.Path("/Users/mac/Projects/外匯交易系統")
REPORTS = FORMAL_ROOT / "reports/main-batches-20261120"
STATE_DIR = FORMAL_ROOT / ".cache/main-batch-coordinator"
PAUSE_FILE = STATE_DIR / "PAUSE"
LOCK_FILE = STATE_DIR / "second-round-tracker.lock"
POLL_SECONDS = 60
QUALIFICATION_REFRESH_SECONDS = 900
PROCESS_TIMEOUT_SECONDS = 6 * 60 * 60


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextlib.contextmanager
def _read_only_db(path: pathlib.Path):
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        yield db
    finally:
        db.close()


class ReadOnlyLineage:
    """Minimal adapter required by the production qualification checker."""
    def __init__(self, path):
        self.path = pathlib.Path(path)

    def get_family(self, symbol, family_id):
        with _read_only_db(self.path) as db:
            db.row_factory = sqlite3.Row
            family = db.execute("SELECT * FROM families WHERE symbol=? AND family_id=?",
                                (symbol, family_id)).fetchone()
            if family is None:
                raise ValueError("unknown family")
            result = dict(family)
            result["source_evidence"] = json.loads(result["source_evidence"])
            result["versions"] = []
            for row in db.execute("SELECT * FROM versions WHERE symbol=? AND family_id=? ORDER BY sequence",
                                  (symbol, family_id)):
                version = dict(row)
                version["freeze_fingerprints"] = json.loads(version["freeze_fingerprints"])
                version["source_evidence"] = json.loads(version["source_evidence"])
                result["versions"].append(version)
            return result

    def first_round_reservation(self, symbol, family_id, version_id):
        with _read_only_db(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                             (symbol, family_id, version_id)).fetchone()
            return dict(row) if row else None


def _configured_paths(settings, root=FORMAL_ROOT):
    section = settings.get("screen_v2") or {}
    ledger = section.get("family_ledger")
    audit = section.get("second_round_audit")
    if not isinstance(ledger, str) or not isinstance(audit, str):
        raise ValueError("screen_v2 family ledger/audit path missing")
    ledger, audit = pathlib.Path(ledger), pathlib.Path(audit)
    return (ledger if ledger.is_absolute() else root / ledger,
            audit if audit.is_absolute() else root / audit)


def _candidate_rows(report):
    items = {x.get("key"): x for x in report.get("items", []) if isinstance(x, dict)}
    locks = report.get("source_locks") or {}
    candidates = []
    for key, result in (report.get("screen") or {}).items():
        if not isinstance(result, dict) or result.get("category") != "first_round_pass" \
                or result.get("first_round_passed") is not True:
            continue
        item, source = items.get(key, {}), locks.get(key, {})
        code = result.get("code") or item.get("code")
        version = result.get("version") or (item.get("freeze_evidence") or {}).get("version")
        symbol = result.get("symbol") or source.get("index_symbol")
        family = source.get("family_id") or result.get("family_id")
        identity_error = None
        if result.get("family_id") and result.get("family_id") != source.get("family_id"):
            identity_error = "report family ID does not match manifest lock"
        if result.get("symbol") and source.get("index_symbol") and result.get("symbol") != source.get("index_symbol"):
            identity_error = "report symbol does not match manifest lock"
        candidates.append({"key": key, "code": code, "version": version, "symbol": symbol,
                           "family_id": family,
                           "version_id": f"{code}:v{version}" if code and version is not None else None,
                           "identity_error": identity_error})
    return candidates


def _family_state(ledger_path, candidate):
    if not all(candidate.get(k) for k in ("symbol", "family_id", "code", "version_id")):
        return {"state": "identity_incomplete"}
    with _read_only_db(ledger_path) as db:
        db.row_factory = sqlite3.Row
        family = db.execute("SELECT * FROM families WHERE symbol=? AND family_id=?",
                            (candidate["symbol"], candidate["family_id"])).fetchone()
        if family is None:
            return {"state": "family_not_registered"}
        version = db.execute("SELECT * FROM versions WHERE symbol=? AND family_id=? AND version_id=? AND strategy_code=?",
                             (candidate["symbol"], candidate["family_id"], candidate["version_id"], candidate["code"])).fetchone()
        if version is None:
            return {"state": "registered_version_mismatch"}
        first = db.execute("SELECT * FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                           (candidate["symbol"], candidate["family_id"], candidate["version_id"])).fetchone()
        holdout = db.execute("SELECT * FROM holdout_reservations WHERE symbol=? AND family_id=?",
                             (candidate["symbol"], candidate["family_id"])).fetchone()
        return {"state": "registered", "classification": family["classification"], "family_n": family["n"],
                "version_id": version["version_id"], "strategy_code": version["strategy_code"],
                "version_sequence": version["sequence"], "first_round_reservation": dict(first) if first else None,
                "holdout_reservation": dict(holdout) if holdout else None}


def _audit_events(audit_path, candidate):
    if not audit_path.is_file():
        return []
    matches = []
    with audit_path.open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (row.get("symbol"), row.get("family_id"), row.get("version_id")) == (
                    candidate.get("symbol"), candidate.get("family_id"), candidate.get("version_id")):
                matches.append({"line": line_no, **row})
    return matches


def _audit_state(events, family_state):
    # A transient failure before the holdout was read releases the reservation (recorded in
    # the family ledger); only the attempt after the last release decides the state.
    releases = [i for i, x in enumerate(events) if x.get("event") == "released_transient"]
    if releases:
        events = events[releases[-1] + 1:]
    terminal = [x for x in events if x.get("event") in ("complete", "failed_closed")]
    reservation = family_state.get("holdout_reservation") or {}
    if terminal:
        latest = terminal[-1]
        if latest.get("event") == "complete" and reservation.get("status") != "consumed":
            return "ledger_audit_mismatch", latest
        if latest.get("event") == "failed_closed" and reservation.get("status") != "failed_closed":
            return "ledger_audit_mismatch", latest
        return "complete" if latest.get("event") == "complete" else "failed_closed", latest
    if reservation:
        return "reserved_no_terminal_audit", None
    if events:
        return "audit_without_reservation", None
    return None, None


def _parse_time(value):
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)


def _add_months(value, months):
    month0 = value.month - 1 + int(months)
    year, month = value.year + month0 // 12, month0 % 12 + 1
    return value.replace(year=year, month=month,
                         day=min(value.day, calendar.monthrange(year, month)[1]))


def _shadow_registration(candidate, pipelines, min_months, observed_at=None):
    matches = [row for row in (pipelines or []) if isinstance(row, dict)
               and isinstance(row.get("config"), dict)
               and (row["config"].get("strategy"), row["config"].get("version"), row["config"].get("symbol"))
                    == (candidate.get("code"), candidate.get("version"), candidate.get("symbol"))]
    if len(matches) > 1:
        return {"state": "shadow_identity_ambiguous", "matching_pipeline_count": len(matches)}
    if not matches:
        return {"state": "awaiting_native_shadow_registration"}
    row = matches[0]
    config, status = row["config"], row.get("status") or {}
    try:
        start = _parse_time(config["start"])
        mature = _add_months(start, min_months)
        as_of = _parse_time(status["as_of"]) if status.get("as_of") else None
    except (KeyError, TypeError, ValueError):
        return {"state": "shadow_registration_time_unverified", "pipeline_id": config.get("id")}
    current = _parse_time(observed_at or now())
    result = {"pipeline_id": config.get("id"), "registered_at": start.isoformat(),
              "minimum_matures_at": mature.isoformat(), "as_of": as_of.isoformat() if as_of else None,
              "pipeline_state": status.get("state")}
    if current < mature:
        return {**result, "state": "waiting_shadow_minimum_months"}
    if as_of is None or as_of < mature:
        return {**result, "state": "waiting_shadow_as_of_maturity"}
    return {**result, "state": "shadow_mature_for_full_qualification"}


def _qualification(candidate, settings, ledger_path):
    from fx.data import config as data_config
    from fx.screen.v2_rules import snapshot_for_submission
    from fx.screen.v2_second_round import (_production_qualification, _utc_now,
                                           SecondRoundError)
    rules = snapshot_for_submission()
    result = _production_qualification(candidate["symbol"], candidate["family_id"],
        ledger=ReadOnlyLineage(ledger_path), settings=settings, rules=rules, now=_utc_now())
    identity = (result.get("strategy_code"), result.get("strategy_version"), result.get("version_id"))
    expected = (candidate["code"], int(candidate["version"]), candidate["version_id"])
    if identity != expected:
        raise SecondRoundError("目前正式資格指向不同代號/版本；不代替批次凍結版本執行")
    return {"qualified": True, "identity": {"code": identity[0], "version": identity[1], "version_id": identity[2]},
            "shadow": result.get("shadow"), "rules_hash": result.get("rules_hash")}


def _update_report(path, report, candidates):
    previous = report.get("second_round_tracking") or {}
    merged = copy.deepcopy(previous)
    merged.update(copy.deepcopy(dict(candidates)))
    def stable(rows):
        return {key: {name: value for name, value in row.items() if name != "observed_at"}
                for key, row in rows.items()}
    if stable(previous) == stable(merged):
        return False
    report["second_round_tracking"] = merged
    report["second_round_tracking_updated_at"] = now()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    from main_batch_coordinator import report_to_markdown
    md = path.with_suffix(".md")
    md_tmp = md.with_suffix(".md.tmp")
    md_tmp.write_text(report_to_markdown(report), encoding="utf-8")
    os.replace(md_tmp, md)
    return True


def _invoke_native(candidate, row, run_cli, ledger_path, audit_path, persist_before_run=None):
    row.update(state="native_entry_started", retry_allowed=False, native_started_at=now())
    if persist_before_run:
        persist_before_run()
    try:
        row["native_cli"] = run_cli(candidate)
    except Exception as exc:
        row["native_cli_error"] = f"{type(exc).__name__}: {exc}"[:1000]
    family = _family_state(ledger_path, candidate)
    events = _audit_events(audit_path, candidate)
    state, native_result = _audit_state(events, family)
    row["reservation"] = family.get("holdout_reservation")
    row["audit_events"] = events
    row["native_result"] = native_result
    row["state"] = state or "eligible_entry_rejected_without_reservation"
    row["retry_allowed"] = state is None


def track_report(path, *, ledger_path, audit_path, settings, blocked_reason=None,
                 qualification_fn=_qualification, run_cli=None, before_run=None, checked_at=None,
                 pipelines=None, min_shadow_months=3, qualification_refresh_seconds=QUALIFICATION_REFRESH_SECONDS):
    """Refresh exact family/version tracking and invoke only the guarded native entry."""
    checked_at = checked_at or now()
    report = json.loads(path.read_text(encoding="utf-8"))
    updated = {}
    for candidate in _candidate_rows(report):
        key = candidate["key"]
        family = _family_state(ledger_path, candidate)
        events = _audit_events(audit_path, candidate)
        state, native_result = _audit_state(events, family)
        previous_row = (report.get("second_round_tracking") or {}).get(key) or {}
        row = {**candidate, "observed_at": checked_at,
               "registered_family": {k: family.get(k) for k in ("state", "classification", "family_n", "version_id", "version_sequence")},
               "reservation": family.get("holdout_reservation"), "audit_events": events}
        if candidate.get("identity_error"):
            row.update(state="report_identity_mismatch", reason=candidate["identity_error"], retry_allowed=False)
        elif state:
            row.update(state=state, native_result=native_result,
                       retry_allowed=False)
            for field in ("native_cli", "native_cli_error", "native_started_at", "qualification",
                          "last_qualification_at", "shadow_registration"):
                if field in previous_row:
                    row[field] = previous_row[field]
        elif previous_row.get("state") == "native_entry_started":
            row.update(state="native_attempt_uncertain", retry_allowed=False,
                       reason="前一追蹤進程在正式入口開始後中斷；等待 family receipt/audit，不重試")
        elif family.get("state") != "registered":
            row.update(state=family.get("state"), retry_allowed=False)
        elif not family.get("first_round_reservation"):
            row.update(state="first_round_reservation_missing", retry_allowed=False)
        elif blocked_reason:
            row.update(state=blocked_reason,
                       retry_allowed=blocked_reason != "cancelled_by_operator")
            for field in ("qualification", "qualification_error", "last_qualification_at", "shadow_registration"):
                if field in previous_row:
                    row[field] = previous_row[field]
        else:
            shadow = _shadow_registration(candidate, pipelines, min_shadow_months, checked_at)
            row["shadow_registration"] = shadow
            if shadow["state"] != "shadow_mature_for_full_qualification":
                row.update(state=shadow["state"], retry_allowed=True)
            else:
                previous = previous_row
                previous_checked = previous.get("last_qualification_at")
                if previous_checked and (_parse_time(checked_at) - _parse_time(previous_checked)).total_seconds() < qualification_refresh_seconds:
                    previous_qualification = previous.get("qualification")
                    previous_state = previous.get("state", "waiting_qualification_refresh")
                    row.update(state=previous_state, last_qualification_at=previous_checked,
                               qualification=previous_qualification,
                               qualification_error=previous.get("qualification_error"), retry_allowed=True)
                    if (run_cli is not None and previous_qualification and
                            previous_state.startswith("deferred_")):
                        reason = before_run() if before_run else None
                        if reason:
                            row["state"] = reason
                        else:
                            def persist_progress():
                                partial = {**(report.get("second_round_tracking") or {}), **updated, key: row}
                                _update_report(path, report, partial)
                            _invoke_native(candidate, row, run_cli, ledger_path, audit_path, persist_progress)
                else:
                    try:
                        qualification = qualification_fn(candidate, settings, ledger_path)
                    except Exception as exc:
                        row.update(state="not_yet_qualified", qualification_error=str(exc)[:1000],
                                   last_qualification_at=checked_at or now(), retry_allowed=True)
                    else:
                        row["qualification"] = qualification
                        row["last_qualification_at"] = checked_at or now()
                        if run_cli is None:
                            row.update(state="eligible_waiting_native_entry", retry_allowed=True)
                        elif before_run and (reason := before_run()):
                            row.update(state=reason, retry_allowed=True)
                        else:
                            def persist_progress():
                                partial = {**(report.get("second_round_tracking") or {}), **updated, key: row}
                                _update_report(path, report, partial)
                            _invoke_native(candidate, row, run_cli, ledger_path, audit_path, persist_progress)
        updated[key] = row
    _update_report(path, report, updated)
    return updated


def _run_native(candidate):
    command = [sys.executable, "-m", "fx", "screen-holdout", candidate["family_id"],
               "--symbol", candidate["symbol"]]
    try:
        completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                   timeout=PROCESS_TIMEOUT_SECONDS, check=False)
        return {"command": command, "returncode": completed.returncode,
                "stdout_tail": completed.stdout[-4000:], "stderr_tail": completed.stderr[-4000:]}
    except subprocess.TimeoutExpired as exc:
        return {"command": command, "timeout": True,
                "stdout_tail": str(exc.stdout or "")[-4000:],
                "stderr_tail": str(exc.stderr or "")[-4000:]}


def _work_block(batch_number=None):
    from main_batch_coordinator import active_development_work
    if PAUSE_FILE.exists():
        return "paused_manual"
    if batch_number is not None:
        round_dir = STATE_DIR / "cohorts" / f"batch-{int(batch_number):03d}" / "second-round"
        if (round_dir / "CANCEL").exists():
            return "cancelled_by_operator"
        if (round_dir / "PAUSE").exists():
            return "paused_by_operator"
    batch_lock_path = STATE_DIR / "coordinator.lock"
    batch_lock_path.parent.mkdir(parents=True, exist_ok=True)
    with batch_lock_path.open("a+") as batch_lock:
        try:
            fcntl.flock(batch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "deferred_batch_coordinator_active"
        finally:
            try:
                fcntl.flock(batch_lock, fcntl.LOCK_UN)
            except OSError:
                pass
    from main_batch_coordinator import json_request
    plan_state = (json_request("/api/inbox/plan").get("plan") or {}).get("state")
    if plan_state and plan_state not in ("done", "failed", "skipped", "cancelled"):
        return "deferred_generation_plan_active"
    if active_development_work():
        return "deferred_development_work"
    return None


def report_matches_manifest(report, manifest):
    batches = {str(row["number"]): row for row in manifest.get("batches", [])}
    batch = batches.get(str(report.get("batch")))
    if (not batch or report.get("manifest_sha256") != manifest.get("manifest_sha256")
            or report.get("batch_sha256") != batch.get("sha256")
            or report.get("keys") != batch.get("keys")):
        return False
    locks = report.get("source_locks") or {}
    return not any((locks.get(key) or {}).get("family_id") != batch.get("family_ids", {}).get(key)
                   or (locks.get(key) or {}).get("index_symbol") != (batch.get("idea_snapshots", {}).get(key) or {}).get("index_symbol")
                   or (locks.get(key) or {}).get("fingerprint") != (batch.get("idea_snapshots", {}).get(key) or {}).get("fingerprint")
                   for key in batch.get("keys", []))


def run_tracker(*, reports_dir=REPORTS, ledger_path=None, audit_path=None, follow=False,
                poll_seconds=POLL_SECONDS, qualification_fn=_qualification, run_cli=_run_native):
    from fx.data.config import settings as read_settings
    from fx.screen.v2_rules import snapshot_for_submission
    from main_batch_coordinator import load_manifest
    settings = read_settings()
    manifest = load_manifest()
    configured_ledger, configured_audit = _configured_paths(settings)
    ledger_path = pathlib.Path(ledger_path or configured_ledger)
    audit_path = pathlib.Path(audit_path or configured_audit)
    reports_dir = pathlib.Path(reports_dir)
    while True:
        try:
            block = _work_block()
        except Exception as exc:
            block = "deferred_guard_read_error: " + f"{type(exc).__name__}: {exc}"[:400]
        try:
            min_shadow_months = int(snapshot_for_submission().config["second_round"]["shadow"]["minimum_calendar_months"])
        except Exception as exc:
            min_shadow_months = 3
            block = "deferred_rules_read_error: " + f"{type(exc).__name__}: {exc}"[:400]
        try:
            from main_batch_coordinator import json_request
            pipelines = json_request("/api/shadow")
        except Exception:
            pipelines = []
        for path in sorted(reports_dir.glob("batch-*.json")):
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
                if not report_matches_manifest(report, manifest):
                    continue
            except (OSError, ValueError, TypeError):
                continue
            report_batch = report.get("batch")
            try:
                report_block = _work_block(batch_number=report_batch) or block
            except Exception as exc:
                report_block = "deferred_guard_read_error: " + f"{type(exc).__name__}: {exc}"[:400]
            track_report(path, ledger_path=ledger_path, audit_path=audit_path,
                         settings=settings, blocked_reason=report_block,
                         qualification_fn=qualification_fn, run_cli=run_cli,
                         before_run=lambda n=report_batch: _work_block(batch_number=n), pipelines=pipelines,
                         min_shadow_months=min_shadow_months)
        if not follow:
            return 0
        time.sleep(max(1, poll_seconds))


def main():
    global REPORTS, STATE_DIR, PAUSE_FILE, LOCK_FILE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="refresh reports once; run CLI only when eligible and all guards pass")
    parser.add_argument("--follow", action="store_true", help="run restartable 60-second tracking loop")
    parser.add_argument("--poll-seconds", type=int, default=POLL_SECONDS)
    parser.add_argument("--reports-dir", type=pathlib.Path,
                        help="report directory for one immutable batch namespace")
    parser.add_argument("--state-dir", type=pathlib.Path,
                        help="matching coordinator state directory; keeps its pause/checkpoint scope isolated")
    parser.add_argument("--namespace", default="main", help="main or one registered COT cohort")
    parser.add_argument("--manifest-path", type=pathlib.Path,
                        help="signed COT cohort manifest; required for a supplemental namespace")
    args = parser.parse_args()
    if args.follow:
        parser.error("長駐第二輪追蹤由控制台 scheduler 管理；請使用控制台批次操作")
    if args.namespace == "main":
        if args.manifest_path is not None:
            parser.error("--manifest-path is only valid with a supplemental --namespace")
        reports_dir = args.reports_dir or REPORTS
        state_dir = args.state_dir or STATE_DIR
    else:
        if args.manifest_path is None:
            parser.error("a supplemental --namespace requires --manifest-path")
        import main_batch_coordinator as coordinator
        coordinator.configure_namespace(args.namespace, args.manifest_path)
        reports_dir = args.reports_dir or coordinator.REPORTS
        state_dir = args.state_dir or coordinator.STATE_DIR
    REPORTS = reports_dir
    STATE_DIR = state_dir
    PAUSE_FILE = STATE_DIR / "PAUSE"
    LOCK_FILE = STATE_DIR / "second-round-tracker.lock"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("second-round tracker is already running") from None
        return run_tracker(follow=args.follow, poll_seconds=args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
