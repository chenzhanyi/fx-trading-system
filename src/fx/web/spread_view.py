"""Read-only projection of persisted CLI spread reports."""
from __future__ import annotations

from ..data import config
from .report_files import read_reports


def _valid(report: dict) -> bool:
    if not isinstance(report.get("symbol"), str) or not report["symbol"]:
        return False
    if not isinstance(report.get("spread_definition"), str) or not isinstance(report.get("comparison_rule"), str):
        return False
    if not isinstance(report.get("archive"), list) or not isinstance(report.get("live"), list):
        return False
    if not isinstance(report.get("comparison"), list) or not isinstance(report.get("hints"), list):
        return False
    years = report.get("years")
    if years is not None and (not isinstance(years, list) or any(type(year) is not int for year in years)):
        return False
    if report.get("live_source") is not None and not isinstance(report.get("live_source"), str):
        return False
    if not isinstance(report.get("session_applied"), bool):
        return False
    return all(isinstance(row, dict) for key in ("archive", "live", "comparison") for row in report[key])


def spread_reports():
    """Return validated reports; filenames are their stable output identities."""
    reports = []
    for filename, report in read_reports(config.ROOT, ("reports", "spread"), "*-spread.json"):
        if (not isinstance(filename, str) or not filename.endswith("-spread.json")
                or not _valid(report) or filename != f"{report['symbol']}-spread.json"):
            continue
        reports.append({**report, "filename": filename})
    return 200, {"reports": reports}
