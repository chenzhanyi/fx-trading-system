#!/usr/bin/env python3
"""Capture dated CFTC weekly report originals for a requested report-year range.

Annual ZIP dates select candidate reports only. Each downloaded page is retained
with its byte hash and the official dated index page used to find its URL; the
official weekly importer must still reconcile every row to its annual ZIP.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import html
import json
import re
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

from cot_build_snapshot import ARCHIVES, CODES, get_archive_rows


INDEX_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalViewable/index.htm"
INDEX_DATE = re.compile(r"href=[\"']((?:[^\"']*/)?cot(\d{6})(?:\.html?)?)[\"']", re.I)
PAGE_TITLE = re.compile(
    r"(?:Historical Viewable|Commitments of Traders Reports)\s*[\-\u2013\u2014]\s*"
    r"(\d{1,2}/\d{1,2}/\s*\d{4}|[A-Za-z]+\s+\d{1,2},\s*\d{4})",
    re.I)
FAMILIES = (
    ("legacy", "futures_only", "deacmelf"),
    ("legacy", "futures_only", "deacmxlf"),
    ("legacy", "combined", "deacmelof"),
    ("legacy", "combined", "deacmxlof"),
    ("tff", "futures_only", "financial_lf"),
    ("tff", "combined", "financial_lof"),
    ("disaggregated", "futures_only", "other_lf"),
    ("disaggregated", "combined", "other_lof"),
)


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def atomic_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError(f"refusing to replace different captured CFTC bytes: {path}")
        return
    with tempfile.NamedTemporaryFile(prefix=f".{path.name}.", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(raw)
        stream.flush()
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def fetch(url: str, *, timeout: int = 30, retries: int = 2) -> tuple[bytes, str, str]:
    if not url.startswith("https://www.cftc.gov/"):
        raise ValueError("CFTC capture URLs must use official HTTPS")
    error = None
    for attempt in range(retries + 1):
        try:
            req = Request(url, headers={"User-Agent": "CFTC-COT-audited-history-capture/1.0"})
            with urlopen(req, timeout=timeout) as response:
                raw = response.read()
                final_url = response.geturl()
            if urlparse(final_url).hostname != "www.cftc.gov" or not final_url.startswith("https://"):
                raise ValueError("CFTC response redirected outside the official HTTPS host")
            return raw, final_url, datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        except Exception as exc:
            error = exc
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"CFTC fetch failed after {retries + 1} attempts: {url}: {error}")


def annual_dates(archive_root: Path, start_year: int, end_year: int) -> list[str]:
    dates = set()
    for year in range(start_year, end_year + 1):
        for family, (report_type, series, pattern) in ARCHIVES.items():
            path = archive_root / pattern.format(year=year)
            if not path.is_file():
                raise FileNotFoundError(f"missing official CFTC annual archive: {path}")
            _rows, _archive_sha, _member, report_dates = get_archive_rows(
                path, report_type, series, market_codes=CODES)
            dates.update(report_dates)
    return sorted(dates)


def official_index_map(raw: bytes, final_url: str) -> dict[str, str]:
    text = raw.decode("latin1", errors="replace")
    out = {}
    for href, stamp in INDEX_DATE.findall(text):
        try:
            day = datetime.strptime(stamp, "%m%d%y").date().isoformat()
        except ValueError:
            continue
        out[day] = urljoin(final_url, href)
    return out


def weekly_report_links(raw: bytes, final_url: str, expected_date: str) -> dict[tuple[str, str, str], str]:
    text = html.unescape(raw.decode("utf-8-sig", errors="replace"))
    title = PAGE_TITLE.search(text)
    title_date = re.sub(r"/\s+", "/", title.group(1).strip()) if title else None
    try:
        parsed_title_date = datetime.strptime(title_date, "%m/%d/%Y").date().isoformat()
    except (TypeError, ValueError):
        try:
            parsed_title_date = datetime.strptime(title_date, "%B %d, %Y").date().isoformat()
        except (TypeError, ValueError):
            parsed_title_date = None
    if not title or parsed_title_date != expected_date:
        raise ValueError(f"CFTC weekly index title does not match {expected_date}")
    paths = {}
    for href in re.findall(r"href=[\"']([^\"']+)[\"']", text, re.I):
        url = urljoin(final_url, href)
        parsed = urlparse(url)
        if parsed.hostname != "www.cftc.gov" or not parsed.path.lower().endswith(".htm"):
            continue
        name = Path(parsed.path).name.lower()
        for report_type, series, stem in FAMILIES:
            if name.startswith(stem):
                paths[(report_type, series, stem)] = url
    return paths


def capture_range(archive_root: Path, output_root: Path, start_year: int, end_year: int,
                  *, workers: int = 3, selected_dates: list[str] | None = None) -> dict:
    all_dates = annual_dates(archive_root, start_year, end_year)
    if selected_dates:
        if set(selected_dates) - set(all_dates):
            raise ValueError("selected report date is absent from the requested annual archives")
        report_dates = sorted(set(selected_dates))
    else:
        report_dates = all_dates
    index_raw, index_final, index_received = fetch(INDEX_URL)
    date_links = official_index_map(index_raw, index_final)
    index_sha = sha(index_raw)
    index_receipt = {"source_url": INDEX_URL, "final_url": index_final,
        "sha256": index_sha, "bytes": len(index_raw), "retrieved_at_utc": index_received}
    atomic_bytes(output_root / "indexes" / f"historical-viewable-index-{index_sha[:16]}.htm", index_raw)
    atomic_bytes(output_root / "indexes" / f"historical-viewable-index-{index_sha[:16]}.json",
                 (json.dumps(index_receipt, sort_keys=True, separators=(",", ":")) + "\n").encode())
    gaps = []
    indexed_dates = [day for day in report_dates if day in date_links]
    for day in report_dates:
        if day not in date_links:
            gaps.append({"report_date": day, "reason": "annual archive date absent from official dated index"})
    def capture_weekly_index(day):
        stamp = date.fromisoformat(day).strftime("%m%d%y")
        try:
            prefix = f"cot{stamp}-{index_sha[:16]}-"
            for receipt_path in sorted((output_root / "indexes").glob(prefix + "*.json")):
                cached = json.loads(receipt_path.read_text(encoding="utf-8"))
                index_path = receipt_path.with_suffix(".htm")
                weekly_raw = index_path.read_bytes()
                if (cached.get("sha256") == sha(weekly_raw)
                        and cached.get("parent_index_sha256") == index_sha
                        and cached.get("report_date") == day
                        and cached.get("source_url") == date_links[day]):
                    return day, weekly_raw, cached["final_url"], cached["retrieved_at_utc"], \
                        weekly_report_links(weekly_raw, cached["final_url"], day), None
            weekly_raw, weekly_final, weekly_received = fetch(date_links[day], timeout=12, retries=1)
            weekly_sha = sha(weekly_raw)
            index_path = output_root / "indexes" / f"cot{stamp}-{index_sha[:16]}-{weekly_sha[:16]}.htm"
            index_receipt = {"source_url": date_links[day], "final_url": weekly_final,
                "report_date": day, "sha256": weekly_sha, "bytes": len(weekly_raw),
                "retrieved_at_utc": weekly_received, "parent_index_sha256": index_sha}
            atomic_bytes(index_path, weekly_raw)
            atomic_bytes(index_path.with_suffix(".json"),
                (json.dumps(index_receipt, sort_keys=True, separators=(",", ":")) + "\n").encode())
            links = weekly_report_links(weekly_raw, weekly_final, day)
            return day, weekly_raw, weekly_final, weekly_received, links, None
        except Exception as exc:
            return day, None, None, None, {}, f"{type(exc).__name__}: {exc}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        weekly_rows = list(pool.map(capture_weekly_index, indexed_dates))
    jobs = []
    for day, weekly_raw, weekly_final, weekly_received, links, error in weekly_rows:
        if error:
            gaps.append({"report_date": day, "reason": f"weekly index fetch/parse failed: {error}"})
            continue
        weekly_sha = sha(weekly_raw)
        for report_type, series, stem in FAMILIES:
            url = links.get((report_type, series, stem))
            if not url:
                gaps.append({"report_date": day, "report_type": report_type,
                    "series": series, "family": stem, "reason": "official weekly page has no report link"})
                continue
            jobs.append((day, report_type, series, stem, url, index_sha,
                         weekly_sha, weekly_final, weekly_received))

    def capture(job):
        day, report_type, series, stem, url, parent_sha, weekly_sha, weekly_url, weekly_received = job
        year = day[:4]
        area = "options" if series == "combined" else "futures"
        try:
            # A valid existing raw page+receipt is immutable and reusable after
            # interruption; absent/invalid pairs are retried from the official URL.
            source_name = Path(urlparse(url).path).name
            source_stem = Path(source_name).stem
            source_dir = output_root / year / area
            for receipt_path in source_dir.glob(source_stem + "-w*-r*.json"):
                cached_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                cached_path = receipt_path.with_suffix(".htm")
                cached_raw = cached_path.read_bytes()
                if (cached_receipt.get("sha256") == sha(cached_raw)
                        and cached_receipt.get("report_date_in_request") == day
                        and cached_receipt.get("weekly_index_sha256") == weekly_sha
                        and cached_receipt.get("source_url") == url):
                    return {"report_date": day, "family": stem, "path": str(cached_path),
                            "status": "captured", "cached": True}
            raw, final_url, received = fetch(url, timeout=20, retries=1)
            if len(raw) < 1000 or b"Updated" not in raw:
                raise ValueError("official report page lacks expected content/footer marker")
            report_sha = sha(raw)
            name = f"{source_stem}-w{weekly_sha[:16]}-r{report_sha[:16]}.htm"
            path = source_dir / name
            receipt = {"source_url": url, "final_url": final_url,
                "report_date_in_request": day, "report_type": report_type,
                "series": series, "official_family": stem, "sha256": sha(raw),
                "bytes": len(raw), "retrieved_at_utc": received,
                "historical_index_sha256": parent_sha,
                "weekly_index_url": weekly_url, "weekly_index_sha256": weekly_sha,
                "weekly_index_retrieved_at_utc": weekly_received}
            atomic_bytes(path, raw)
            atomic_bytes(path.with_suffix(".json"),
                         (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode())
            return {"report_date": day, "family": stem, "path": str(path), "status": "captured"}
        except Exception as exc:
            return {"report_date": day, "family": stem, "url": url, "status": "failed",
                    "reason": f"{type(exc).__name__}: {exc}"}

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(capture, jobs):
            results.append(result)
    gaps.extend({"report_date": row["report_date"], "family": row["family"],
                  "reason": row["reason"]} for row in results if row["status"] == "failed")
    result = {"schema": "fx-cot-weekly-capture-v1", "start_year": start_year,
        "end_year": end_year, "annual_archive_root": str(archive_root),
        "official_index_sha256": index_sha, "report_dates_from_annual_archives": len(report_dates),
        "dates_with_official_index_links": len(indexed_dates), "report_page_jobs": len(jobs),
        "captured_report_pages": sum(row["status"] == "captured" for row in results),
        "failed_report_pages": sum(row["status"] == "failed" for row in results),
        "gaps": gaps, "reports": results}
    raw = (json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    atomic_bytes(output_root / f"capture-summary-{sha(raw)[:16]}.json", raw)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archives", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start-year", type=int, default=2024)
    parser.add_argument("--end-year", type=int, required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--report-date", action="append", dest="report_dates",
                        help="capture only this exact annual report date (repeatable)")
    args = parser.parse_args()
    if not (2013 <= args.start_year <= args.end_year <= datetime.now(timezone.utc).year):
        parser.error("invalid year range")
    if not (1 <= args.workers <= 4):
        parser.error("workers must be between 1 and 4")
    result = capture_range(args.archives, args.output, args.start_year, args.end_year,
                           workers=args.workers, selected_dates=args.report_dates)
    print(json.dumps({key: value for key, value in result.items() if key not in {"reports", "gaps"}},
                     ensure_ascii=False, indent=2))
    print("gaps:", json.dumps(result["gaps"], ensure_ascii=False))
    return 0 if result["failed_report_pages"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
