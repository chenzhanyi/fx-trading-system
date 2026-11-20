"""Fail-closed, decision-time-bound COT access for strategy contexts.

Strategies declare their exact CFTC inputs on the frozen ``Strategy`` class as
``COT_REQUIREMENTS``. This adapter adds a read-only ``ctx.cot`` facade without
changing the shared backtest engine or its frozen dependency list.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import pandas as pd
from .cot import CotStore


_REQ_KEYS = frozenset({"id", "contract_code", "report_type", "category", "series", "fields"})
_OPTIONAL_REQ_KEYS = frozenset({"minimum_history_reports"})
_CODE_RE = re.compile(r"\d{6}\Z")
_REPORT_TYPES = frozenset({"legacy", "disaggregated", "tff"})
_SERIES = frozenset({"futures_only", "combined"})
_MOVING_FAMILY = {"088691": "comex", "099741": "cme", "096742": "cme", "097741": "cme",
                  "090741": "cme", "232741": "cme", "112741": "cme", "092741": "cme"}
_FIELDS = frozenset({"long", "short", "spreading", "open_interest", "net", "change_long",
                     "change_short", "change_net", "change_spreading", "pct_long", "pct_short",
                     "pct_spreading"})


class CotContextError(RuntimeError):
    """Invalid frozen COT declaration or unavailable required observation."""


def _utc(value) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _canonical_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_cot_evidence(evidence: dict, binding: dict, *, require_actions: bool = False,
                          require_live: bool = False,
                          expected_live_manifest_sha256: str | None = None,
                          expected_extension_manifest_sha256: str | None = None,
                          expected_composite_manifest_sha256: str | None = None) -> bool:
    """Validate compact run proof and bind it to the frozen source/data contract."""
    if not isinstance(evidence, dict) or not isinstance(binding, dict):
        return False
    body = {key: value for key, value in evidence.items() if key != "evidence_sha256"}
    if (evidence.get("schema") != "fx-cot-use-v1"
            or evidence.get("evidence_sha256") != _canonical_hash(body)
            or evidence.get("manifest_sha256") != binding.get("cot_data_manifest_sha256")
            or evidence.get("requirements_sha256") != binding.get("requirements_sha256")
            or type(evidence.get("decision_count")) is not int or evidence["decision_count"] < 1
            or not isinstance(evidence.get("decision_chain_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", evidence["decision_chain_sha256"])):
        return False
    policy = binding.get("release_time_policy")
    if policy is not None:
        if policy != "ny_next_session_open_v1" or evidence.get("release_time_policy") != policy:
            return False
    elif evidence.get("release_time_policy") is not None:
        return False
    live_feed_id = binding.get("cot_live_feed_id")
    has_live = any(field in evidence for field in ("live_manifest_sha256", "composite_manifest_sha256", "live_feed_id"))
    extension_sha = evidence.get("extension_manifest_sha256")
    has_extension = extension_sha is not None
    if has_extension and (not isinstance(extension_sha, str)
                          or not re.fullmatch(r"[0-9a-f]{64}", extension_sha)):
        return False
    if (expected_extension_manifest_sha256 is not None
            and extension_sha != expected_extension_manifest_sha256):
        return False
    warmup_sha = evidence.get("warmup_manifest_sha256")
    binding_warmup_sha = binding.get("cot_warmup_manifest_sha256")
    if warmup_sha is not None and (not isinstance(warmup_sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", warmup_sha)
            or warmup_sha != binding_warmup_sha):
        return False
    if require_live and (live_feed_id is None or not has_live):
        return False
    if has_live:
        if live_feed_id is None:
            return False
        for field in ("live_manifest_sha256", "composite_manifest_sha256"):
            if not isinstance(evidence.get(field), str) or not re.fullmatch(r"[0-9a-f]{64}", evidence[field]):
                return False
        if evidence.get("live_feed_id") != live_feed_id:
            return False
    if (expected_live_manifest_sha256 is not None
            and evidence.get("live_manifest_sha256") != expected_live_manifest_sha256):
        return False
    if (expected_composite_manifest_sha256 is not None
            and evidence.get("composite_manifest_sha256") != expected_composite_manifest_sha256):
        return False
    requirements_by_id = {row.get("id"): set(row.get("fields") or ())
                          for row in binding.get("requirements", []) if isinstance(row, dict)}
    requirements = set(requirements_by_id)
    observations = evidence.get("observations")
    if not requirements or not isinstance(observations, list) or not observations:
        return False
    valid_rows = all(isinstance(row, dict) and row.get("requirement_id") in requirements
                     and all(isinstance(row.get(name), str) and re.fullmatch(r"[0-9a-f]{64}", row[name])
                             for name in ("version_sha256", "raw_row_sha256", "source_sha256"))
                     and isinstance(row.get("source_sha256s"), list)
                     and all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item)
                             for item in row["source_sha256s"])
                     and isinstance(row.get("required_values"), dict)
                     and set(row["required_values"]) == requirements_by_id.get(row.get("requirement_id"))
                     and (bool(row.get("available_at_utc") or row.get("available_after_utc"))
                          or (policy is not None and isinstance(row.get("estimated_session_open_utc"), str)))
                     for row in observations)
    if not (valid_rows and {row["requirement_id"] for row in observations} == requirements):
        return False
    if policy is not None:
        for row in observations:
            if (row.get("release_time_policy") != policy
                    or row.get("release_time_status") not in {"發布時刻保守估計", "已核實發布時刻"}
                    or not isinstance(row.get("release_time_evidence_sha256s"), list)
                    or not row.get("release_time_evidence_sha256s")
                    or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                           for value in row["release_time_evidence_sha256s"])):
                return False
            if not isinstance(row.get("decision_time_utc"), str):
                return False
            try:
                decision_time = _utc(row["decision_time_utc"])
            except (TypeError, ValueError):
                return False
            estimate = row.get("estimated_session_open_utc")
            evidence_after = row.get("evidence_available_after_utc")
            if row["release_time_status"] == "發布時刻保守估計":
                if (not isinstance(row.get("release_date_local"), str) or not isinstance(estimate, str)
                        or row.get("available_at_utc") is not None
                        or row.get("release_precision") not in {"official_footer_date",
                            "wayback_capture_upper_bound", "official_cftc_receipt_time"}):
                    return False
                try:
                    expected_open = CotStore._next_ny_session_open(row["release_date_local"])
                    if _utc(estimate) != pd.Timestamp(expected_open):
                        return False
                    if decision_time < pd.Timestamp(expected_open):
                        return False
                except (TypeError, ValueError):
                    return False
                evidence_after_required = row.get("release_precision") in {
                    "wayback_capture_upper_bound", "official_cftc_receipt_time"}
                if evidence_after_required != (evidence_after is not None):
                    return False
            elif estimate is not None:
                return False
            if evidence_after is not None:
                try:
                    captured = _utc(evidence_after)
                    if decision_time <= captured:
                        return False
                except (TypeError, ValueError):
                    return False
            if row.get("release_time_status") == "已核實發布時刻":
                if (row.get("release_precision") not in {"verified_instant", "official_release_instant",
                                                          "verified_publication_instant"}
                        or not isinstance(row.get("available_at_utc"), str)
                        or _utc(row["available_at_utc"]) >= decision_time):
                    return False
            if not set(row["release_time_evidence_sha256s"]).issubset(set(row.get("source_sha256s", []))):
                return False
            proof = {key: row.get(key) for key in (
                "release_time_policy", "release_time_status", "release_date_local",
                "estimated_session_open_utc", "evidence_available_after_utc",
                "release_time_evidence_sha256s", "available_at_utc", "available_after_utc",
                "release_precision", "version_sha256", "raw_row_sha256", "source_sha256",
                "decision_time_utc")}
            if row.get("release_time_proof_sha256") != _canonical_hash(proof):
                return False
    source_files = evidence.get("source_file_sha256s")
    if (not isinstance(source_files, list)
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item)
                   for item in source_files)
            or source_files != sorted(set(source_files))):
        return False
    referenced_sources = {sha for row in observations for sha in row.get("source_sha256s", [])}
    # Older evidence carried the full manifest list; new evidence lists only
    # source objects selected by this run.
    if not referenced_sources.issubset(set(source_files)):
        return False
    for row in observations:
        for field in ("base_manifest_sha256", "extension_manifest_sha256", "warmup_manifest_sha256",
                      "live_manifest_sha256", "composite_manifest_sha256",
                      "live_release_receipt_sha256", "correction_evidence_sha256",
                      "correction_receipt_sha256"):
            value = row.get(field)
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)):
                return False
        if has_live:
            if (row.get("base_manifest_sha256") != binding.get("cot_data_manifest_sha256")
                    or row.get("live_manifest_sha256") != evidence.get("live_manifest_sha256")
                    or row.get("composite_manifest_sha256") != evidence.get("composite_manifest_sha256")):
                return False
        if has_extension and (row.get("extension_manifest_sha256") != extension_sha
                              or row.get("base_manifest_sha256") != binding.get("cot_data_manifest_sha256")):
            return False
        if row.get("warmup_manifest_sha256") is not None and (
                row.get("warmup_manifest_sha256") != binding_warmup_sha
                or warmup_sha != binding_warmup_sha):
            return False
    if require_actions:
        actions = evidence.get("action_decisions")
        if (evidence.get("action_decisions_complete") is not True or not isinstance(actions, list)
                or evidence.get("action_decision_count") != len(actions)):
            return False
        for event in actions:
            if (not isinstance(event, dict) or not isinstance(event.get("time"), str)
                    or not isinstance(event.get("action"), str)
                    or set(event.get("requirements", {})) != requirements):
                return False
    return True


def normalize_requirements(value) -> tuple[dict, ...]:
    """Validate and freeze the complete strategy-declared CFTC source contract."""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not value:
        raise CotContextError("COT_REQUIREMENTS 必須是非空列表；不需要 COT 時應省略")
    out, seen = [], set()
    for index, raw in enumerate(value, 1):
        if (not isinstance(raw, dict) or not _REQ_KEYS.issubset(raw)
                or set(raw) - _REQ_KEYS - _OPTIONAL_REQ_KEYS):
            raise CotContextError(f"COT_REQUIREMENTS 第 {index} 項欄位不完整或有未核准欄位")
        req = dict(raw)
        key = req["id"]
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", key) or key in seen:
            raise CotContextError(f"COT_REQUIREMENTS 第 {index} 項 id 不合法或重複")
        seen.add(key)
        if not isinstance(req["contract_code"], str) or not _CODE_RE.fullmatch(req["contract_code"]):
            raise CotContextError(f"COT_REQUIREMENTS {key} 缺少六位 CFTC contract market code")
        if req["report_type"] not in _REPORT_TYPES or req["series"] not in _SERIES:
            raise CotContextError(f"COT_REQUIREMENTS {key} 的報告系列或 futures/combined 類型不受支援")
        if not isinstance(req["category"], str) or not req["category"].strip():
            raise CotContextError(f"COT_REQUIREMENTS {key} 缺少明確交易者類別")
        if "minimum_history_reports" in req:
            minimum = req["minimum_history_reports"]
            if type(minimum) is not int or not 1 <= minimum <= 520:
                raise CotContextError(f"COT_REQUIREMENTS {key} 的 minimum_history_reports 必須是 1–520 的整數")
        fields = req["fields"]
        if (not isinstance(fields, (list, tuple)) or not fields or
                any(not isinstance(field, str) or field not in _FIELDS for field in fields) or
                len(set(fields)) != len(fields)):
            raise CotContextError(f"COT_REQUIREMENTS {key} 的欄位清單無效")
        req["fields"] = tuple(fields)
        out.append(MappingProxyType(req))
    return tuple(out)


def interval_coverage(store, requirements, start, end, *, coverage_index: dict | None = None,
                      moving_reports: dict | None = None) -> dict:
    """Prove a pinned COT view has every known official report in a requested interval.

    The report calendar is source metadata, not an inferred weekly schedule. A
    range that only has pre-start COT, or skips a dated report in the pinned
    release calendar, is refused before any holdout reservation or market read.
    """
    start, end = _utc(start), _utc(end)
    if not start < end:
        raise CotContextError("COT 覆蓋檢查區間無效")
    normalized = normalize_requirements(requirements)
    view = getattr(store, "_view", store)
    calendar = getattr(view, "_report_date_index", None)
    if not isinstance(calendar, dict):
        raise CotContextError("COT store 缺少已核官方報期日曆")
    if coverage_index is not None:
        proof_dates = coverage_index.get("report_dates")
        try:
            retrieved_at = _utc(coverage_index.get("retrieved_at_utc"))
            preflight_started = _utc(coverage_index.get("preflight_started_utc"))
            checked_at = _utc(coverage_index.get("checked_at_utc"))
        except (TypeError, ValueError):
            raise CotContextError("COT 官方目錄新鮮度時間無效") from None
        if (coverage_index.get("schema") != "fx-cot-index-proof-v1"
                or not isinstance(coverage_index.get("index_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", coverage_index["index_sha256"])
                or not isinstance(coverage_index.get("receipt_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", coverage_index["receipt_sha256"])
                or not isinstance(proof_dates, list) or not proof_dates
                or proof_dates != sorted(set(proof_dates))
                or not preflight_started <= retrieved_at <= checked_at):
            raise CotContextError("COT 官方目錄新鮮度證據無效")
    else:
        proof_dates = None
    moving_pages, moving_sha = {}, None
    if moving_reports is not None:
        report_rows = moving_reports.get("reports")
        report_body = {"schema": moving_reports.get("schema"), "reports": report_rows}
        if (moving_reports.get("schema") != "fx-cot-moving-reports-proof-v1"
                or not isinstance(report_rows, list) or len(report_rows) != 8
                or moving_reports.get("proof_sha256") != _canonical_hash(report_body)):
            raise CotContextError("COT 官方 moving report 預檢證據無效")
        for report in report_rows:
            if (not isinstance(report, dict) or report.get("report_type") not in _REPORT_TYPES
                    or report.get("series") not in _SERIES or not isinstance(report.get("records"), list)
                    or not isinstance(report.get("official_family"), str)
                    or not isinstance(report.get("report_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", report["report_sha256"])
                    or not isinstance(report.get("receipt_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", report["receipt_sha256"])):
                raise CotContextError("COT 官方 moving report 預檢列無效")
            key = (report["report_type"], report["series"], report["official_family"])
            if key in moving_pages:
                raise CotContextError("COT 官方 moving report 預檢有重複系列")
            moving_pages[key] = report
        moving_sha = moving_reports["proof_sha256"]
    per_requirement = []
    for req in normalized:
        key = f"{req['report_type']}:{req['series']}"
        dates = calendar.get(key)
        if not isinstance(dates, tuple) or not dates or any(not isinstance(day, str) for day in dates):
            raise CotContextError(f"COT {req['id']} 缺少官方報期日曆")
        if proof_dates is not None:
            if any(not isinstance(day, str) for day in proof_dates):
                raise CotContextError(f"COT {req['id']} 官方目錄未提供可核報期日曆")
        start_obs = store.as_of(req["contract_code"], req["report_type"], req["category"],
                                start, series=req["series"])
        end_obs = store.as_of(req["contract_code"], req["report_type"], req["category"],
                              end, series=req["series"])
        if end_obs.report_date <= start_obs.report_date:
            raise CotContextError(f"COT {req['id']} 在核准區間內沒有新發布報告；拒絕沿用區間前數據")
        expected = [day for day in dates if start_obs.report_date < day <= end_obs.report_date]
        rows = store.history(req["contract_code"], req["report_type"], req["category"],
                             end, series=req["series"])
        available = {row.report_date for row in rows}
        if proof_dates is not None:
            relevant_index_dates = [day for day in proof_dates if start_obs.report_date < day]
            missing_index_rows = [day for day in relevant_index_dates if day not in available]
            if missing_index_rows:
                raise CotContextError(f"COT {req['id']} 快取缺少新鮮目錄已列出的報期："
                                      f"{', '.join(missing_index_rows[:8])}")
        missing = [day for day in expected if day not in available]
        if not expected or missing or expected[-1] != end_obs.report_date:
            detail = ", ".join(missing[:8]) or end_obs.report_date
            raise CotContextError(f"COT {req['id']} 覆蓋區間有缺報或未達最新官方報期：{detail}")
        moving_ref = None
        if moving_reports is not None:
            family = ("financial" if req["report_type"] == "tff" else
                      "other" if req["report_type"] == "disaggregated" else _MOVING_FAMILY[req["contract_code"]])
            moving = moving_pages.get((req["report_type"], req["series"], family))
            current_row = next((row for row in (moving or {}).get("records", [])
                                if row.get("market_code") == req["contract_code"]), None)
            if (moving is None or current_row is None or moving.get("report_date") != end_obs.report_date
                    or current_row.get("raw_row_sha256") != end_obs.raw_row_sha256):
                raise CotContextError(f"COT {req['id']} 官方 moving report 與固定 HEAD 數值/週期不同；先完成 canonical poll")
            moving_ref = {"report_date": moving["report_date"],
                "report_sha256": moving["report_sha256"], "receipt_sha256": moving["receipt_sha256"],
                "raw_row_sha256": current_row["raw_row_sha256"]}
        coverage_row = {"requirement_id": req["id"],
            "contract_code": req["contract_code"], "report_type": req["report_type"],
            "category": req["category"], "series": req["series"],
            "start_available_report_date": start_obs.report_date,
            "end_available_report_date": end_obs.report_date,
            "covered_report_dates": expected,
            "end_version_sha256": end_obs.version_sha256,
            "end_source_sha256": end_obs.source_sha256,
            "base_manifest_sha256": getattr(store, "base_manifest_sha256", None)
                or getattr(store, "manifest_sha256", None),
            "extension_manifest_sha256": getattr(store, "extension_manifest_sha256", None),
            "live_manifest_sha256": getattr(store, "live_manifest_sha256", None),
            "composite_manifest_sha256": getattr(store, "composite_manifest_sha256", None),
            "coverage_index_sha256": coverage_index.get("index_sha256") if coverage_index else None,
            "coverage_index_receipt_sha256": coverage_index.get("receipt_sha256") if coverage_index else None,
            "coverage_index_observed_through": coverage_index.get("observed_through_report_date")
                if coverage_index else None,
            "moving_report": moving_ref}
        if getattr(store, "release_time_policy", None) is not None:
            coverage_row.update({
                "release_time_policy": store.release_time_policy,
                "end_release_time_status": end_obs.release_time_status,
                "end_release_date_local": end_obs.release_date_local,
                "end_estimated_session_open_utc": end_obs.estimated_session_open_utc,
                "end_evidence_available_after_utc": end_obs.evidence_available_after_utc,
            })
        per_requirement.append(coverage_row)
    body = {"schema": "fx-cot-interval-coverage-v1", "start": _utc(start).isoformat().replace("+00:00", "Z"),
            "end_exclusive": _utc(end).isoformat().replace("+00:00", "Z"),
            "base_manifest_sha256": getattr(store, "base_manifest_sha256", None)
                or getattr(store, "manifest_sha256", None),
            "live_manifest_sha256": getattr(store, "live_manifest_sha256", None),
        "extension_manifest_sha256": getattr(store, "extension_manifest_sha256", None),
            "composite_manifest_sha256": getattr(store, "composite_manifest_sha256", None),
            "coverage_index": coverage_index,
            "moving_reports_proof": moving_reports,
            "moving_reports_proof_sha256": moving_sha,
            "requirements": per_requirement}
    if getattr(store, "release_time_policy", None) is not None:
        body["release_time_policy"] = store.release_time_policy
    body["coverage_sha256"] = _canonical_hash(body)
    return body


def _provenance(observation, requirement_id: str, decision_time=None) -> dict:
    def iso(value):
        return None if value is None else _utc(value).isoformat().replace("+00:00", "Z")

    result = {
        "requirement_id": requirement_id,
        "market_code": observation.market_code,
        "report_type": observation.report_type,
        "category": observation.category,
        "series": observation.series,
        "report_date": str(observation.report_date),
        "available_at_utc": iso(observation.available_at_utc),
        "available_after_utc": iso(observation.available_after_utc),
        "release_precision": observation.release_precision,
        "version_sha256": observation.version_sha256,
        "raw_row_sha256": observation.raw_row_sha256,
        "source_sha256": observation.source_sha256,
        "source_sha256s": list(getattr(observation, "source_sha256s", ()) or ()),
        "source_url": observation.source_url,
        "source_row": observation.source_row,
    }
    policy = getattr(observation, "release_time_policy", None)
    if policy is not None:
        result.update({
            "release_time_policy": policy,
            "release_time_status": observation.release_time_status,
            "release_date_local": observation.release_date_local,
            "estimated_session_open_utc": observation.estimated_session_open_utc,
            "evidence_available_after_utc": iso(observation.evidence_available_after_utc),
            "release_time_evidence_sha256s": list(observation.release_time_evidence_sha256s),
        })
    for field in ("base_manifest_sha256", "extension_manifest_sha256", "warmup_manifest_sha256",
                  "live_manifest_sha256", "composite_manifest_sha256",
                  "live_release_receipt_sha256", "correction_evidence_sha256",
                  "correction_receipt_sha256"):
        value = getattr(observation, field, None)
        if value is not None:
            result[field] = value
    for field in ("previous_report_date", "previous_version_sha256", "previous_raw_row_sha256"):
        value = getattr(observation, field, None)
        if value is not None:
            result[field] = str(value)
    # The selected release must have an audited timestamp or a conservative
    # after-bound. A date-only report without either cannot be used.
    release_bound = observation.available_at_utc or observation.available_after_utc
    if release_bound is None and not (policy is not None and result.get("estimated_session_open_utc")):
        raise CotContextError(f"COT {requirement_id} 缺少發布時刻證據")
    if policy is not None:
        result["decision_time_utc"] = (None if decision_time is None else
            _utc(decision_time).isoformat().replace("+00:00", "Z"))
        result["release_time_proof_sha256"] = _canonical_hash({key: result.get(key) for key in (
            "release_time_policy", "release_time_status", "release_date_local",
            "estimated_session_open_utc", "evidence_available_after_utc",
            "release_time_evidence_sha256s", "available_at_utc", "available_after_utc",
            "release_precision", "version_sha256", "raw_row_sha256", "source_sha256",
            "decision_time_utc")})
    return result


@dataclass(frozen=True)
class CotRunEvidence:
    manifest_sha256: str
    requirements_sha256: str
    source_file_sha256s: tuple[str, ...]
    observations: tuple[dict, ...]
    live_manifest_sha256: str | None = None
    composite_manifest_sha256: str | None = None
    live_feed_id: str | None = None
    extension_manifest_sha256: str | None = None
    warmup_manifest_sha256: str | None = None
    release_time_policy: str | None = None

    def as_dict(self) -> dict:
        body = {"schema": "fx-cot-use-v1", "manifest_sha256": self.manifest_sha256,
                "requirements_sha256": self.requirements_sha256,
                "source_file_sha256s": list(self.source_file_sha256s),
                "observations": list(self.observations)}
        if self.release_time_policy is not None:
            body["release_time_policy"] = self.release_time_policy
        if self.extension_manifest_sha256 is not None:
            body["extension_manifest_sha256"] = self.extension_manifest_sha256
        if self.warmup_manifest_sha256 is not None:
            body["warmup_manifest_sha256"] = self.warmup_manifest_sha256
        if self.live_manifest_sha256 is not None:
            body["live_manifest_sha256"] = self.live_manifest_sha256
            body["composite_manifest_sha256"] = self.composite_manifest_sha256
            body["live_feed_id"] = self.live_feed_id
        body["evidence_sha256"] = _canonical_hash(body)
        return body


class _BoundCot:
    __slots__ = ("_store", "_requirements", "_decision_time", "_evidence", "_used", "_decision_uses",
                 "_history_satisfied")

    def __init__(self, store, requirements, decision_time, evidence, used, decision_uses,
                 history_satisfied):
        self._store = store
        self._requirements = requirements
        self._decision_time = _utc(decision_time)
        self._evidence = evidence
        self._used = used
        self._decision_uses = decision_uses
        self._history_satisfied = history_satisfied

    def _requirement(self, requirement_id: str) -> dict:
        try:
            return self._requirements[requirement_id]
        except (KeyError, TypeError):
            raise CotContextError(f"策略查詢了未宣告的 COT 依賴：{requirement_id!r}") from None

    def _record(self, observation, requirement_id):
        if observation is None:
            raise CotContextError(f"必要 COT 報告尚不可用：{requirement_id}")
        evidence = _provenance(observation, requirement_id, self._decision_time)
        if evidence.get("release_time_policy") is None:
            cutoff = _utc(evidence["available_at_utc"] or evidence["available_after_utc"])
            if not cutoff < self._decision_time:
                raise CotContextError(f"COT {requirement_id} 發布時刻未早於策略決策時刻")
        if evidence.get("release_time_policy") is not None:
            if evidence["release_time_policy"] != "ny_next_session_open_v1":
                raise CotContextError(f"COT {requirement_id} 讀取時間政策不受支援")
            status = evidence.get("release_time_status")
            estimate = evidence.get("estimated_session_open_utc")
            evidence_after = evidence.get("evidence_available_after_utc")
            if status == "發布時刻保守估計":
                if estimate is None or _utc(estimate) > self._decision_time:
                    raise CotContextError(f"COT {requirement_id} 尚未到保守估計的 session 開盤")
            elif status == "已核實發布時刻":
                actual = evidence.get("available_at_utc")
                if actual is None or _utc(actual) >= self._decision_time:
                    raise CotContextError(f"COT {requirement_id} 實際發布時刻未早於策略決策")
            elif status == "實際接收時間":
                if evidence_after is None or _utc(evidence_after) >= self._decision_time:
                    raise CotContextError(f"COT {requirement_id} 必要收據尚未早於策略決策")
            else:
                raise CotContextError(f"COT {requirement_id} 缺少明確發布時間語義")
            if evidence_after is not None and _utc(evidence_after) >= self._decision_time:
                raise CotContextError(f"COT {requirement_id} 的必要捕捉／更正收據尚未可得")
        req = self._requirements[requirement_id]
        aliases = {"spreading": "spread", "change_spreading": "change_spread"}
        required_values = {}
        for field in req["fields"]:
            name = aliases.get(field, field)
            value = getattr(observation, name, None)
            if value is None:
                value = (getattr(observation, "values", {}) or {}).get(field)
            if field in {"pct_long", "pct_short", "pct_spreading"}:
                numerator_name = {"pct_long": "long", "pct_short": "short",
                                  "pct_spreading": "spreading"}[field]
                numerator = getattr(observation, numerator_name, None)
                if numerator_name == "spreading" and numerator is None:
                    numerator = getattr(observation, "spread", None)
                denominator = getattr(observation, "open_interest", None)
                if numerator is None or denominator is None:
                    raise CotContextError(f"COT {requirement_id} 缺少計算 {field} 的持倉或 OI")
                try:
                    numerator, denominator = float(numerator), float(denominator)
                except (TypeError, ValueError, OverflowError):
                    raise CotContextError(f"COT {requirement_id} 的 {field} 輸入非數值") from None
                if not math.isfinite(numerator) or not math.isfinite(denominator) or denominator <= 0:
                    raise CotContextError(f"COT {requirement_id} 的 {field} OI 分母無效")
                value = round(100.0 * numerator / denominator, 1)
            if value is None:
                raise CotContextError(f"COT {requirement_id} 缺少原作者要求欄位 {field}")
            required_values[field] = value
        evidence["required_values"] = required_values
        identity = (requirement_id, evidence["report_date"], evidence["version_sha256"], evidence["source_sha256"])
        self._evidence[identity] = evidence
        self._used.add(requirement_id)
        # The decision chain proves the selected observation and its release
        # receipt. A moving feed HEAD is an envelope/segment identity; putting
        # it here would make an unchanged historical replay appear different
        # every time a new, unused report is appended.
        use = {field: evidence[field] for field in (
            "report_date", "version_sha256", "raw_row_sha256", "source_sha256",
            "source_sha256s", "available_at_utc", "available_after_utc",
            "release_time_policy", "release_time_status", "release_date_local",
            "estimated_session_open_utc", "evidence_available_after_utc",
            "release_time_evidence_sha256s",
            "previous_report_date", "previous_version_sha256", "previous_raw_row_sha256",
            "required_values", "live_release_receipt_sha256") if field in evidence}
        # History reads can return several rows for one requirement. Preserve
        # each row in read order so a revision to an earlier row cannot hide
        # behind an unchanged final observation.
        self._decision_uses.setdefault(requirement_id, []).append(use)
        return observation

    def as_of(self, requirement_id: str):
        req = self._requirement(requirement_id)
        observation = self._store.as_of(req["contract_code"], req["report_type"], req["category"],
                                        self._decision_time, series=req["series"])
        return self._record(observation, requirement_id)

    def history(self, requirement_id: str, *, lookback_reports: int):
        if type(lookback_reports) is not int or not 1 <= lookback_reports <= 520:
            raise CotContextError("COT history lookback_reports 必須是 1–520 的整數")
        req = self._requirement(requirement_id)
        rows = self._store.history(req["contract_code"], req["report_type"], req["category"],
                                   self._decision_time, series=req["series"], count=lookback_reports)
        minimum = req.get("minimum_history_reports")
        if minimum is not None:
            if lookback_reports < minimum or len(rows) < minimum:
                raise CotContextError(f"COT {requirement_id} 尚未取得作者要求的連續 {minimum} 份報告")
            required_window = rows[-minimum:]
            if any(getattr(required_window[index], "previous_report_date", None)
                   != required_window[index - 1].report_date for index in range(1, minimum)):
                raise CotContextError(f"COT {requirement_id} 的報告序列不連續，不能滿足連續 {minimum} 份要求")
            self._history_satisfied.add(requirement_id)
        result = []
        for row in rows:
            result.append(self._record(row, requirement_id))
        return tuple(result)


class _ContextProxy:
    __slots__ = ("_base", "_cot")

    def __init__(self, base, cot):
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_cot", cot)

    @property
    def cot(self):
        return self._cot

    def __getattr__(self, name):
        return getattr(self._base, name)

    def __setattr__(self, name, value):
        raise AttributeError("策略上下文唯讀")


class CotAwareStrategy:
    """Adapter preserving the engine Strategy protocol and binding COT to ctx.now."""

    def __init__(self, strategy, store):
        raw = getattr(strategy, "COT_REQUIREMENTS", None)
        requirements = normalize_requirements(raw)
        self._strategy = strategy
        self._requirements = {req["id"]: req for req in requirements}
        self._store = store
        self._observations = {}
        self._decision_count = 0
        self._decision_chain = "0" * 64
        self._action_decisions = []
        self._action_decisions_complete = True
        if requirements:
            if store is None:
                raise CotContextError("策略要求 COT，但本機沒有已核實的資料庫")
            manifest_sha = getattr(store, "base_manifest_sha256", None) or getattr(store, "manifest_sha256", None)
            if not isinstance(manifest_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", manifest_sha):
                raise CotContextError("COT 資料庫缺少已核實 manifest SHA-256")
            self._manifest_sha = manifest_sha
            self._live_manifest_sha = getattr(store, "live_manifest_sha256", None)
            self._extension_manifest_sha = getattr(store, "extension_manifest_sha256", None)
            self._composite_manifest_sha = getattr(store, "composite_manifest_sha256", None)
            self._live_feed_id = getattr(store, "live_feed_id", None) or getattr(store, "feed_id", None)
            self._release_time_policy = getattr(store, "release_time_policy", None)
            self._source_shas = ()
            self._requirements_sha = _canonical_hash([dict(req) for req in requirements])
        else:
            self._manifest_sha = None
            self._live_manifest_sha = self._extension_manifest_sha = self._composite_manifest_sha = self._live_feed_id = None
            self._release_time_policy = None
            self._source_shas = ()
            self._requirements_sha = None

    @property
    def requirements(self):
        return tuple(dict(req) for req in self._requirements.values())

    def on_bar(self, ctx):
        if not self._requirements:
            return self._strategy.on_bar(ctx)
        used, decision_uses, history_satisfied = set(), {}, set()
        bound = _BoundCot(self._store, self._requirements, ctx.now, self._observations,
                          used, decision_uses, history_satisfied)
        result = self._strategy.on_bar(_ContextProxy(ctx, bound))
        missing = set(self._requirements) - used
        if missing:
            raise CotContextError("本次策略決策未讀取所有已核准的 COT 依賴：" + ", ".join(sorted(missing)))
        missing_history = {key for key, req in self._requirements.items()
                           if req.get("minimum_history_reports", 1) > 1
                           and key not in history_satisfied}
        if missing_history:
            raise CotContextError("本次策略決策未核實作者要求的連續歷史報告："
                                  + ", ".join(sorted(missing_history)))
        decision = {"time": _utc(ctx.now).isoformat().replace("+00:00", "Z"),
                    "requirements": {key: decision_uses[key] for key in sorted(decision_uses)}}
        self._decision_chain = hashlib.sha256(bytes.fromhex(self._decision_chain) +
                                              json.dumps(decision, ensure_ascii=False, sort_keys=True,
                                                         separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        self._decision_count += 1
        if result is not None:
            if len(self._action_decisions) < 5000:
                self._action_decisions.append({"time": decision["time"], "action": type(result).__name__,
                                               "requirements": decision["requirements"]})
            else:
                self._action_decisions_complete = False
        return result

    def evidence(self, *, include_actions: bool = False) -> dict | None:
        if not self._requirements:
            return None
        used_sources = tuple(sorted({sha for observation in self._observations.values()
                                     for sha in observation.get("source_sha256s", [])}))
        warmup_shas = {observation["warmup_manifest_sha256"] for observation in self._observations.values()
                       if observation.get("warmup_manifest_sha256") is not None}
        if len(warmup_shas) > 1:
            raise CotContextError("一個 COT run 混用了不同暖機 manifest")
        warmup_sha = next(iter(warmup_shas), None)
        body = CotRunEvidence(self._manifest_sha, self._requirements_sha, used_sources,
                              tuple(self._observations[key] for key in sorted(self._observations)),
                              self._live_manifest_sha, self._composite_manifest_sha,
                              self._live_feed_id, self._extension_manifest_sha, warmup_sha,
                              self._release_time_policy).as_dict()
        body["decision_count"] = self._decision_count
        body["decision_chain_sha256"] = self._decision_chain
        if include_actions:
            body["action_decisions"] = list(self._action_decisions)
            body["action_decisions_complete"] = self._action_decisions_complete
            body["action_decision_count"] = len(self._action_decisions)
        body["evidence_sha256"] = _canonical_hash({k: v for k, v in body.items() if k != "evidence_sha256"})
        return body


def adapt_strategy(strategy, store=None) -> CotAwareStrategy:
    """Wrap a loaded strategy; COT-declaring strategies fail closed without pinned data."""
    return CotAwareStrategy(strategy, store)
