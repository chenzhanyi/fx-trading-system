#!/usr/bin/env python3
"""Poll CFTC's published report index and append verified forward-only COT releases.

Run as a separate low-frequency service, not in a strategy/bar callback. HEAD updates
are atomic; each opened CotLiveStore retains one immutable view for the full replay.
Use ``fx.operations.cot_service poll-daemon`` for persistent operation; this CLI is one-shot.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import time
import urllib.request
from contextlib import ExitStack
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from fx.data.cot import CotStore
from fx.data.cot_live import (CotLiveStore, _nonblocking_file_lock,
                              append_official_release, feed_id_for_manifest_sha)


INDEX_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalViewable/index.htm"
CORRECTIONS_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalSpecialAnnouncements/index.htm"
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
DATE_LINK = re.compile(r"href=[\"']([^\"']*/cot(\d{6})(?:\.html)?)[\"']", re.I)
TITLE_DATE = re.compile(r"Historical Viewable\s*-\s*(\d{1,2}/\d{1,2}/\d{4})", re.I)
CURRENT_REPORTS = (
    ("legacy", "futures_only", "deacmelf.htm"),
    ("legacy", "futures_only", "deacmxlf.htm"),
    ("legacy", "combined", "deacmelof.htm"),
    ("legacy", "combined", "deacmxlof.htm"),
    ("tff", "futures_only", "financial_lf.htm"),
    ("tff", "combined", "financial_lof.htm"),
    ("disaggregated", "futures_only", "other_lf.htm"),
    ("disaggregated", "combined", "other_lof.htm"),
)
CURRENT_REPORT_ROOTS = {
    "futures_only": "https://www.cftc.gov/dea/futures/",
    "combined": "https://www.cftc.gov/dea/options/",
}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _fetch(url: str, *, timeout: int = 20) -> tuple[bytes, str, str]:
    if not url.startswith("https://www.cftc.gov/"):
        raise ValueError("CFTC poll URL must remain on official HTTPS host")
    request = urllib.request.Request(url, headers={"User-Agent": "fx-cot-release-poller/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        final_url = response.geturl()
    if urlparse(final_url).hostname != "www.cftc.gov" or not final_url.startswith("https://"):
        raise ValueError("CFTC response redirected outside official HTTPS host")
    received = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return raw, final_url, received


def _receipt(url: str, final_url: str, raw: bytes, received_at: str, **extra) -> dict:
    return {"source_url": url, "final_url": final_url, "sha256": _sha(raw),
            "bytes": len(raw), "retrieved_at_utc": received_at, **extra}


def _latest_page(index_raw: bytes, index_final_url: str) -> tuple[str, str]:
    pages = _dated_pages(index_raw, index_final_url)
    if not pages:
        raise ValueError("official CFTC historical index contains no dated report links")
    return pages[-1]


def _dated_pages(index_raw: bytes, index_final_url: str) -> list[tuple[str, str]]:
    text = html.unescape(index_raw.decode("latin1", errors="replace"))
    candidates = {}
    for href, stamp in DATE_LINK.findall(text):
        try:
            report_date = datetime.strptime(stamp, "%m%d%y").date()
        except ValueError:
            continue
        candidates[report_date.isoformat()] = urljoin(index_final_url, href)
    return [(day, candidates[day]) for day in sorted(candidates)]


def _report_body_date(raw: bytes, report_type: str) -> str:
    text = html.unescape(raw.decode("latin1", errors="replace"))
    text = re.sub(r"<[^>]+>", " ", text)
    patterns = {
        "legacy": re.compile(r"Commitments of Traders(?: with Delta-adjusted Options)?(?:\s*-\s*|\s+)(?:Futures Only|Futures and Options Combined|Options and Futures Combined|and Futures Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I),
        "disaggregated": re.compile(r"Disaggregated Commitments of Traders\s*-\s*(?:Futures Only|Options and Futures Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I),
        "tff": re.compile(r"Traders in Financial Futures\s*-\s*(?:Futures Only|Options and Futures Combined) Positions as of\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I),
    }
    match = patterns[report_type].search(text)
    if not match:
        raise ValueError("current CFTC page has no supported report-date heading")
    return datetime.strptime(match.group(1), "%B %d, %Y").date().isoformat()


def _family_from_release(ref: dict, live_root: Path) -> str | None:
    family = ref.get("official_family")
    if isinstance(family, str):
        return family
    # Read older development feeds by the immutable original report URL.
    try:
        manifest = json.loads((live_root / ref["manifest"]).read_text(encoding="utf-8"))
        url = manifest.get("source_files", {}).get("report.htm", {}).get("url", "")
        basename = Path(urlparse(url).path).name.lower().removesuffix(".htm")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return next((stem for _type, _series, stem in FAMILIES if basename.startswith(stem)), None)


def _archive_work_schedule(archive_dates: list[str], families: tuple,
                           seen_by_family: dict, max_reports: int) -> dict[str, set]:
    schedule = {}
    recent_window = archive_dates[-max_reports:]
    for family in families:
        seen = set(seen_by_family.get(family, ()))
        missing = [day for day in recent_window if day not in seen]
        # Fill the nearest gaps first. This repairs a single failed earlier
        # exchange page promptly even when another group's moving page advanced.
        needed = missing[-max_reports:]
        for day in needed[-max_reports:]:
            schedule.setdefault(day, set()).add(family)
    return schedule


def _report_links(page_raw: bytes, page_url: str, expected_date: str) -> dict[tuple[str, str, str], str]:
    text = html.unescape(page_raw.decode("latin1", errors="replace"))
    title = TITLE_DATE.search(text)
    if not title:
        raise ValueError("official CFTC weekly index page has no titled report date")
    actual_date = datetime.strptime(title.group(1), "%m/%d/%Y").date().isoformat()
    if actual_date != expected_date:
        raise ValueError(f"index href date {expected_date} differs from official page title {actual_date}")
    hrefs = re.findall(r"href=[\"']([^\"']+)[\"']", text, re.I)
    by_stem = {}
    for href in hrefs:
        decoded = html.unescape(href)
        path = urlparse(decoded).path
        filename = Path(path).name.lower()
        if filename.endswith(".htm"):
            by_stem[filename[:-4]] = urljoin(page_url, decoded)
    out = {}
    for report_type, series, stem in FAMILIES:
        matches = [(name, url) for name, url in by_stem.items() if name.startswith(stem)]
        # File name suffixes are URL routing only; parser validates report date in content.
        if not matches:
            continue
        matches.sort()
        name, url = matches[-1]
        if urlparse(url).hostname != "www.cftc.gov":
            raise ValueError("weekly report link is outside official CFTC host")
        out[(report_type, series, stem)] = url
    return out


def poll_once(data_root: Path, base_manifest_sha256: str, live_root: Path, *, warmup_reports: int = 8) -> dict:
    if type(warmup_reports) is not int or warmup_reports < 1:
        raise ValueError("warmup_reports must be a positive integer")
    base = CotStore.from_manifest_sha(data_root, base_manifest_sha256, verify_sources=True)
    with ExitStack() as stack:
        try:
            stack.enter_context(_nonblocking_file_lock(live_root / ".poll.lock"))
        except OSError as exc:
            # mkdir/open failures identify a path. POSIX flock and Windows
            # msvcrt.locking report contention on a file descriptor.
            if exc.filename is None and (isinstance(exc, BlockingIOError) or exc.errno in {11, 13, 36}):
                return {"skipped": "another COT poll instance is active"}
            raise
        else:
            pinned = CotLiveStore(base, live_root, _build_index=False)
            index_raw, index_final, index_received = _fetch(INDEX_URL)
            archive_pages = _dated_pages(index_raw, index_final)
            requested_date, weekly_url = _latest_page(index_raw, index_final)
            # The historical index can lag the moving official reports. Fetch the
            # current pages too; their body date and this receipt establish what was
            # actually received, while the dated index remains the historical source.
            current_pages, results, failures = [], [], []
            for report_type, series, filename in CURRENT_REPORTS:
                try:
                    raw, final_url, received = _fetch(urljoin(CURRENT_REPORT_ROOTS[series], filename))
                    current_report_date = _report_body_date(raw, report_type)
                    current_pages.append((report_type, series, filename, current_report_date,
                                          raw, final_url, received))
                except Exception as exc:
                    failures.append({"family": filename, "reason": f"current report unavailable: {exc}"})
            index_dates = [day for day, _ in archive_pages]
            dated_by_date = {day: url for day, url in archive_pages}
            all_archive_dates = [day for day, _ in archive_pages]
            family_dates = {}
            for family in FAMILIES:
                seen = [item["report_date"] for item in pinned._head["releases"]
                        if (item["report_type"], item["series"]) == family[:2]
                        and _family_from_release(item, live_root) == family[2]]
                family_dates[family] = seen
            # Recovery is bounded per official report page, including separate
            # CME and COMEX files that share a type/series.
            work_by_date = _archive_work_schedule(all_archive_dates, FAMILIES,
                                                   family_dates, warmup_reports)
            work_dates = sorted(work_by_date)
            dated_files_seen = 0

            correction_cache = None

            def record_result(url, raw, received, report_type, series, report_date,
                              discovery, discovery_sources, family):
                nonlocal correction_cache
                report_receipt = _receipt(url, url, raw, received,
                    report_date_in_request=report_date,
                    official_family=Path(family).stem,
                    official_report_dates=sorted(set(index_dates) | {report_date}),
                    discovery=discovery)
                receipt_raw = (json.dumps(report_receipt, ensure_ascii=False,
                    sort_keys=True, separators=(",", ":")) + "\n").encode()
                try:
                    outcome = append_official_release(live_root, base, raw, receipt_raw,
                        report_type, series, discovery_sources=discovery_sources)
                except ValueError as exc:
                    if "correction notice evidence" not in str(exc):
                        raise
                    if correction_cache is None:
                        correction_raw, correction_final, correction_received = _fetch(CORRECTIONS_URL)
                        correction_receipt = _receipt(CORRECTIONS_URL, correction_final,
                                                      correction_raw, correction_received)
                        correction_receipt_raw = (json.dumps(correction_receipt, ensure_ascii=False,
                            sort_keys=True, separators=(",", ":")) + "\n").encode()
                        correction_cache = (correction_raw, correction_receipt_raw)
                    correction_raw, correction_receipt_raw = correction_cache
                    outcome = append_official_release(live_root, base, raw, receipt_raw,
                        report_type, series, correction_html_bytes=correction_raw,
                        correction_receipt_bytes=correction_receipt_raw,
                        discovery_sources=discovery_sources)
                results.append({"family": family, "report_type": report_type,
                                "series": series, "url": url, **outcome})

            for day in work_dates:
                page_url = dated_by_date.get(day)
                if page_url is None:
                    continue
                try:
                    page_raw, page_final, page_received = _fetch(page_url)
                    links = _report_links(page_raw, page_final, day)
                    dated_files_seen += len(links)
                except Exception as exc:
                    failures.append({"report_date": day, "reason": f"dated report index unavailable: {exc}"})
                    continue
                discovery = {"cftc-historical-index.html": index_raw,
                             f"cftc-weekly-index-{day}.html": page_raw}
                discovery_meta = {"historical_index_url": index_final,
                    "historical_index_sha256": _sha(index_raw),
                    "historical_index_retrieved_at_utc": index_received,
                    "weekly_index_url": page_final, "weekly_index_sha256": _sha(page_raw),
                    "weekly_index_retrieved_at_utc": page_received}
                for report_type, series, stem in FAMILIES:
                    if (report_type, series, stem) not in work_by_date.get(day, set()):
                        continue
                    url = links.get((report_type, series, stem))
                    if url is None:
                        failures.append({"report_type": report_type, "series": series,
                            "report_date": day, "family": stem,
                            "reason": "official weekly index has no matching link"})
                        continue
                    try:
                        raw, final_url, received = _fetch(url)
                        record_result(final_url, raw, received, report_type, series, day,
                                      discovery_meta, discovery, stem)
                    except Exception as exc:
                        failures.append({"report_type": report_type, "series": series,
                            "report_date": day, "family": stem, "url": url, "reason": str(exc)})
            # Current rolling reports may contain a date newer than the historical
            # index. Preserve their actual raw URL response and receipt separately.
            for report_type, series, filename, day, raw, final_url, received in current_pages:
                try:
                    record_result(final_url, raw, received, report_type, series, day,
                        {"historical_index_url": index_final,
                         "historical_index_sha256": _sha(index_raw),
                         "historical_index_retrieved_at_utc": index_received,
                         "current_page_filename": filename},
                        {"cftc-historical-index.html": index_raw}, filename)
                except Exception as exc:
                    failures.append({"report_type": report_type, "series": series,
                        "report_date": day, "family": filename, "url": final_url,
                        "reason": f"current official report not admitted: {exc}"})
            active = CotLiveStore(base, live_root, _build_index=False)
            return {"requested_report_date": requested_date, "feed_id": active.feed_id,
                    "base_manifest_sha256": base.manifest_sha256,
                    "live_manifest_sha256": active.live_manifest_sha256,
                    "composite_manifest_sha256": active.composite_manifest_sha256,
                    "files_seen": dated_files_seen + len(current_pages), "appended_or_idempotent": results,
                    "rejected_or_unavailable": failures}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-root", type=Path, required=True, help="pinned historical COT data root")
    parser.add_argument("--base-manifest-sha256", required=True)
    parser.add_argument("--live-root", type=Path, help="trusted local feed path; default DATA_ROOT/live/FEED_ID")
    parser.add_argument("--interval-seconds", type=int, default=0,
                        help="must be 0; persistent polling is managed by fx.operations.cot_service")
    args = parser.parse_args()
    if args.interval_seconds:
        parser.error("持續輪詢請從管理 App 啟動，或執行：python scripts/system_manager.py start cot-poll")
    base = CotStore.from_manifest_sha(args.data_root, args.base_manifest_sha256)
    live_root = args.live_root or (args.data_root / "live" /
        feed_id_for_manifest_sha(base.manifest_sha256))
    while True:
        try:
            result = poll_once(args.data_root, args.base_manifest_sha256, live_root)
        except Exception as exc:
            result = {"poll_error": type(exc).__name__, "reason": str(exc)}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if args.interval_seconds == 0:
            break
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
