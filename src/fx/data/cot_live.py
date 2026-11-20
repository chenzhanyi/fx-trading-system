"""Forward-only, append-only official COT release feed over a pinned history snapshot.

This module deliberately does not download data or infer a release weekday. A trusted
coordinator captures an official CFTC weekly HTML response and receipt, then calls
``append_official_release``. Each opened ``CotLiveStore`` pins one immutable HEAD view.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .cot import CotStore, CotUnavailable

if os.name == "nt":  # home workstation worker
    import msvcrt
else:  # Mac coordinator and Linux service
    import fcntl


@contextmanager
def _exclusive_file_lock(path: Path):
    """Cross-platform process lock for the single-writer live feed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            lock.seek(0)
            if lock.read(1) == b"":
                lock.seek(0)
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@contextmanager
def _nonblocking_file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            lock.seek(0)
            if lock.read(1) == b"":
                lock.seek(0)
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


_CODES = {"088691", "090741", "092741", "096742", "097741", "099741", "112741", "232741"}
_REPORT_TYPES = {"legacy", "disaggregated", "tff"}
_SERIES = {"futures_only", "combined"}
_FOOTER = re.compile(r"Updated\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
_CODE = re.compile(r"Code-(\d{6})")
_TFF_CODE = re.compile(r"CFTC Code\s*#\s*(\d{6})", re.I)
_LEGACY_DATE = re.compile(r"Commitments of Traders(?: with Delta-adjusted Options)?(?:\s*-\s*|\s+)(Futures Only|Futures and Options Combined|Options and Futures Combined|and Futures Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
_DISAG_DATE = re.compile(r"Disaggregated Commitments of Traders\s*-\s*(Futures Only|Options and Futures Combined),\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
_TFF_DATE = re.compile(r"Traders in Financial Futures\s*-\s*(Futures Only|Options and Futures Combined) Positions as of\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)
_NUM = re.compile(r"-?[\d,]+|\.")
_ALL = re.compile(r"^\s*All\s*:\s*(.*)$", re.M)
_POS = re.compile(r"^\s*Positions\s*\n\s*([\d, .-]+)\s*$", re.M)
_OPEN = re.compile(r"Open Interest is\s*([\d,]+)", re.I)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha_obj(value) -> str:
    return _sha(_canonical(value))


def feed_id_for_manifest_sha(base_manifest_sha256: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", base_manifest_sha256 or ""):
        raise ValueError("historical COT manifest SHA is invalid")
    return _sha_obj({"schema": "fx-cot-live-feed-id-v1", "base_manifest_sha256": base_manifest_sha256})


def _aware_utc(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    result = datetime.fromisoformat(text)
    if result.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return result.astimezone(timezone.utc)


def _after_updated_date(updated: date) -> str:
    local_midnight = datetime.combine(updated + timedelta(days=1), time.min,
                                      tzinfo=ZoneInfo("America/New_York"))
    return local_midnight.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_correction_evidence(html_bytes: bytes, receipt_bytes: bytes, report_date: str) -> dict:
    try:
        receipt = json.loads(receipt_bytes)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("CFTC correction receipt is invalid JSON") from exc
    if (_sha(html_bytes) != receipt.get("sha256") or len(html_bytes) != receipt.get("bytes")
            or not isinstance(receipt.get("final_url"), str)
            or not receipt["final_url"].startswith("https://www.cftc.gov/")):
        raise ValueError("CFTC correction notice bytes or official URL do not match its receipt")
    text = html.unescape(re.sub(r"<[^>]+>", " ", html_bytes.decode("latin1", errors="replace")))
    text = re.sub(r"\s+", " ", text).casefold()
    target = date.fromisoformat(report_date)
    date_forms = (target.strftime("%B %-d, %Y").casefold(), target.strftime("%B %d, %Y").casefold(),
                  target.strftime("%Y-%m-%d").casefold(), target.strftime("%m/%d/%Y").casefold())
    if not any(form in text for form in date_forms):
        raise ValueError("CFTC correction notice does not identify the affected report date")
    if not re.search(r"correct(?:ion|ed)?|revis(?:ed|ion)|reissu(?:ed|e)|erroneous|error", text, re.I):
        raise ValueError("CFTC official notice does not state a correction/revision")
    retrieved = receipt.get("retrieved_at_utc")
    if not isinstance(retrieved, str):
        raise ValueError("CFTC correction receipt has no retrieval timestamp")
    return {"sha256": _sha(html_bytes), "receipt_sha256": _sha(receipt_bytes),
            "source_url": receipt["final_url"], "retrieved_at_utc": _aware_utc(retrieved).isoformat().replace("+00:00", "Z")}


def _num(value: str):
    value = value.strip()
    return None if value in {"", "."} else int(value.replace(",", ""))


def _parse_row(report_type: str, section: str):
    if report_type in {"legacy", "disaggregated"}:
        match = _ALL.search(section)
        if not match:
            return None
        values = [_num(x) for x in _NUM.findall(match.group(1))]
        if report_type == "legacy" and len(values) == 10:
            categories = {
                "noncommercial": {"long": values[1], "short": values[2], "spread": values[3]},
                "commercial": {"long": values[4], "short": values[5], "spread": None},
                "nonreportable": {"long": values[8], "short": values[9], "spread": None},
            }
        elif report_type == "disaggregated" and len(values) == 14:
            categories = {
                "producer_merchant": {"long": values[1], "short": values[2], "spread": None},
                "swap_dealer": {"long": values[3], "short": values[4], "spread": values[5]},
                "managed_money": {"long": values[6], "short": values[7], "spread": values[8]},
                "other_reportable": {"long": values[9], "short": values[10], "spread": values[11]},
                "nonreportable": {"long": values[12], "short": values[13], "spread": None},
            }
        else:
            return None
        return {"open_interest": values[0], "categories": categories}
    position, open_interest = _POS.search(section), _OPEN.search(section)
    if not position or not open_interest:
        return None
    values = [_num(x) for x in _NUM.findall(position.group(1))]
    if len(values) != 14:
        return None
    return {"open_interest": _num(open_interest.group(1)), "categories": {
        "dealer": {"long": values[0], "short": values[1], "spread": values[2]},
        "asset_manager": {"long": values[3], "short": values[4], "spread": values[5]},
        "leveraged_money": {"long": values[6], "short": values[7], "spread": values[8]},
        "other_reportable": {"long": values[9], "short": values[10], "spread": values[11]},
        "nonreportable": {"long": values[12], "short": values[13], "spread": None},
    }}


def parse_official_release(raw: bytes, receipt: dict, report_type: str, series: str) -> dict:
    """Parse and validate a raw CFTC weekly response and its fetch receipt."""
    if report_type not in _REPORT_TYPES or series not in _SERIES:
        raise ValueError("unsupported COT report type/series")
    if _sha(raw) != receipt.get("sha256") or len(raw) != receipt.get("bytes"):
        raise ValueError("CFTC report bytes differ from fetch receipt")
    url = receipt.get("final_url")
    if not isinstance(url, str) or not url.startswith("https://www.cftc.gov/"):
        raise ValueError("CFTC report URL is not an official HTTPS CFTC URL")
    retrieval = receipt.get("retrieved_at_utc")
    if not isinstance(retrieval, str):
        raise ValueError("CFTC fetch receipt has no retrieval timestamp")
    retrieved_at = _aware_utc(retrieval)
    text = raw.decode("latin1", errors="replace")
    text = re.sub(r"<(?:br|/tr|/p|/div|/pre)\b[^>]*>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    footer = _FOOTER.search(text)
    date_pattern = {"legacy": _LEGACY_DATE, "disaggregated": _DISAG_DATE, "tff": _TFF_DATE}[report_type]
    date_match = date_pattern.search(text)
    if not footer or not date_match:
        raise ValueError("CFTC report has no expected date heading or Updated footer")
    body_series = "combined" if "Combined" in date_match.group(1) else "futures_only"
    if body_series != series:
        raise ValueError("CFTC report body and requested series disagree")
    report_date = datetime.strptime(date_match.group(2), "%B %d, %Y").date()
    if report_date.isoformat() != receipt.get("report_date_in_request"):
        raise ValueError("CFTC report body date differs from requested official index date")
    updated = datetime.strptime(footer.group(1), "%B %d, %Y").date()
    if updated < report_date:
        raise ValueError("CFTC Updated footer precedes the report date")
    received_et_date = retrieved_at.astimezone(ZoneInfo("America/New_York")).date()
    if report_date > received_et_date:
        raise ValueError("CFTC report date is after the receipt retrieval date")
    if updated > received_et_date:
        raise ValueError("CFTC Updated footer is after the receipt retrieval date")
    code_pattern = _TFF_CODE if report_type == "tff" else _CODE
    marks = list(code_pattern.finditer(text))
    records = []
    for index, mark in enumerate(marks):
        code = mark.group(1)
        if code not in _CODES:
            continue
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        section = text[mark.start():end]
        parsed = _parse_row(report_type, section)
        if parsed is None:
            continue
        if report_type == "disaggregated" and code != "088691":
            continue
        if report_type == "tff" and code == "088691":
            continue
        records.append({"market_code": code, "report_date": report_date.isoformat(),
                        "updated_local_date": updated.isoformat(), "market_name": section.split("\n", 1)[0].strip(),
                        "open_interest": parsed["open_interest"], "categories": parsed["categories"],
                        "raw_row_sha256": _sha(section.encode("utf-8"))})
    if not records:
        raise ValueError("CFTC report contains no supported parsed market rows")
    return {"report_type": report_type, "series": series, "report_date": report_date.isoformat(),
            "updated_local_date": updated.isoformat(), "official_public_bound_utc": _after_updated_date(updated),
            "available_after_utc": retrieved_at.isoformat().replace("+00:00", "Z"),
            "retrieved_at_utc": retrieved_at.isoformat().replace("+00:00", "Z"), "records": records,
            "source_url": url}


def _index_report_dates(raw: bytes) -> list[str]:
    text = html.unescape(raw.decode("latin1", errors="replace"))
    dates = set()
    for _href, stamp in re.findall(r"href=[\"']([^\"']*/cot(\d{6})(?:\.html)?)[\"']", text, re.I):
        try:
            dates.add(datetime.strptime(stamp, "%m%d%y").date().isoformat())
        except ValueError:
            continue
    return sorted(dates)


def _release_family(root: Path, ref: dict) -> str | None:
    family = ref.get("official_family")
    if isinstance(family, str):
        return family
    try:
        release = json.loads((root / ref["manifest"]).read_text(encoding="utf-8"))
        url = release.get("source_files", {}).get("report.htm", {}).get("url", "")
        basename = Path(urlparse(url).path).name.lower().removesuffix(".htm")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    families = ("deacmelf", "deacmxlf", "deacmelof", "deacmxlof",
                "financial_lf", "financial_lof", "other_lf", "other_lof")
    return next((name for name in families if basename.startswith(name)), None)


def _write_exclusive(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())


def _publish_exclusive(path: Path, raw: bytes) -> None:
    """Atomically publish a complete immutable file without exposing partial bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(tmp_name, path)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise ValueError(f"immutable COT file already exists with different bytes: {path}")
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _atomic_replace(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _genesis(base_sha: str) -> bytes:
    return _canonical({"schema": "fx-cot-live-head-v1", "base_manifest_sha256": base_sha,
                       "sequence": 0, "parent_head_sha256": None, "releases": []})


def _load_head(root: Path, base_sha: str, requested_sha256: str | None = None):
    path = root / "HEAD.json"
    if not path.exists():
        raw = _genesis(base_sha)
        genesis_sha = _sha(raw)
        if requested_sha256 is not None and requested_sha256 != genesis_sha:
            raise ValueError("requested COT live index is not an ancestor of the active HEAD")
        return json.loads(raw), raw, genesis_sha
    raw = path.read_bytes()
    try:
        head = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("COT live feed HEAD is unreadable") from exc
    if (not isinstance(head, dict) or head.get("schema") != "fx-cot-live-head-v1"
            or head.get("base_manifest_sha256") != base_sha
            or type(head.get("sequence")) is not int
            or not isinstance(head.get("releases"), list)
            or head["sequence"] != len(head["releases"])):
        raise ValueError("COT live feed HEAD does not match the pinned historical snapshot")
    genesis_raw = _genesis(base_sha)
    expected_parent = _sha(genesis_raw)
    prefixes = {expected_parent: (json.loads(genesis_raw), genesis_raw)}
    for seq, item in enumerate(head["releases"], start=1):
        if item.get("sequence") != seq or item.get("parent_head_sha256") != expected_parent:
            raise ValueError("COT live feed append chain is broken")
        rel = item.get("manifest")
        if not isinstance(rel, str) or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError("COT live release manifest path is invalid")
        release_path = (root / rel).resolve()
        if root.resolve() not in release_path.parents:
            raise ValueError("COT live release manifest escaped feed root")
        release_raw = release_path.read_bytes()
        if _sha(release_raw) != item.get("manifest_sha256"):
            raise ValueError("COT live release manifest SHA mismatch")
        release = json.loads(release_raw)
        if (release.get("schema") != "fx-cot-live-release-v1"
                or release.get("report_type") != item.get("report_type")
                or release.get("series") != item.get("series")
                or release.get("report_date") != item.get("report_date")
                or release.get("official_family") != item.get("official_family")
                or release.get("receipt_sha256") != item.get("receipt_sha256")):
            raise ValueError("COT live head descriptor differs from its immutable release")
        # Each prefix is an immutable head state; its digest chains the next append.
        prefix = {"schema": head["schema"], "base_manifest_sha256": base_sha,
                  "sequence": seq, "parent_head_sha256": item["parent_head_sha256"],
                  "releases": head["releases"][:seq]}
        prefix_raw = _canonical(prefix)
        expected_parent = _sha(prefix_raw)
        prefixes[expected_parent] = (prefix, prefix_raw)
    if head["releases"]:
        if (head.get("parent_head_sha256") != head["releases"][-1]["parent_head_sha256"]
                or expected_parent != _sha(raw)):
            raise ValueError("COT live HEAD bytes are not canonical append-chain JSON")
    active_sha = _sha(raw)
    if requested_sha256 is None or requested_sha256 == active_sha:
        return head, raw, active_sha
    try:
        prefix, prefix_raw = prefixes[requested_sha256]
    except KeyError:
        raise ValueError("requested COT live index is unknown or not an active-HEAD ancestor") from None
    return prefix, prefix_raw, requested_sha256


class CotLiveStore:
    """Pinned composite view over immutable history plus append-only live releases."""

    def __init__(self, historical_store: CotStore, live_root: str | Path, *, index_sha256: str | None = None,
                 release_time_policy: str | None = None, _build_index: bool = True):
        if release_time_policy is None:
            release_time_policy = getattr(historical_store, "release_time_policy", None)
        if getattr(historical_store, "release_time_policy", None) != release_time_policy:
            historical_store = historical_store.with_release_time_policy(release_time_policy)
        self.historical_store = historical_store
        self.release_time_policy = release_time_policy
        self.root = Path(live_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.base_manifest_sha256 = historical_store.manifest_sha256
        self.feed_id = feed_id_for_manifest_sha(self.base_manifest_sha256)
        identity_path = self.root / "IDENTITY.json"
        identity = {"schema": "fx-cot-live-identity-v1", "feed_id": self.feed_id,
                    "base_manifest_sha256": self.base_manifest_sha256}
        identity_raw = _canonical(identity) + b"\n"
        if identity_path.exists():
            if identity_path.read_bytes() != identity_raw:
                raise ValueError("COT live feed is already bound to a different historical snapshot")
        else:
            _publish_exclusive(identity_path, identity_raw)
        self._head, self._head_bytes, self.live_manifest_sha256 = _load_head(
            self.root, self.base_manifest_sha256, index_sha256)
        self.index_sha256 = self.live_manifest_sha256
        self.composite_manifest_sha256 = _sha_obj({"schema": "fx-cot-composite-v1",
            "base_manifest_sha256": self.base_manifest_sha256,
            "live_manifest_sha256": self.live_manifest_sha256,
            "release_manifest_sha256s": [x["manifest_sha256"] for x in self._head["releases"]]})
        self.manifest_sha256 = self.composite_manifest_sha256
        self._view = self._build_view() if _build_index else None

    @property
    def source_file_sha256s(self) -> tuple[str, ...]:
        return self._view.source_file_sha256s

    def as_of(self, *args, **kwargs):
        return self._view.as_of(*args, **kwargs)

    def history(self, *args, **kwargs):
        return self._view.history(*args, **kwargs)

    def _build_view(self) -> CotStore:
        source_files = {}
        rows = []
        for rel, entry in self.historical_store._source_files.items():
            source_files[f"historical/{rel}"] = dict(entry)
        for original in self.historical_store._manifest["observations"]:
            row = dict(original)
            for field in ("source_file", "pre_source_file", "release_evidence_file",
                          "correction_evidence_file", "correction_receipt_file"):
                if row.get(field):
                    row[field] = f"historical/{row[field]}"
            row.update({"_base_manifest_sha256": self.base_manifest_sha256,
                        "_live_manifest_sha256": self.live_manifest_sha256,
                        "_composite_manifest_sha256": self.composite_manifest_sha256})
            rows.append(row)
        report_dates = {key: list(value) for key, value in self.historical_store._report_dates.items()}
        for release_ref in self._head["releases"]:
            release_sha = release_ref["manifest_sha256"]
            release_manifest_rel = release_ref["manifest"]
            release_root = (self.root / release_manifest_rel).parent
            release = json.loads((self.root / release_manifest_rel).read_bytes())
            for key, dates in release.get("official_report_dates", {}).items():
                if key not in report_dates:
                    report_dates[key] = []
                report_dates[key].extend(day for day in dates if day not in report_dates[key])
            for rel, entry in release["source_files"].items():
                source_files[f"live/{release_sha}/{rel}"] = dict(entry)
            for original in release["observations"]:
                row = dict(original)
                updated_local_date = (release.get("updated_local_date")
                                      or release_ref.get("updated_local_date")
                                      or row.get("updated_local_date")
                                      or row.get("release_updated_local_date"))
                if isinstance(updated_local_date, str):
                    # Older immutable release observations omit the footer date
                    # even though the validated parent release manifest carries
                    # it. Project it into the read view only; do not rewrite the
                    # append-only manifest or its SHA.
                    row.setdefault("release_updated_local_date", updated_local_date)
                    row.setdefault("updated_local_date", updated_local_date)
                for field in ("source_file", "pre_source_file", "release_evidence_file",
                              "correction_evidence_file", "correction_receipt_file"):
                    if row.get(field):
                        row[field] = f"live/{release_sha}/{row[field]}"
                row.update({"_base_manifest_sha256": self.base_manifest_sha256,
                            "_live_manifest_sha256": self.live_manifest_sha256,
                            "_composite_manifest_sha256": self.composite_manifest_sha256,
                            "_live_release_receipt_sha256": release["receipt_sha256"]})
                rows.append(row)
                key = f"{row['report_type']}:{row['series']}"
                report_dates.setdefault(key, [])
                if row["report_date"] not in report_dates[key]:
                    report_dates[key].append(row["report_date"])
        report_dates = {key: sorted(values) for key, values in report_dates.items()}
        body = {"schema": "fx-cot-snapshot-v1", "requirements": self.historical_store._requirements,
                "report_dates": report_dates, "source_files": source_files, "observations": rows,
                "build_info": {"composite_of": self.base_manifest_sha256,
                               "live_manifest_sha256": self.live_manifest_sha256}}

        def resolve_source(rel: str) -> Path:
            parts = Path(rel).parts
            if not parts or ".." in parts or Path(rel).is_absolute():
                raise ValueError("unsafe composite COT source path")
            if parts[0] == "historical" and len(parts) >= 2:
                path = self.historical_store.root.joinpath(*parts[1:]).resolve()
                if self.historical_store.root != path and self.historical_store.root not in path.parents:
                    raise ValueError("historical COT source escaped its root")
                return path
            if parts[0] == "live" and len(parts) >= 3:
                path = self.root.joinpath("releases", parts[1], *parts[2:]).resolve()
                if self.root not in path.parents:
                    raise ValueError("live COT source escaped its root")
                return path
            raise ValueError("unknown composite COT source namespace")

        # Composite snapshots are derived data, not durable evidence. Build the
        # query index in memory so each append does not persist a copy of every
        # historical observation and source manifest.
        return CotStore(self.root, body, verify_sources=True, source_resolver=resolve_source,
                        release_time_policy=self.release_time_policy)


def append_official_release(live_root: str | Path, historical_store: CotStore,
                            html_bytes: bytes, receipt_bytes: bytes,
                            report_type: str, series: str, *,
                            correction_html_bytes: bytes | None = None,
                            correction_receipt_bytes: bytes | None = None,
                            discovery_sources: dict[str, bytes] | None = None) -> dict:
    """Atomically append one official page after validating it against the feed head.

    One call appends a single report family/series/date. New report dates advance in
    order. Delayed or corrected dates already present in the pinned annual calendar
    may be appended, but only from the receipt time forward; changed values require
    a CFTC correction notice. Unknown historical backfill is rejected.
    """
    root = Path(live_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".append.lock"
    with _exclusive_file_lock(lock_path):
        store = CotLiveStore(historical_store, root, _build_index=False)
        try:
            receipt = json.loads(receipt_bytes)
        except (ValueError, UnicodeError) as exc:
            raise ValueError("CFTC fetch receipt is invalid JSON") from exc
        parsed = parse_official_release(html_bytes, receipt, report_type, series)
        official_family = receipt.get("official_family")
        if (official_family is not None and (not isinstance(official_family, str)
                or not re.fullmatch(r"[a-z0-9_-]{1,40}", official_family))):
            raise ValueError("CFTC live receipt has an invalid report-family identifier")
        calendar_dates = receipt.get("official_report_dates", [])
        if (not isinstance(calendar_dates, list) or not calendar_dates
                or any(not isinstance(day, str) for day in calendar_dates)
                or calendar_dates != sorted(set(calendar_dates))):
            raise ValueError("CFTC live receipt lacks a sorted official report-date calendar")
        try:
            for day in calendar_dates:
                date.fromisoformat(day)
        except ValueError as exc:
            raise ValueError("CFTC live receipt has an invalid official report date") from exc
        if parsed["report_date"] not in calendar_dates:
            raise ValueError("report date is absent from the pinned official index calendar")
        if discovery_sources and "cftc-historical-index.html" in discovery_sources:
            expected_calendar = set(_index_report_dates(discovery_sources["cftc-historical-index.html"]))
            # The moving official report may be newer than the dated archive index.
            expected_calendar.add(parsed["report_date"])
            if calendar_dates != sorted(expected_calendar):
                raise ValueError("live receipt report-date calendar differs from captured CFTC index bytes")
        latest = historical_store._report_dates.get(f"{report_type}:{series}", [])
        latest_base_date = max(latest) if latest else "0000-00-00"
        latest_live = [item["report_date"] for item in store._head["releases"]
                       if item["report_type"] == report_type and item["series"] == series]
        latest_date = max([latest_base_date, *latest_live])
        known_dates = set(historical_store._report_date_index.get(f"{report_type}:{series}", ()))
        known_dates.update(latest_live)
        for release_ref in store._head["releases"]:
            rel_manifest = json.loads((root / release_ref["manifest"]).read_bytes())
            known_dates.update(rel_manifest.get("official_report_dates", {}).get(
                f"{report_type}:{series}", ()))
        known_dates.update(calendar_dates)
        if parsed["report_date"] <= latest_date and parsed["report_date"] not in known_dates:
            raise ValueError(f"COT live feed rejects historical backfill for unknown report date {parsed['report_date']}")
        for row in parsed["records"]:
            category_names = set(row["categories"])
            if not category_names.intersection(historical_store._categories_by_key.get(
                    (row["market_code"], report_type, series), set())):
                raise ValueError(f"COT live contract/category key is not in pinned history: {row['market_code']}")
        def row_values(row):
            return {"categories": row.get("categories"), "open_interest": row.get("open_interest")}

        historical_rows = [row for row in historical_store._manifest["observations"]
                           if row.get("report_type") == report_type and row.get("series") == series
                           and row.get("report_date") == parsed["report_date"]]
        prior_live_rows = []
        same_release = None
        incoming_versions = {}
        for row in parsed["records"]:
            identity = {"market_code": row["market_code"], "report_type": report_type,
                        "series": series, "report_date": row["report_date"],
                        "categories": row["categories"], "open_interest": row["open_interest"]}
            incoming_versions[row["market_code"]] = _sha_obj(identity)
        for release_ref in store._head["releases"]:
            if ((release_ref["report_type"], release_ref["series"], release_ref["report_date"],
                 _release_family(root, release_ref)) !=
                    (report_type, series, parsed["report_date"], official_family)):
                continue
            old_manifest = json.loads((root / release_ref["manifest"]).read_bytes())
            prior_live_rows.extend(old_manifest["observations"])
            old_versions = {row["market_code"]: row["version_sha256"] for row in old_manifest["observations"]}
            if release_ref.get("updated_local_date") == parsed["updated_local_date"] and old_versions == incoming_versions:
                same_release = release_ref
        if same_release is not None:
            return {"sequence": same_release["sequence"], "release_manifest_sha256": same_release["manifest_sha256"],
                    "head_sha256": store.live_manifest_sha256, "report_date": parsed["report_date"],
                    "available_after_utc": None, "rows": len(parsed["records"]),
                    "receipt_sha256": same_release.get("receipt_sha256"), "idempotent": True}
        if historical_rows and all(
                any(row["market_code"] == old.get("market_code")
                    and row_values(row) == row_values(old)
                    and old.get("release_updated_local_date")
                    and old["release_updated_local_date"] >= parsed["updated_local_date"]
                    and (old.get("available_at_utc") or old.get("available_after_utc"))
                    for old in historical_rows)
                for row in parsed["records"]):
            return {"sequence": len(store._head["releases"]),
                    "release_manifest_sha256": None, "head_sha256": store.live_manifest_sha256,
                    "report_date": parsed["report_date"], "available_after_utc": None,
                    "rows": len(parsed["records"]), "receipt_sha256": None, "idempotent": True}
        prior_by_code: dict[str, list[dict]] = {}
        for old in historical_rows + prior_live_rows:
            prior_by_code.setdefault(old["market_code"], []).append(old)
        changed_codes = [row["market_code"] for row in parsed["records"]
                         if any(row_values(old) != row_values(row)
                                for old in prior_by_code.get(row["market_code"], []))]
        correction = None
        if changed_codes:
            if correction_html_bytes is None or correction_receipt_bytes is None:
                raise ValueError("changed COT report values require official correction notice evidence")
            correction = _validate_correction_evidence(correction_html_bytes, correction_receipt_bytes,
                                                       parsed["report_date"])
        elif (correction_html_bytes is None) != (correction_receipt_bytes is None):
            raise ValueError("correction notice HTML and receipt must be supplied together")
        elif correction_html_bytes is not None:
            # An announcement page may be present for other dates. For an unchanged
            # report it is not a required dependency and need not mention this date.
            try:
                correction = _validate_correction_evidence(correction_html_bytes, correction_receipt_bytes,
                                                           parsed["report_date"])
            except ValueError:
                correction = None
        # The live service can only use a report after its first verified report
        # receipt, and after receipt of the correction notice when one is required.
        receipt_available_after = parsed["retrieved_at_utc"]
        if correction is not None and _aware_utc(correction["retrieved_at_utc"]) > _aware_utc(receipt_available_after):
            receipt_available_after = correction["retrieved_at_utc"]
        receipt_sha = _sha(receipt_bytes)
        report_sha = _sha(html_bytes)
        observations = []
        for row in parsed["records"]:
            identity = {"market_code": row["market_code"], "report_type": report_type,
                        "series": series, "report_date": row["report_date"],
                        "categories": row["categories"], "open_interest": row["open_interest"]}
            observations.append({**identity, "market_name": row["market_name"],
                "available_at_utc": None, "available_after_utc": receipt_available_after,
                "official_public_bound_utc": parsed["official_public_bound_utc"],
                "acquired_at_utc": parsed["retrieved_at_utc"],
                "release_precision": "official_cftc_receipt_time", "release_evidence_sha256": receipt_sha,
                "release_evidence_file": "receipt.json", "source_url": parsed["source_url"],
                "source_file": "report.htm", "source_sha256": report_sha,
                "source_row": row["market_code"], "raw_row_sha256": row["raw_row_sha256"],
                "version_sha256": _sha_obj(identity), "contract_units": None,
                **({"correction_evidence_file": "correction.html",
                    "correction_evidence_sha256": correction["sha256"],
                    "correction_receipt_file": "correction_receipt.json",
                    "correction_receipt_sha256": correction["receipt_sha256"]} if correction else {})})
        source_files = {"report.htm": {"sha256": report_sha, "size_bytes": len(html_bytes),
                                        "role": "official_cftc_weekly_report", "url": parsed["source_url"]},
                        "receipt.json": {"sha256": receipt_sha, "size_bytes": len(receipt_bytes),
                                         "role": "official_cftc_weekly_fetch_receipt"}}
        discovery_files = {}
        for name, raw in sorted((discovery_sources or {}).items()):
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts or len(rel.parts) != 1:
                raise ValueError("discovery evidence names must be safe simple filenames")
            source_files[rel.name] = {"sha256": _sha(raw), "size_bytes": len(raw),
                                      "role": "official_cftc_discovery_page"}
            discovery_files[rel.name] = raw
        if correction:
            source_files["correction.html"] = {"sha256": correction["sha256"],
                "size_bytes": len(correction_html_bytes), "role": "official_cftc_correction_notice",
                "url": correction["source_url"]}
            source_files["correction_receipt.json"] = {"sha256": correction["receipt_sha256"],
                "size_bytes": len(correction_receipt_bytes), "role": "official_cftc_correction_receipt"}
        release_body = {"schema": "fx-cot-live-release-v1", "report_type": report_type, "series": series,
                        "report_date": parsed["report_date"], "updated_local_date": parsed["updated_local_date"],
                        "official_family": official_family,
                        "retrieved_at_utc": parsed["retrieved_at_utc"],
                        "official_public_bound_utc": parsed["official_public_bound_utc"],
                        "available_after_utc": receipt_available_after,
                        "official_report_dates": {f"{report_type}:{series}": calendar_dates},
                        "receipt_sha256": receipt_sha, "observations": observations,
                        "source_files": source_files, "correction_evidence": correction,
                        "changed_market_codes": changed_codes}
        release_raw = _canonical(release_body) + b"\n"
        release_sha = _sha(release_raw)
        sequence = len(store._head["releases"]) + 1
        previous_head_sha = store.live_manifest_sha256
        final_rel = f"releases/{release_sha}"
        (root / "releases").mkdir(parents=True, exist_ok=True)
        final_dir = root / final_rel
        stage_dir = Path(tempfile.mkdtemp(prefix=".release-", dir=root))
        try:
            _write_exclusive(stage_dir / "report.htm", html_bytes)
            _write_exclusive(stage_dir / "receipt.json", receipt_bytes)
            if correction is not None:
                _write_exclusive(stage_dir / "correction.html", correction_html_bytes)
                _write_exclusive(stage_dir / "correction_receipt.json", correction_receipt_bytes)
            for name, raw in discovery_files.items():
                _write_exclusive(stage_dir / name, raw)
            _write_exclusive(stage_dir / "manifest.json", release_raw)
            if final_dir.exists():
                existing = (final_dir / "manifest.json").read_bytes()
                if existing != release_raw:
                    raise ValueError("COT live release hash directory contains different bytes")
            else:
                os.replace(stage_dir, final_dir)
            descriptor = {"sequence": sequence, "manifest": f"{final_rel}/manifest.json",
                          "manifest_sha256": release_sha, "report_type": report_type,
                          "series": series, "report_date": parsed["report_date"],
                          "official_family": official_family,
                          "updated_local_date": parsed["updated_local_date"],
                          "receipt_sha256": receipt_sha,
                          "version_sha256s": [r["version_sha256"] for r in observations],
                          "parent_head_sha256": previous_head_sha}
            new_head = {"schema": "fx-cot-live-head-v1", "base_manifest_sha256": store.base_manifest_sha256,
                        "sequence": sequence, "parent_head_sha256": previous_head_sha,
                        "releases": [*store._head["releases"], descriptor]}
            head_raw = _canonical(new_head)
            _atomic_replace(root / "HEAD.json", head_raw)
            return {"sequence": sequence, "release_manifest_sha256": release_sha,
                    "head_sha256": _sha(head_raw), "report_date": parsed["report_date"],
                    "available_after_utc": receipt_available_after,
                    "rows": len(observations), "receipt_sha256": receipt_sha}
        finally:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
