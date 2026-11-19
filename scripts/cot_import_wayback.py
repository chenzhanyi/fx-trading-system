#!/usr/bin/env python3
"""Turn verified CFTC Wayback weekly Legacy pages into conservative availability bounds.

A WARC capture proves the exact CFTC report page was publicly retrievable no later
than that capture. It does not claim to identify the first publication instant.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import zipfile
import gzip
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

CODE_RE = re.compile(r"Code-(\d{6})")
DATE_RE = re.compile(r"Commitments of Traders\s*-\s*(Futures Only|Futures and Options Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
SHORT_DATE_RE = re.compile(r"FUTURES ONLY POSITIONS AS OF\s+(\d{1,2}/\d{1,2}/\d{2})", re.I)
ALL_RE = re.compile(r"^\s*All\s*:\s*(.*)$", re.M)
NUM_RE = re.compile(r"-?[\d,]+")
FOOTER_RE = re.compile(r"Updated\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
_ANNUAL_CACHE: dict[Path, dict[tuple[str, str], dict]] = {}


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def parse_headers(raw: bytes) -> dict[str, str]:
    headers = {}
    for line in raw.decode("latin1", errors="replace").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()
    return headers


def cdx_entries(path: Path) -> dict[tuple[str, str], dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("CDX JSON is empty or invalid")
    names = data[0]
    out = {}
    for row in data[1:]:
        item = dict(zip(names, row))
        stamp, original = item.get("timestamp"), item.get("original", "")
        if isinstance(stamp, str) and isinstance(original, str):
            out[(stamp, original.replace(":80", ""))] = item
    return out


def parse_sections(html: str) -> list[dict]:
    sections = []
    headings = list(CODE_RE.finditer(html))
    footer = FOOTER_RE.search(html)
    if not footer:
        raise ValueError("CFTC report page has no Updated footer")
    footer_date = datetime.strptime(footer.group(1), "%B %d, %Y").date().isoformat()
    for index, match in enumerate(headings):
        start = match.start()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(html)
        section = html[start:end]
        title = section[:section.find("\n", section.find("\n") + 1)]
        report = DATE_RE.search(section)
        all_line = ALL_RE.search(section)
        if not report or not all_line:
            continue
        numbers = [int(value.replace(",", "")) for value in NUM_RE.findall(all_line.group(1))]
        if len(numbers) < 10:
            continue
        report_date = datetime.strptime(report.group(2), "%B %d, %Y").date().isoformat()
        sections.append({"market_code": match.group(1), "series": "futures_only" if "Only" in report.group(1) else "combined",
                         "report_date": report_date, "market_name": title.strip(),
                         "open_interest": numbers[0], "noncommercial_long": numbers[1],
                         "noncommercial_short": numbers[2], "noncommercial_spread": numbers[3],
                         "commercial_long": numbers[4], "commercial_short": numbers[5],
                         "reportable_long": numbers[6], "reportable_short": numbers[7],
                         "nonreportable_long": numbers[8], "nonreportable_short": numbers[9],
                         "footer_updated_date": footer_date})
    return sections


def parse_short_sections(html: str) -> list[dict]:
    sections = []
    headings = list(CODE_RE.finditer(html))
    footer = FOOTER_RE.search(html)
    if not footer:
        raise ValueError("CFTC short report page has no Updated footer")
    footer_date = datetime.strptime(footer.group(1), "%B %d, %Y").date().isoformat()
    for index, match in enumerate(headings):
        start = match.start()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(html)
        section = html[start:end]
        report = SHORT_DATE_RE.search(section)
        oi = re.search(r"OPEN INTEREST:\s*([\d,]+)", section, re.I)
        committed = re.search(r"COMMITMENTS\s*\n\s*([\d, .-]+)", section, re.I)
        if not report or not oi or not committed:
            continue
        numbers = [int(value.replace(",", "")) for value in NUM_RE.findall(committed.group(1))]
        if len(numbers) != 9:
            continue
        report_date = datetime.strptime(report.group(1), "%m/%d/%y").date().isoformat()
        title = section[:section.find("\n")].strip()
        sections.append({"market_code": match.group(1), "series": "futures_only", "report_date": report_date,
                         "market_name": title, "open_interest": int(oi.group(1).replace(",", "")),
                         "noncommercial_long": numbers[0], "noncommercial_short": numbers[1],
                         "noncommercial_spread": numbers[2], "commercial_long": numbers[3],
                         "commercial_short": numbers[4], "reportable_long": numbers[5],
                         "reportable_short": numbers[6], "nonreportable_long": numbers[7],
                         "nonreportable_short": numbers[8], "footer_updated_date": footer_date})
    return sections


def annual_legacy_rows(zip_path: Path) -> dict[tuple[str, str], dict]:
    zip_path = zip_path.resolve()
    if zip_path in _ANNUAL_CACHE:
        return _ANNUAL_CACHE[zip_path]
    result = {}
    with zipfile.ZipFile(zip_path) as zf:
        candidates = [name for name in zf.namelist() if name.lower().endswith((".txt", ".csv"))]
        if len(candidates) != 1:
            raise ValueError(f"expected one annual data member in {zip_path}")
        with zf.open(candidates[0]) as raw:
            text = raw.read().decode("utf-8-sig", errors="replace")
    for row in csv.DictReader(text.splitlines()):
        code = row.get("CFTC Contract Market Code", "").strip()
        report_date = row.get("As of Date in Form YYYY-MM-DD", "").strip()
        if code and report_date:
            result[(code, report_date)] = row
    _ANNUAL_CACHE[zip_path] = result
    return result


def verify_section(section: dict, row: dict) -> bool:
    fields = (("Open Interest (All)", "open_interest"),
              ("Noncommercial Positions-Long (All)", "noncommercial_long"),
              ("Noncommercial Positions-Short (All)", "noncommercial_short"),
              ("Noncommercial Positions-Spreading (All)", "noncommercial_spread"),
              ("Commercial Positions-Long (All)", "commercial_long"),
              ("Commercial Positions-Short (All)", "commercial_short"),
              (" Total Reportable Positions-Long (All)", "reportable_long"),
              ("Total Reportable Positions-Short (All)", "reportable_short"),
              ("Nonreportable Positions-Long (All)", "nonreportable_long"),
              ("Nonreportable Positions-Short (All)", "nonreportable_short"))
    try:
        return all(int(row[archive].strip().replace(",", "")) == section[field]
                   for archive, field in fields)
    except (KeyError, ValueError):
        return False


def import_receipt(receipt_path: Path, annual_root: Path) -> dict:
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    html_path = receipt_path.parent / receipt["file"]
    html_raw = html_path.read_bytes()
    if sha256(html_raw) != receipt.get("sha256"):
        raise ValueError("Wayback HTML SHA does not match its capture receipt")
    raw_digest = __import__("base64").b32encode(hashlib.sha1(html_raw).digest()).decode().rstrip("=")
    if raw_digest != receipt.get("cdx_digest"):
        raise ValueError("Wayback payload digest does not match the CDX entity digest")
    captured_at = parsedate_to_datetime(receipt["memento_datetime"]).astimezone(timezone.utc)
    stamp = captured_at.strftime("%Y%m%d%H%M%S")
    if receipt.get("stamp") != stamp:
        raise ValueError("capture receipt stamp and Memento time differ")
    original_url = receipt.get("original_url", "")
    is_short = bool(re.search(r"/dea/futures/deacm[ex]sf\.htm$", original_url, re.I))
    if not is_short and not re.search(r"/dea/futures/deacm[ex]lf\.htm$", original_url, re.I):
        raise ValueError("capture is not an approved CFTC CME/COMEX Legacy futures page")
    market_group = "comex" if re.search(r"deacmx[ls]f\.htm", original_url.lower()) else "cme"
    capture_group = ("short-" if is_short else "") + market_group
    evidence = []
    failures = []
    html_body = gzip.decompress(html_raw) if html_raw.startswith(b"\x1f\x8b") else html_raw
    parser = parse_short_sections if is_short else parse_sections
    for section in parser(html_body.decode("latin1", errors="replace")):
        if section["series"] != "futures_only":
            continue
        year = int(section["report_date"][:4])
        if year < 2014:
            failures.append({"market_code": section["market_code"], "report_date": section["report_date"],
                             "reason": "outside mirrored 2014–2023 annual-archive range"})
            continue
        archive = annual_root / f"deacot{year}.zip"
        rows = annual_legacy_rows(archive)
        archive_row = rows.get((section["market_code"], section["report_date"]))
        if not archive_row or not verify_section(section, archive_row):
            failures.append({"market_code": section["market_code"], "report_date": section["report_date"],
                             "reason": "weekly report values did not match official annual row"})
            continue
        evidence.append({"report_type": "legacy", "market_code": section["market_code"],
                         "series": "futures_only", "report_date": section["report_date"],
                         "available_at_utc": None, "available_after_utc": captured_at.isoformat().replace("+00:00", "Z"),
                         "precision": "wayback_capture_upper_bound", "footer_updated_date": section["footer_updated_date"],
                         "memento_datetime": captured_at.isoformat().replace("+00:00", "Z"),
                         "market_name": section["market_name"], "verified_fields": 10,
                         "capture_group": capture_group,
                         "evidence_file": html_path.name, "evidence_sha256": sha256(html_raw),
                         "receipt_file": receipt_path.name, "receipt_sha256": sha256(receipt_path.read_bytes()),
                         "cdx_digest": raw_digest, "annual_archive": archive.name,
                         "annual_archive_sha256": sha256(archive.read_bytes()), "source_url": original_url})
    return {"evidence": evidence, "rejected": failures,
            "capture": {"html": html_path.name, "html_sha256": sha256(html_raw),
                        "receipt": receipt_path.name, "receipt_sha256": sha256(receipt_path.read_bytes()),
                        "memento_datetime": captured_at.isoformat().replace("+00:00", "Z"),
                        "capture_group": capture_group,
                        "original_url": original_url}}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture-dir", type=Path, action="append", required=True,
                        help="directory containing Wayback *.json receipt and matching HTML")
    parser.add_argument("--annual-root", type=Path, default=Path(".cache/cot-intake/official-originals"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    captures, evidence, rejected = [], [], []
    for directory in args.capture_dir:
        for receipt in sorted(directory.glob("*.json")):
            if not receipt.stem.isdigit():
                continue
            result = import_receipt(receipt, args.annual_root)
            captures.append(result["capture"])
            evidence.extend(result["evidence"])
            rejected.extend(result["rejected"])
    grouped = {}
    for item in evidence:
        key = (item["report_type"], item["market_code"], item["series"], item["report_date"])
        grouped.setdefault(key, []).append(item)
    availability = []
    for key, proofs in sorted(grouped.items()):
        proofs.sort(key=lambda item: item["memento_datetime"])
        selected = dict(proofs[0])
        selected["proof_count"] = len(proofs)
        selected["other_proof_sha256s"] = [item["evidence_sha256"] for item in proofs[1:]]
        availability.append(selected)
    result = {"schema": "cftc-cot-wayback-release-evidence-v1", "source": "CFTC official weekly report archived by Internet Archive",
              "time_semantics": "WARC Memento proves the exact report was retrievable no later than the capture; not its first publication instant",
              "captures": captures, "availability": availability, "proofs": evidence, "rejected": rejected}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"verified {len(evidence)} report sections; {len(availability)} report dates with upper bounds; rejected {len(rejected)}; captures {len(captures)}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
