#!/usr/bin/env python3
"""Import dated official CFTC weekly HTML, using its footer date as a strict upper bound.

This does not infer release time from report weekday, schedule, Last-Modified, or fetch time.
Every row is checked against the corresponding official annual archive before it receives
an availability bound. Values that disagree with the annual source are excluded.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import re
import zipfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # script entry point and package import in tests
    from cot_build_snapshot import ARCHIVES, CODES, FIELDS, get_archive_rows, number, normalized_category_values
except ModuleNotFoundError:  # pragma: no cover - exercised by package-import tests
    from scripts.cot_build_snapshot import ARCHIVES, CODES, FIELDS, get_archive_rows, number, normalized_category_values

FOOTER_RE = re.compile(r"Updated\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
CODE_RE = re.compile(r"Code-(\d{6})")
TFF_CODE_RE = re.compile(r"CFTC Code\s*#\s*(\d{6})", re.I)
LEGACY_DATE_RE = re.compile(r"Commitments of Traders(?: with Delta-adjusted Options)?(?:\s*-\s*|\s+)(Futures Only|Futures and Options Combined|Options and Futures Combined|and Futures Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
DISAG_DATE_RE = re.compile(r"Disaggregated Commitments of Traders\s*-\s*(Futures Only|Options and Futures Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
TFF_DATE_RE = re.compile(r"Traders in Financial Futures\s*-\s*(Futures Only|Options and Futures Combined) Positions as of\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
ALL_RE = re.compile(r"^\s*All\s*:\s*(.*)$", re.M)
NUM_RE = re.compile(r"-?[\d,]+|\.")
OPEN_RE = re.compile(r"Open Interest is\s*([\d,]+)", re.I)
POSITION_RE = re.compile(r"^\s*Positions\s*\n\s*([\d, .-]+)\s*$", re.M)


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def parse_number(value: str):
    value = value.strip()
    if value in {"", "."}:
        return None
    return int(value.replace(",", ""))


def row_values(report_type: str, series: str, section: str) -> dict | None:
    if report_type in {"legacy", "disaggregated"}:
        all_lines = list(ALL_RE.finditer(section))
        if not all_lines:
            return None
        # The first All row after the report's positions header is the current observation.
        numbers = [parse_number(x) for x in NUM_RE.findall(all_lines[0].group(1))]
        if report_type == "legacy":
            if len(numbers) != 10:
                return None
            categories = {
                "noncommercial": {"long": numbers[1], "short": numbers[2], "spread": numbers[3]},
                "commercial": {"long": numbers[4], "short": numbers[5], "spread": None},
                "nonreportable": {"long": numbers[8], "short": numbers[9], "spread": None},
            }
        else:
            if len(numbers) != 14:
                return None
            categories = {
                "producer_merchant": {"long": numbers[1], "short": numbers[2], "spread": None},
                "swap_dealer": {"long": numbers[3], "short": numbers[4], "spread": numbers[5]},
                "managed_money": {"long": numbers[6], "short": numbers[7], "spread": numbers[8]},
                "other_reportable": {"long": numbers[9], "short": numbers[10], "spread": numbers[11]},
                "nonreportable": {"long": numbers[12], "short": numbers[13], "spread": None},
            }
        return {"open_interest": numbers[0], "categories": categories}
    position = POSITION_RE.search(section)
    open_interest = OPEN_RE.search(section)
    if not position or not open_interest:
        return None
    numbers = [parse_number(x) for x in NUM_RE.findall(position.group(1))]
    if len(numbers) != 14:
        return None
    categories = {
        "dealer": {"long": numbers[0], "short": numbers[1], "spread": numbers[2]},
        "asset_manager": {"long": numbers[3], "short": numbers[4], "spread": numbers[5]},
        "leveraged_money": {"long": numbers[6], "short": numbers[7], "spread": numbers[8]},
        "other_reportable": {"long": numbers[9], "short": numbers[10], "spread": numbers[11]},
        "nonreportable": {"long": numbers[12], "short": numbers[13], "spread": None},
    }
    return {"open_interest": parse_number(open_interest.group(1)), "categories": categories}


def classify_path(path: Path) -> tuple[str, str, re.Pattern, str]:
    name = path.stem.lower()
    directory = path.parent.name.lower()
    series = "combined" if directory == "options" else "futures_only"
    if name.startswith(("deacmel", "deacmx")):
        report_type = "legacy"
        code_pattern = CODE_RE
        date_pattern = LEGACY_DATE_RE
        market_group = "comex" if name.startswith("deacmx") else "cme"
    elif name.startswith("financial_"):
        report_type = "tff"
        code_pattern = TFF_CODE_RE
        date_pattern = TFF_DATE_RE
        market_group = "financial"
    elif name.startswith("other_"):
        report_type = "disaggregated"
        code_pattern = CODE_RE
        date_pattern = DISAG_DATE_RE
        market_group = "other"
    else:
        raise ValueError(f"unsupported official CFTC report filename: {path.name}")
    return report_type, series, code_pattern, market_group


def parse_page(path: Path, receipt: dict, report_type: str, series: str,
               code_pattern: re.Pattern, requested_date: str) -> tuple[list[dict], str]:
    raw = path.read_bytes()
    if sha(raw) != receipt.get("sha256") or len(raw) != receipt.get("bytes"):
        raise ValueError("official weekly HTML does not match its receipt SHA/byte count")
    final_url = receipt.get("final_url", "")
    if not final_url.startswith("https://www.cftc.gov/"):
        raise ValueError("official report final URL is outside CFTC.gov")
    match = FOOTER_RE.search(raw.decode("latin1", errors="replace"))
    if not match:
        raise ValueError("official weekly report has no CFTC Updated footer")
    updated_date = datetime.strptime(match.group(1), "%B %d, %Y").date()
    # Word-exported CFTC pages wrap each logical preformatted row in a separate
    # PRE element; retain those row boundaries and normalize nonbreaking spaces.
    source_text = raw.decode("latin1", errors="replace")
    source_text = re.sub(r"</(?:pre|p|div|tr)\s*>", "\n", source_text, flags=re.I)
    source_text = re.sub(r"<br\b[^>]*>", "\n", source_text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", source_text)).replace("\xa0", " ")
    if report_type == "legacy":
        date_match = LEGACY_DATE_RE.search(text)
    elif report_type == "disaggregated":
        date_match = DISAG_DATE_RE.search(text)
    else:
        date_match = TFF_DATE_RE.search(text)
    if not date_match:
        raise ValueError("official weekly report body has no expected report type/date heading")
    if report_type == "legacy":
        body_series = "combined" if "Combined" in date_match.group(1) else "futures_only"
        if body_series != series:
            raise ValueError("legacy file path series and report body series disagree")
        body_date = datetime.strptime(date_match.group(2), "%B %d, %Y").date()
    else:
        body_date = datetime.strptime(date_match.group(2), "%B %d, %Y").date()
    if body_date.isoformat() != requested_date:
        raise ValueError(f"official page body report date {body_date} differs from receipt {requested_date}")
    if updated_date < body_date:
        raise ValueError("CFTC Updated footer precedes the report date")
    if report_type == "legacy" or report_type == "disaggregated":
        marks = list(code_pattern.finditer(text))
    else:
        marks = list(code_pattern.finditer(text))
    records = []
    for idx, mark in enumerate(marks):
        code = mark.group(1)
        if code not in CODES:
            continue
        start = mark.start()
        end = marks[idx + 1].start() if idx + 1 < len(marks) else len(text)
        section = text[start:end]
        parsed = row_values(report_type, series, section)
        if not parsed:
            continue
        records.append({"report_type": report_type, "series": series, "market_code": code,
                        "report_date": requested_date, "updated_date": updated_date.isoformat(),
                        "market_name": section[:section.find("\n")].strip(), **parsed})
    return records, updated_date.isoformat()


def annual_lookup(archive_dir: Path, report_type: str, series: str, year: int) -> tuple[dict, Path, str]:
    mapping = {family: (kind, kind_series, pattern) for family, (kind, kind_series, pattern) in ARCHIVES.items()}
    family = next(name for name, (kind, kind_series, _pattern) in mapping.items()
                  if kind == report_type and kind_series == series)
    _, _, pattern = mapping[family]
    path = archive_dir / pattern.format(year=year)
    parsed, file_sha, _member, _dates = get_archive_rows(path, report_type, series, market_codes=CODES)
    values = {(item["market_code"], item["report_date"]): item["row"] for item in parsed}
    return values, path, file_sha


def capture_index_refs(root: Path, receipt: dict) -> dict:
    """Resolve and verify the archived official index pages named by a report receipt."""
    index_dir = root / "indexes"
    report_date = receipt.get("report_date_in_request")
    weekly_sha = receipt.get("weekly_index_sha256")
    weekly_url = receipt.get("weekly_index_url")
    historical_sha = receipt.get("historical_index_sha256")
    if not any((weekly_sha, weekly_url, historical_sha)):
        # Older already captured weekly source sets predate retention of the
        # dated-index bytes. Their report HTML remains auditable, but do not
        # fabricate an index chain that the receipt did not record.
        return {}
    if not all(isinstance(value, str) and value for value in
               (report_date, weekly_sha, weekly_url, historical_sha)):
        raise ValueError("report receipt lacks its official dated-index chain")
    weekly_match = None
    for receipt_path in sorted(index_dir.glob("cot*-*.json")):
        try:
            candidate = json.loads(receipt_path.read_text(encoding="utf-8"))
            html_path = receipt_path.with_suffix(".htm")
            raw = html_path.read_bytes()
        except (OSError, ValueError, UnicodeError):
            continue
        if (candidate.get("report_date") == report_date
                and candidate.get("sha256") == weekly_sha
                and candidate.get("source_url") == weekly_url
                and candidate.get("parent_index_sha256") == historical_sha
                and sha(raw) == weekly_sha and len(raw) == candidate.get("bytes")):
            weekly_match = (html_path, receipt_path, raw, receipt_path.read_bytes())
            break
    if weekly_match is None:
        raise ValueError("weekly official index page/receipt is absent or mismatched")
    historical_match = None
    for receipt_path in sorted(index_dir.glob("historical-viewable-index-*.json")):
        try:
            candidate = json.loads(receipt_path.read_text(encoding="utf-8"))
            html_path = receipt_path.with_suffix(".htm")
            raw = html_path.read_bytes()
        except (OSError, ValueError, UnicodeError):
            continue
        if (candidate.get("sha256") == historical_sha and sha(raw) == historical_sha
                and len(raw) == candidate.get("bytes")):
            historical_match = (html_path, receipt_path, raw, receipt_path.read_bytes())
            break
    if historical_match is None:
        raise ValueError("historical official index page/receipt is absent or mismatched")
    return {
        "weekly_index_file": str(weekly_match[0].relative_to(root)),
        "weekly_index_receipt_file": str(weekly_match[1].relative_to(root)),
        "weekly_index_sha256": weekly_sha,
        "weekly_index_receipt_sha256": sha(weekly_match[3]),
        "historical_index_file": str(historical_match[0].relative_to(root)),
        "historical_index_receipt_file": str(historical_match[1].relative_to(root)),
        "historical_index_sha256": historical_sha,
        "historical_index_receipt_sha256": sha(historical_match[3]),
    }


def collect_index_sources(root: Path) -> list[dict]:
    """Return the complete, byte-verified official index set for offline audit."""
    output = []
    for receipt_path in sorted((root / "indexes").glob("*.json")):
        html_path = receipt_path.with_suffix(".htm")
        try:
            receipt_raw = receipt_path.read_bytes()
            receipt = json.loads(receipt_raw)
            raw = html_path.read_bytes()
        except (OSError, ValueError, UnicodeError):
            continue
        if (receipt.get("sha256") != sha(raw) or receipt.get("bytes") != len(raw)
                or not isinstance(receipt.get("final_url"), str)
                or not receipt["final_url"].startswith("https://www.cftc.gov/")):
            continue
        latest_report_date = None
        if html_path.name.startswith("historical-viewable-index-"):
            stamps = re.findall(rb"href=[\"'][^\"']*/cot(\d{6})(?:\.html?)?[\"']", raw, re.I)
            dates = []
            for stamp in stamps:
                try:
                    dates.append(datetime.strptime(stamp.decode("ascii"), "%m%d%y").date().isoformat())
                except ValueError:
                    continue
            latest_report_date = max(dates, default=None)
        output.append({"file": str(html_path.relative_to(root)), "sha256": sha(raw),
                       "receipt_file": str(receipt_path.relative_to(root)),
                       "receipt_sha256": sha(receipt_raw),
                       "source_url": receipt.get("source_url"),
                       "retrieved_at_utc": receipt.get("retrieved_at_utc"),
                       "observed_through_report_date": latest_report_date,
                       "role": "official_historical_index" if html_path.name.startswith("historical-viewable-index-")
                              else "official_weekly_index"})
    return output


def compare_record(record: dict, annual_row: dict, report_type: str) -> list[str]:
    expected_categories = normalized_category_values(report_type, annual_row)
    mismatches = []
    if record["open_interest"] != number(annual_row.get("Open Interest (All)", annual_row.get("Open_Interest_All"))):
        mismatches.append("open_interest")
    for category, values in expected_categories.items():
        source = record["categories"].get(category)
        if source is None:
            mismatches.append(f"{category}.missing")
            continue
        for field in ("long", "short", "spread"):
            if source[field] != values[field]:
                mismatches.append(f"{category}.{field}")
    return mismatches


def conservative_after(updated_date: str) -> str:
    next_day = date.fromisoformat(updated_date) + timedelta(days=1)
    local_midnight = datetime.combine(next_day, time.min, tzinfo=ZoneInfo("America/New_York"))
    return local_midnight.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def import_root(root: Path, archive_dir: Path, *, start_year: int = 2014, end_year: int = 2023) -> dict:
    proofs, rejected = [], []
    annual_cache = {}
    seen_files = 0
    for html_path in sorted(root.glob("[0-9][0-9][0-9][0-9]/*/*.htm")):
        receipt_path = html_path.with_suffix(".json")
        if not receipt_path.exists():
            continue
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        try:
            report_date = receipt["report_date_in_request"]
            year = int(report_date[:4])
            if not (start_year <= year <= end_year):
                continue
            report_type, series, code_pattern, _group = classify_path(html_path)
            index_refs = capture_index_refs(root, receipt)
            records, updated_date = parse_page(html_path, receipt, report_type, series, code_pattern, report_date)
            if not records:
                rejected.append({"file": str(html_path.relative_to(root)),
                                 "report_date": report_date,
                                 "reason": "no supported CFTC market rows were parsed"})
                continue
            if year not in annual_cache:
                annual_cache[year] = {}
            cache_key = (report_type, series)
            if cache_key not in annual_cache[year]:
                annual_cache[year][cache_key] = annual_lookup(archive_dir, report_type, series, year)
            annual_rows, archive_path, archive_sha = annual_cache[year][cache_key]
            accepted_rows = 0
            for record in records:
                code = record["market_code"]
                # Family pages are broad; retain only the report-family markets authorized by CFTC code.
                if report_type == "disaggregated" and code != "088691":
                    continue
                if report_type == "tff" and code == "088691":
                    continue
                annual_row = annual_rows.get((code, report_date))
                if annual_row is None:
                    rejected.append({"file": str(html_path.relative_to(root)), "market_code": code,
                                     "report_date": report_date, "reason": "no corresponding official annual row"})
                    continue
                mismatches = compare_record(record, annual_row, report_type)
                if mismatches:
                    rejected.append({"file": str(html_path.relative_to(root)), "market_code": code,
                                     "report_date": report_date, "reason": "weekly table differs from annual row",
                                     "mismatched_fields": mismatches})
                    continue
                release_after = conservative_after(updated_date)
                proofs.append({"report_type": report_type, "market_code": code, "series": series,
                               "report_date": report_date, "available_at_utc": None,
                               "available_after_utc": release_after, "precision": "official_footer_date",
                               "updated_local_date": updated_date, "source_url": receipt["final_url"],
                               "evidence_file": str(html_path.relative_to(root)), "evidence_sha256": receipt["sha256"],
                               "receipt_file": str(receipt_path.relative_to(root)),
                               "receipt_sha256": sha(receipt_path.read_bytes()),
                               **index_refs,
                               "annual_archive": archive_path.name, "annual_archive_sha256": archive_sha,
                               "verified_fields": 1 + sum(len(values) for values in record["categories"].values()),
                               "verified_values": {"open_interest": record["open_interest"],
                                                   "categories": record["categories"]},
                               "row_match": True, "revision_policy": "current official archive value; reject if copies disagree"})
                accepted_rows += 1
            if accepted_rows:
                seen_files += 1
            else:
                rejected.append({"file": str(html_path.relative_to(root)),
                                 "report_date": report_date,
                                 "reason": "no supported target market rows matched the official annual table"})
        except Exception as exc:
            rejected.append({"file": str(html_path.relative_to(root)), "reason": f"parse/receipt failure: {exc}"})
    grouped = {}
    for proof in proofs:
        key = (proof["report_type"], proof["market_code"], proof["series"], proof["report_date"])
        grouped.setdefault(key, []).append(proof)
    availability = []
    conflicts = []
    for key, candidates in sorted(grouped.items()):
        signatures = {json.dumps(p["verified_values"], sort_keys=True, separators=(",", ":")) for p in candidates}
        if len(signatures) != 1:
            conflicts.append({"key": key, "proofs": candidates, "reason": "official copies have different row values; revision conflict"})
            continue
        candidates.sort(key=lambda p: (p["available_after_utc"], p["evidence_file"]))
        selected = dict(candidates[0])
        selected["proof_count"] = len(candidates)
        selected["other_proof_sha256s"] = [p["evidence_sha256"] for p in candidates[1:]]
        availability.append(selected)
    return {"schema": "cftc-cot-official-weekly-release-evidence-v1",
            "source": "dated official CFTC weekly report files and their CFTC Updated footer",
            "time_semantics": "footer calendar date only; available_after is following America/New_York midnight, not an asserted release instant",
            "files_parsed": seen_files, "availability": availability, "proofs": proofs,
            "index_sources": collect_index_sources(root),
            "rejected": rejected, "revision_conflicts": conflicts}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--weekly-root", type=Path, required=True)
    parser.add_argument("--archives", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start-year", type=int, default=2014)
    parser.add_argument("--end-year", type=int, default=2023)
    args = parser.parse_args()
    result = import_root(args.weekly_root, args.archives, start_year=args.start_year, end_year=args.end_year)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"files_parsed": result["files_parsed"], "rows_with_bounds": len(result["availability"]),
                      "proof_rows": len(result["proofs"]), "rejected": len(result["rejected"]),
                      "revision_conflicts": len(result["revision_conflicts"])}, ensure_ascii=False))

if __name__ == "__main__":
    main()
