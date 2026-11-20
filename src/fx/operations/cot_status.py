"""Nonblocking, persisted operator snapshot for COT freshness and poll state."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "fx-cot-operations-status-v1"
DEFAULT_BASE_SHA = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
UTC = timezone.utc


def _root(root=None) -> Path:
    if root is not None:
        return Path(root).resolve()
    from ..data import config
    return config.ROOT.resolve()


def status_path(root=None) -> Path:
    return _root(root) / ".cache" / "operations" / "cot-status.json"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _default() -> dict:
    return {"schema": SCHEMA, "updated_at_utc": None, "poll": {"state": "unknown"},
            "schedule": {"state": "unknown", "alert": {"state": "unknown", "action": "確認 CFTC 官方排期證據"}},
            "latest_verified_release": None}


def read_status(root=None) -> dict:
    """Read one atomically replaced JSON file; never performs network or waits on a lock."""
    path = status_path(root)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default()
    except (OSError, ValueError, UnicodeError):
        return {**_default(), "state": "unreadable", "error_summary": "COT operation state file is unreadable"}
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return {**_default(), "state": "invalid", "error_summary": "COT operation state schema is unsupported"}
    schedule = value.get("schedule")
    if isinstance(schedule, dict) and schedule.get("state") == "current":
        now = datetime.now(UTC)
        sources = (schedule.get("schedule_source") or {}, schedule.get("corrections_source") or {})
        ages = []
        try:
            from .cot_schedule import verify_schedule_snapshot
            schedule_root = _root(root)
            verify_schedule_snapshot(schedule_root, schedule)
            for source in sources:
                stamp = datetime.fromisoformat(str(source["retrieved_at_utc"]).replace("Z", "+00:00"))
                ages.append((now - stamp.astimezone(UTC)).total_seconds())
            if len(ages) != 2 or max(ages) > 48 * 3600:
                raise ValueError("official schedule evidence has expired")
            events = schedule.get("events") or []
            overdue = []
            for event in events:
                scheduled = datetime.fromisoformat(str(event["scheduled_instant_utc"]).replace("Z", "+00:00"))
                if now > scheduled + __import__("datetime").timedelta(hours=48):
                    overdue.append((scheduled, event))
            if not overdue:
                alert = {"state": "not_due", "action": "無超過 48 小時的已排定發布事件"}
            else:
                scheduled, event = max(overdue, key=lambda row: row[0])
                from .cot_schedule import _report_date_for_release
                report_date = _report_date_for_release(event["scheduled_release_date"])
                if report_date is None:
                    alert = {"state": "unknown", "scheduled_event": event,
                             "action": "官方排期未能安全映射至持倉日期"}
                else:
                    if root is None:
                        from ..data import config
                        cot_root = config.cot_data_dir()
                    else:
                        cot_root = Path(root) / "data" / "cot"
                    report = verified_report_date_status(cot_root, DEFAULT_BASE_SHA, report_date)
                    state = {"complete": "not_overdue", "absent": "overdue"}.get(report["state"], "unknown")
                    alert = {"state": state, "scheduled_event": event,
                             "expected_report_date": report_date, "verified_report": report,
                             "action": ("該期八組週報均已核驗" if state == "not_overdue" else
                                        "該期尚無完整週報；檢查 poller" if state == "overdue" else
                                        "週報不完整或驗證失敗；逾期狀態待核")}
            schedule = {**schedule, "alert": alert,
                        "alert_evaluated_at_utc": now.isoformat(timespec="seconds").replace("+00:00", "Z")}
        except Exception:
            schedule = {**schedule, "state": "stale", "evidence_complete": False,
                        "alert": {"state": "unknown", "action": "官方排期／修訂公告證據已過時或無法重新核驗"},
                        "alert_evaluated_at_utc": now.isoformat(timespec="seconds").replace("+00:00", "Z")}
        value = {**value, "schedule": schedule}
    return value


def update_status(patch: dict, root=None) -> dict:
    """Merge a small patch under an OS lock and atomically replace the snapshot."""
    if not isinstance(patch, dict):
        raise TypeError("status patch must be a dict")
    path = status_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = read_status(root)
        if current.get("schema") != SCHEMA:
            current = _default()
        merged = {**current, **patch, "schema": SCHEMA, "updated_at_utc": _now()}
        fd, tmp_name = tempfile.mkstemp(prefix=".cot-status-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(merged, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, path)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
        return merged


def _read_verified_latest_release(cot_root: Path, base_sha: str) -> dict | None:
    """Read and SHA-verify only the latest immutable live manifest/receipt."""
    import hashlib
    from ..data.cot_live import feed_id_for_manifest_sha

    feed = cot_root / "live" / feed_id_for_manifest_sha(base_sha)
    try:
        head_raw = (feed / "HEAD.json").read_bytes()
        head = json.loads(head_raw)
        if head.get("base_manifest_sha256") != base_sha or not head.get("releases"):
            return None
        descriptors = sorted(head["releases"], key=lambda x: (x.get("report_date", ""), x.get("sequence", 0)), reverse=True)
        for descriptor in descriptors:
            try:
                rel = Path(descriptor["manifest"])
                if rel.is_absolute() or ".." in rel.parts:
                    continue
                directory = feed / rel.parent
                manifest_raw = (feed / rel).read_bytes()
                manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
                if manifest_sha != descriptor.get("manifest_sha256"):
                    continue
                manifest = json.loads(manifest_raw)
                if (manifest.get("report_date") != descriptor.get("report_date")
                        or manifest.get("report_type") != descriptor.get("report_type")
                        or manifest.get("series") != descriptor.get("series")):
                    continue
                receipt_rel = Path(rel.parent) / "receipt.json"
                receipt_raw = (feed / receipt_rel).read_bytes()
                receipt_sha = hashlib.sha256(receipt_raw).hexdigest()
                if receipt_sha != descriptor.get("receipt_sha256") or receipt_sha != manifest.get("receipt_sha256"):
                    continue
                receipt = json.loads(receipt_raw)
                report_meta = (manifest.get("source_files") or {}).get("report.htm")
                report_raw = (directory / "report.htm").read_bytes()
                if (not isinstance(report_meta, dict) or
                        hashlib.sha256(report_raw).hexdigest() != report_meta.get("sha256")):
                    continue
                rows = manifest.get("observations") or []
                day = manifest.get("updated_local_date")
                retrieved = receipt.get("retrieved_at_utc")
                if not rows or not day or not retrieved:
                    continue
                from ..data.cot import CotStore
                open_at = CotStore._next_ny_session_open(day)
                received_at = datetime.fromisoformat(str(retrieved).replace("Z", "+00:00"))
                if received_at.tzinfo is None:
                    continue
                effective = max(open_at, received_at.astimezone(UTC))
                return {"report_date": manifest.get("report_date"), "report_type": manifest.get("report_type"),
                        "series": manifest.get("series"), "official_family": manifest.get("official_family"),
                        "market_row_count": len(rows), "updated_local_date": day,
                        "release_precision": "official_cftc_receipt_time",
                        "release_time_status": "發布時刻保守估計",
                        "estimated_session_open_utc": open_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "receipt_time_utc": retrieved,
                        "effective_availability_lower_bound_utc": effective.isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "receipt_is_publication_instant": False,
                        "receipt_sha256": receipt_sha, "report_sha256": report_meta["sha256"],
                        "release_manifest_sha256": manifest_sha,
                        "latest_append_report_date": head["releases"][-1].get("report_date"),
                        "latest_append_manifest_sha256": head["releases"][-1].get("manifest_sha256"),
                        "source_url": (manifest.get("source_files") or {}).get("report.htm", {}).get("url")}
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                continue
        return None
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def refresh_release_status(root=None, *, base_sha: str, cot_root: Path | None = None) -> dict:
    if cot_root is None:
        from ..data import config
        cot_root = config.cot_data_dir()
    release = _read_verified_latest_release(Path(cot_root), base_sha)
    return update_status({"latest_verified_release": release}, root)


_FAMILIES = {
    ("legacy", "futures_only", "deacmelf"),
    ("legacy", "futures_only", "deacmxlf"),
    ("legacy", "combined", "deacmelof"),
    ("legacy", "combined", "deacmxlof"),
    ("tff", "futures_only", "financial_lf"),
    ("tff", "combined", "financial_lof"),
    ("disaggregated", "futures_only", "other_lf"),
    ("disaggregated", "combined", "other_lof"),
}


def _verified_family(manifest: dict) -> tuple[str, str, str] | None:
    import re
    from urllib.parse import urlparse
    source = (manifest.get("source_files") or {}).get("report.htm") or {}
    url = source.get("url")
    if not isinstance(url, str) or urlparse(url).hostname != "www.cftc.gov" or not url.startswith("https://"):
        return None
    stem = Path(urlparse(url).path).stem.lower()
    family_names = {"deacmelf": ("legacy", "futures_only", "deacmelf"),
        "deacmxlf": ("legacy", "futures_only", "deacmxlf"),
        "deacmelof": ("legacy", "combined", "deacmelof"),
        "deacmxlof": ("legacy", "combined", "deacmxlof"),
        "financial_lf": ("tff", "futures_only", "financial_lf"),
        "financial_lof": ("tff", "combined", "financial_lof"),
        "other_lf": ("disaggregated", "futures_only", "other_lf"),
        "other_lof": ("disaggregated", "combined", "other_lof")}
    declared = manifest.get("official_family")
    matches = [value for prefix, value in family_names.items()
               if stem == prefix or re.fullmatch(re.escape(prefix) + r"\d{6}", stem)]
    if len(matches) != 1:
        return None
    family = matches[0]
    if declared is not None and declared != family[2]:
        return None
    if (manifest.get("report_type"), manifest.get("series")) != family[:2]:
        return None
    return family


def verified_report_date_status(cot_root: Path, base_sha: str, report_date: str) -> dict:
    """Verify all immutable live releases for one report date; partial is explicit."""
    import hashlib
    from ..data.cot_live import feed_id_for_manifest_sha

    live_root = Path(cot_root) / "live" / feed_id_for_manifest_sha(base_sha)
    try:
        head = json.loads((live_root / "HEAD.json").read_bytes())
    except (OSError, ValueError):
        return {"state": "absent", "verified_family_count": 0, "required_family_count": len(_FAMILIES)}
    if head.get("base_manifest_sha256") != base_sha:
        return {"state": "invalid", "verified_family_count": 0, "required_family_count": len(_FAMILIES)}
    found, invalid = set(), 0
    for descriptor in head.get("releases", []):
        if descriptor.get("report_date") != report_date:
            continue
        try:
            rel = Path(descriptor["manifest"])
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError
            directory = live_root / rel.parent
            raw = (live_root / rel).read_bytes()
            if hashlib.sha256(raw).hexdigest() != descriptor.get("manifest_sha256"):
                raise ValueError
            manifest = json.loads(raw)
            receipt_path = directory / "receipt.json"
            receipt_raw = receipt_path.read_bytes()
            receipt_sha = hashlib.sha256(receipt_raw).hexdigest()
            if receipt_sha != descriptor.get("receipt_sha256") or receipt_sha != manifest.get("receipt_sha256"):
                raise ValueError
            report_meta = (manifest.get("source_files") or {}).get("report.htm")
            report_raw = (directory / "report.htm").read_bytes()
            if hashlib.sha256(report_raw).hexdigest() != (report_meta or {}).get("sha256"):
                raise ValueError
            family = _verified_family(manifest)
            if family not in _FAMILIES or manifest.get("report_date") != report_date:
                raise ValueError
            found.add(family)
        except (OSError, ValueError, KeyError, TypeError):
            invalid += 1
    if invalid:
        state = "invalid"
    elif len(found) == len(_FAMILIES):
        state = "complete"
    elif found:
        state = "partial"
    else:
        state = "absent"
    return {"state": state, "report_date": report_date,
            "verified_family_count": len(found), "required_family_count": len(_FAMILIES),
            "missing_families": [list(x) for x in sorted(_FAMILIES - found)],
            "invalid_release_count": invalid}
