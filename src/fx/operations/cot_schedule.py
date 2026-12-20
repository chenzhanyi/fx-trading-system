"""Official CFTC release-calendar capture, parsing, and conservative overdue status."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import tempfile
import urllib.request
from datetime import datetime, time, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .cot_status import read_status, update_status

SCHEDULE_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm"
CORRECTIONS_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalSpecialAnnouncements/index.htm"
ET = ZoneInfo("America/New_York")
UTC = timezone.utc
MAX_SCHEDULE_AGE_HOURS = 48
DELAY_HOURS = 48


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.current, self.cell, self.in_cell = [], [], [], False
        self.text_chunks = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "tr":
            self.current = []
        elif tag.lower() in {"td", "th"}:
            self.cell, self.in_cell = [], True

    def handle_data(self, data):
        self.text_chunks.append(data)
        if self.in_cell:
            self.cell.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"td", "th"} and self.in_cell:
            self.current.append(" ".join(" ".join(self.cell).split()))
            self.cell, self.in_cell = [], False
        elif tag == "tr" and self.current:
            self.rows.append(self.current)
            self.current = []


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _fetch(url: str, *, timeout: float = 20) -> tuple[bytes, str, str]:
    if not url.startswith("https://www.cftc.gov/"):
        raise ValueError("release calendar source must be official CFTC HTTPS")
    req = urllib.request.Request(url, headers={"User-Agent": "fx-cot-operations/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw, final_url = response.read(), response.geturl()
    if not final_url.startswith("https://") or urlparse(final_url).hostname != "www.cftc.gov":
        raise ValueError("CFTC calendar redirected outside official HTTPS host")
    return raw, final_url, _now().isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_release_schedule(raw: bytes, *, year: int) -> dict:
    """Parse official month/date table rows; no weekday or holiday date is inferred."""
    parser = _TableParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    text = " ".join(html.unescape(x) for x in parser.text_chunks)
    if not re.search(rf"\b{year}\s+Release Schedule\b", text, flags=re.I):
        raise ValueError(f"official CFTC schedule does not contain a {year} release table")
    months = {"January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
              "July": 7, "August": 8, "September": 9, "October": 10, "November": 11, "December": 12}
    dates = []
    for cells in parser.rows:
        if len(cells) < 2 or cells[0].strip() not in months:
            continue
        for token in re.findall(r"(?<!\d)(\d{1,2})\s*(\*)?", " ".join(cells[1:])):
            day, delayed = int(token[0]), bool(token[1])
            try:
                date_value = datetime(year, months[cells[0].strip()], day).date().isoformat()
            except ValueError:
                continue
            dates.append({"scheduled_release_date": date_value, "holiday_delayed": delayed,
                          "source_precision": "official_scheduled_date",
                          "scheduled_time_local": "15:30 America/New_York",
                          "scheduled_instant_utc": datetime.combine(
                              datetime.fromisoformat(date_value).date(), time(15, 30), ET
                          ).astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")})
    if len(dates) < 20 or len({x["scheduled_release_date"] for x in dates}) != len(dates):
        raise ValueError("CFTC official schedule table is incomplete or ambiguous")
    return {"year": year, "events": sorted(dates, key=lambda x: x["scheduled_release_date"]),
            "schedule_policy": "official dated calendar; 15:30 ET is scheduled time, not verified publication time"}


def _atomic_write(path: Path, payload: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".schedule-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _verified_path(root: Path, relative: str, expected_sha: str) -> bytes:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("unsafe schedule evidence path")
    full = root / path
    if full.is_symlink() or not full.is_file():
        raise ValueError("schedule evidence file is absent or unsafe")
    raw = full.read_bytes()
    if _sha(raw) != expected_sha:
        raise ValueError("schedule evidence SHA mismatch")
    return raw


def verify_schedule_snapshot(root: Path, snapshot: dict) -> bool:
    """Verify archived calendar, corrections page, and their jointly timestamped receipt."""
    schedule_source = snapshot.get("schedule_source") or {}
    corrections_source = snapshot.get("corrections_source") or {}
    schedule_raw = _verified_path(root, schedule_source["archive_path"], schedule_source["sha256"])
    corrections_raw = _verified_path(root, corrections_source["archive_path"], corrections_source["sha256"])
    receipt_sha = schedule_source.get("receipt_sha256")
    if not receipt_sha or receipt_sha != corrections_source.get("receipt_sha256"):
        raise ValueError("schedule/corrections receipts are not paired")
    receipt_raw = _verified_path(root, schedule_source["receipt_path"], receipt_sha)
    receipt = json.loads(receipt_raw)
    if (receipt.get("sha256") != _sha(schedule_raw)
            or receipt.get("corrections_sha256") != _sha(corrections_raw)
            or receipt.get("retrieved_at_utc") != schedule_source.get("retrieved_at_utc")
            or receipt.get("corrections_retrieved_at_utc") != corrections_source.get("retrieved_at_utc")):
        raise ValueError("schedule evidence receipt does not bind both source files")
    return True


def _last_verified_snapshot(root: Path) -> dict | None:
    snapshot = read_status(root).get("schedule")
    while isinstance(snapshot, dict):
        # Older failures wrapped the entire previous status. A formerly current
        # schedule may also be marked stale because its receipt is over 48h old.
        if snapshot.get("evidence_complete") is True or snapshot.get("state") == "stale":
            try:
                verify_schedule_snapshot(root, snapshot)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
            else:
                return {key: value for key, value in snapshot.items() if key != "last_verified_snapshot"}
        snapshot = snapshot.get("last_verified_snapshot")
    return None


def capture_schedule(root: Path, *, now: datetime | None = None, fetcher=_fetch,
                     cot_root: Path | None = None, base_sha: str = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580") -> dict:
    """Capture both official calendar and special-announcement page immutably."""
    now = (now or _now()).astimezone(UTC)
    year = now.astimezone(ET).year
    try:
        schedule_raw, schedule_final, schedule_received = fetcher(SCHEDULE_URL)
        schedule = parse_release_schedule(schedule_raw, year=year)
        corrections_raw, corrections_final, corrections_received = fetcher(CORRECTIONS_URL)
        if not corrections_raw:
            raise ValueError("CFTC corrections/announcements page is empty")
    except Exception as exc:
        status = {"state": "unknown", "evidence_complete": False,
                  "error_summary": f"官方排期證據未能完整更新：{type(exc).__name__}: {exc}",
                  "last_verified_snapshot": _last_verified_snapshot(Path(root)),
                  "alert": {"state": "unknown", "action": "確認 CFTC 官方 Release Schedule 和修訂公告"}}
        update_status({"schedule": status}, root)
        return status
    schedule_sha, corrections_sha = _sha(schedule_raw), _sha(corrections_raw)
    evidence_root = Path(root) / ".cache" / "operations" / "cftc-schedule" / year.__str__()
    schedule_path = evidence_root / f"schedule-{schedule_sha}.html"
    corrections_path = evidence_root / f"announcements-{corrections_sha}.html"
    for path, raw, expected_sha in ((schedule_path, schedule_raw, schedule_sha),
                                    (corrections_path, corrections_raw, corrections_sha)):
        if path.exists():
            if path.is_symlink() or _sha(path.read_bytes()) != expected_sha:
                raise ValueError("existing content-addressed CFTC evidence failed SHA")
        else:
            _atomic_write(path, raw)
    schedule_receipt = {"source_url": SCHEDULE_URL, "final_url": schedule_final,
                        "retrieved_at_utc": schedule_received, "sha256": schedule_sha,
                        "bytes": len(schedule_raw), "corrections_url": CORRECTIONS_URL,
                        "corrections_final_url": corrections_final,
                        "corrections_retrieved_at_utc": corrections_received,
                        "corrections_sha256": corrections_sha,
                        "corrections_bytes": len(corrections_raw)}
    receipt_raw = (json.dumps(schedule_receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    receipt_sha = _sha(receipt_raw)
    receipt_path = evidence_root / f"receipt-{receipt_sha}.json"
    if receipt_path.exists():
        if receipt_path.is_symlink() or _sha(receipt_path.read_bytes()) != receipt_sha:
            raise ValueError("existing CFTC schedule receipt failed SHA")
    else:
        _atomic_write(receipt_path, receipt_raw)
    now_utc = now
    schedule_age = (now_utc - datetime.fromisoformat(schedule_received.replace("Z", "+00:00"))).total_seconds()
    correction_age = (now_utc - datetime.fromisoformat(corrections_received.replace("Z", "+00:00"))).total_seconds()
    if max(schedule_age, correction_age) > MAX_SCHEDULE_AGE_HOURS * 3600:
        state = {"state": "stale", "evidence_complete": False,
                 "error_summary": "官方排期或修訂公告收據已超過 48 小時",
                 "alert": {"state": "unknown", "action": "重新擷取並核對官方排期／公告"}}
    else:
        current = read_status(root)
        candidates = []
        for event in schedule["events"]:
            scheduled = datetime.fromisoformat(event["scheduled_instant_utc"].replace("Z", "+00:00"))
            if now_utc > scheduled + timedelta(hours=DELAY_HOURS):
                candidates.append((scheduled, event))
        latest_overdue_candidate = max(candidates, default=(None, None), key=lambda x: x[0])
        scheduled_at, event = latest_overdue_candidate
        if event is None:
            alert = {"state": "not_due", "action": "無超過 48 小時的已排定發布事件"}
        else:
            report_date = _report_date_for_release(event["scheduled_release_date"])
            if report_date is None:
                alert = {"state": "unknown", "scheduled_event": event,
                         "action": "官方排期日期未能按已驗證週報映射至週二持倉日；不推算"}
            else:
                from .cot_status import verified_report_date_status
                if cot_root is None:
                    from ..data import config
                    cot_root = config.cot_data_dir()
                report_status = verified_report_date_status(cot_root, base_sha, report_date)
                if report_status["state"] == "complete":
                    alert = {"state": "not_overdue", "scheduled_event": event,
                             "expected_report_date": report_date,
                             "verified_report": report_status,
                             "action": "該排期對應持倉週的八組官方報表均已驗證"}
                elif report_status["state"] == "absent":
                    alert = {"state": "overdue", "scheduled_event": event,
                             "expected_report_date": report_date,
                             "verified_report": report_status,
                             "action": "該期報表仍缺；檢查 COT poller、官方報表和收件收據"}
                else:
                    alert = {"state": "unknown", "scheduled_event": event,
                             "expected_report_date": report_date,
                             "verified_report": report_status,
                             "action": "該期報表不完整或來源驗證失敗；先核對 CFTC 證據，不作逾期判定"}
        state = {"state": "current", "evidence_complete": True,
                 "schedule_year": year, "events": schedule["events"],
                 "alert_evaluated_at_utc": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                 "schedule_source": {"url": schedule_final, "sha256": schedule_sha,
                                     "retrieved_at_utc": schedule_received,
                                     "receipt_sha256": receipt_sha,
                                     "receipt_path": str(receipt_path.relative_to(root)),
                                     "archive_path": str(schedule_path.relative_to(root))},
                 "corrections_source": {"url": corrections_final, "sha256": corrections_sha,
                                        "retrieved_at_utc": corrections_received,
                                        "receipt_sha256": receipt_sha,
                                        "receipt_path": str(receipt_path.relative_to(root)),
                                        "archive_path": str(corrections_path.relative_to(root))},
                 "schedule_time_is_estimate": True,
                 "alert": alert}
    update_status({"schedule": state}, root)
    return state


def _report_date_for_release(release_day: str) -> str | None:
    """Known CFTC weekly index mapping: Friday release Tue holdings; Mon holiday delay prior Tue."""
    date_value = datetime.fromisoformat(release_day).date()
    if date_value.weekday() == 4:
        return (date_value - timedelta(days=3)).isoformat()
    if date_value.weekday() == 0:
        return (date_value - timedelta(days=6)).isoformat()
    return None
