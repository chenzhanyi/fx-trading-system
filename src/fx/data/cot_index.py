"""Verification helpers for fresh CFTC HistoricalViewable index receipts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


INDEX_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalViewable/index.htm"
_DATE_LINK = re.compile(rb"href=[\"']((?:[^\"']*/)?cot(\d{6})(?:\.html?)?)[\"']", re.I)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _utc(value: str | datetime) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("CFTC index proof time must include a timezone")
    return value.astimezone(timezone.utc)


def verify_current_index_proof(html_bytes: bytes, receipt_bytes: bytes, *,
                               not_before_utc: str | datetime,
                               not_after_utc: str | datetime) -> dict:
    """Verify an official index capture and return a content-bound watermark.

    The proof deliberately receives bytes rather than paths so a caller cannot
    substitute a local filename or mutable CURRENT pointer for the captured
    response. Revalidation requires the same original bytes and receipt.
    """
    if not isinstance(html_bytes, bytes) or not html_bytes:
        raise ValueError("CFTC current index HTML bytes are required")
    if not isinstance(receipt_bytes, bytes) or not receipt_bytes:
        raise ValueError("CFTC current index receipt bytes are required")
    try:
        receipt = json.loads(receipt_bytes)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("CFTC current index receipt is invalid JSON") from exc
    if not isinstance(receipt, dict):
        raise ValueError("CFTC current index receipt must be an object")
    digest, size = _sha(html_bytes), len(html_bytes)
    if receipt.get("sha256") != digest or receipt.get("bytes") != size:
        raise ValueError("CFTC current index bytes do not match their receipt SHA/size")
    for field in ("source_url", "final_url"):
        value = receipt.get(field)
        parsed = urlparse(value) if isinstance(value, str) else None
        if (parsed is None or parsed.scheme != "https" or parsed.hostname != "www.cftc.gov"
                or parsed.path.rstrip("/") != urlparse(INDEX_URL).path.rstrip("/")):
            raise ValueError("CFTC current index receipt URL is not the official index endpoint")
    retrieved = receipt.get("retrieved_at_utc")
    if not isinstance(retrieved, str):
        raise ValueError("CFTC current index receipt lacks retrieved_at_utc")
    retrieved_dt = _utc(retrieved)
    lower, upper = _utc(not_before_utc), _utc(not_after_utc)
    if lower > upper or not lower <= retrieved_dt <= upper:
        raise ValueError("CFTC current index receipt is outside the reservation preflight window")

    links = {}
    for href, stamp in _DATE_LINK.findall(html_bytes):
        try:
            day = datetime.strptime(stamp.decode("ascii"), "%m%d%y").date().isoformat()
        except (UnicodeError, ValueError):
            continue
        url = urljoin(receipt["final_url"], href.decode("utf-8", errors="strict"))
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != "www.cftc.gov":
            raise ValueError("CFTC current index links outside the official HTTPS host")
        prior = links.get(day)
        if prior is not None and prior != url:
            raise ValueError("CFTC current index has conflicting links for one report date")
        links[day] = url
    report_dates = sorted(links)
    if not report_dates:
        raise ValueError("CFTC current index contains no parseable dated report links")
    return {
        "schema": "fx-cot-index-proof-v1",
        "source_url": receipt["source_url"],
        "final_url": receipt["final_url"],
        "index_sha256": digest,
        "receipt_sha256": _sha(receipt_bytes),
        "retrieved_at_utc": retrieved_dt.isoformat().replace("+00:00", "Z"),
        "report_dates": report_dates,
        "date_links": [{"report_date": day, "url": links[day]} for day in report_dates],
        "observed_through_report_date": report_dates[-1],
    }


def capture_current_index(cache_root: str | Path, *, not_before_utc: str | datetime,
                          timeout: int = 20) -> dict:
    """Fetch, atomically preserve, and verify one current official index capture."""
    lower = _utc(not_before_utc)
    cache_root = Path(cache_root).resolve()
    cache_root.mkdir(parents=True, exist_ok=True)
    request = Request(INDEX_URL, headers={"User-Agent": "Audited-CFTC-COT-Index/1.0"})
    with urlopen(request, timeout=timeout) as response:
        html_bytes = response.read()
        final_url = response.geturl()
    retrieved_at = datetime.now(timezone.utc)
    receipt = {"source_url": INDEX_URL, "final_url": final_url,
               "sha256": _sha(html_bytes), "bytes": len(html_bytes),
               "retrieved_at_utc": retrieved_at.isoformat().replace("+00:00", "Z")}
    receipt_bytes = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    proof = verify_current_index_proof(html_bytes, receipt_bytes,
        not_before_utc=lower, not_after_utc=retrieved_at)
    directory = cache_root / "indexes" / f"{proof['index_sha256']}-{proof['receipt_sha256'][:16]}"
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.exists():
        if ((directory / "index.htm").read_bytes() != html_bytes
                or (directory / "receipt.json").read_bytes() != receipt_bytes):
            raise ValueError("current CFTC index capture hash path contains different bytes")
    else:
        staging = Path(tempfile.mkdtemp(prefix=".index-capture-", dir=directory.parent))
        try:
            for name, raw in (("index.htm", html_bytes), ("receipt.json", receipt_bytes)):
                path = staging / name
                with path.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            try:
                os.replace(staging, directory)
            except OSError:
                if not directory.exists():
                    raise
                if ((directory / "index.htm").read_bytes() != html_bytes
                        or (directory / "receipt.json").read_bytes() != receipt_bytes):
                    raise ValueError("concurrent CFTC index capture differs")
        finally:
            if staging.exists():
                for item in staging.iterdir():
                    item.unlink()
                staging.rmdir()
    return {**proof, "html_path": str(directory / "index.htm"),
            "receipt_path": str(directory / "receipt.json")}


_MOVING_PAGES = (
    ("legacy", "futures_only", "cme", "deacmelf"),
    ("legacy", "futures_only", "comex", "deacmxlf"),
    ("legacy", "combined", "cme", "deacmelof"),
    ("legacy", "combined", "comex", "deacmxlof"),
    ("tff", "futures_only", "financial", "financial_lf"),
    ("tff", "combined", "financial", "financial_lof"),
    ("disaggregated", "futures_only", "other", "other_lf"),
    ("disaggregated", "combined", "other", "other_lof"),
)


def capture_current_reports(cache_root: str | Path, *, not_before_utc: str | datetime,
                            timeout: int = 20) -> dict:
    """Fetch/preserve the eight official moving report pages as a point-in-time proof.

    The returned rows are evidence for preflight comparison only. They do not
    append to a live feed; a new or changed report must first pass the canonical
    append/correction path before a reservation can use it.
    """
    from .cot_live import _DISAG_DATE, _LEGACY_DATE, _TFF_DATE, parse_official_release
    import html

    lower = _utc(not_before_utc)
    root = Path(cache_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    captures = []
    artifacts = []
    patterns = {"legacy": _LEGACY_DATE, "disaggregated": _DISAG_DATE, "tff": _TFF_DATE}
    for report_type, series, family, stem in _MOVING_PAGES:
        area = "futures" if series == "futures_only" else "options"
        url = f"https://www.cftc.gov/dea/{area}/{stem}.htm"
        request = Request(url, headers={"User-Agent": "Audited-CFTC-COT-Moving-Capture/1.0"})
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            final_url = response.geturl()
        retrieved = datetime.now(timezone.utc)
        if final_url != url:
            raise ValueError(f"CFTC moving report redirected away from its official path: {url}")
        # Reuse the canonical live parser after extracting the report date it
        # must match against the locally generated fetch receipt.
        text = raw.decode("latin1", errors="replace")
        text = re.sub(r"<(?:br|/tr|/p|/div|/pre)\b[^>]*>", "\n", text, flags=re.I)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        match = patterns[report_type].search(text)
        if not match:
            raise ValueError(f"official moving report has no date heading: {url}")
        date_text = match.group(2)
        report_day = datetime.strptime(date_text, "%B %d, %Y").date().isoformat()
        receipt = {"source_url": url, "final_url": final_url, "report_date_in_request": report_day,
                   "sha256": _sha(raw), "bytes": len(raw),
                   "retrieved_at_utc": retrieved.isoformat().replace("+00:00", "Z")}
        receipt_raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        parsed = parse_official_release(raw, receipt, report_type, series)
        if _utc(parsed["retrieved_at_utc"]) < lower:
            raise ValueError("CFTC moving report receipt is outside the reservation preflight window")
        body = {"report_type": report_type, "series": series, "official_family": family,
                "report_date": parsed["report_date"], "updated_local_date": parsed["updated_local_date"],
                "retrieved_at_utc": parsed["retrieved_at_utc"],
                "official_public_bound_utc": parsed["official_public_bound_utc"],
                "report_sha256": _sha(raw), "receipt_sha256": _sha(receipt_raw),
                "records": [{"market_code": row["market_code"],
                             "open_interest": row["open_interest"],
                             "categories": row["categories"],
                             "raw_row_sha256": row["raw_row_sha256"]}
                            for row in parsed["records"]]}
        captures.append(body)
        directory = root / "moving-reports" / f"{body['report_sha256']}-{body['receipt_sha256'][:16]}"
        directory.parent.mkdir(parents=True, exist_ok=True)
        if directory.exists():
            if ((directory / "report.htm").read_bytes() != raw
                    or (directory / "receipt.json").read_bytes() != receipt_raw):
                raise ValueError("CFTC moving report hash path contains different bytes")
        else:
            staging = Path(tempfile.mkdtemp(prefix=".moving-capture-", dir=directory.parent))
            try:
                for name, payload in (("report.htm", raw), ("receipt.json", receipt_raw)):
                    with (staging / name).open("xb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                try:
                    os.replace(staging, directory)
                except OSError:
                    if not directory.exists():
                        raise
                    if ((directory / "report.htm").read_bytes() != raw
                            or (directory / "receipt.json").read_bytes() != receipt_raw):
                        raise ValueError("concurrent CFTC moving report capture differs")
            finally:
                if staging.exists():
                    for item in staging.iterdir():
                        item.unlink()
                    staging.rmdir()
        artifacts.append({"report_type": report_type, "series": series,
                          "official_family": family, "report_date": body["report_date"],
                          "report_sha256": body["report_sha256"],
                          "receipt_sha256": body["receipt_sha256"],
                          "html_path": (directory / "report.htm").relative_to(root).as_posix(),
                          "receipt_path": (directory / "receipt.json").relative_to(root).as_posix()})
    proof_body = {"schema": "fx-cot-moving-reports-proof-v1", "reports": captures}
    proof_sha = _sha(json.dumps(proof_body, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), allow_nan=False).encode("utf-8"))
    proof = {**proof_body, "proof_sha256": proof_sha, "artifacts": artifacts,
             "captured_after_utc": max(row["retrieved_at_utc"] for row in captures)}
    return verify_current_reports_proof(proof, root, not_before_utc=lower,
                                        not_after_utc=datetime.now(timezone.utc))


def verify_current_reports_proof(proof: dict, cache_root: str | Path,
                                 not_before_utc: str | datetime,
                                 not_after_utc: str | datetime) -> dict:
    """Re-read all eight captured moving pages and recompute their proof SHA."""
    from .cot_live import _DISAG_DATE, _LEGACY_DATE, _TFF_DATE, parse_official_release
    import html

    if not isinstance(proof, dict) or proof.get("schema") != "fx-cot-moving-reports-proof-v1":
        raise ValueError("unsupported CFTC moving-report proof schema")
    lower, upper = _utc(not_before_utc), _utc(not_after_utc)
    if lower > upper:
        raise ValueError("CFTC moving-report proof window is invalid")
    reports, artifacts = proof.get("reports"), proof.get("artifacts")
    if not isinstance(reports, list) or not isinstance(artifacts, list) or len(reports) != 8 or len(artifacts) != 8:
        raise ValueError("CFTC moving-report proof must contain exactly eight sources")
    root = Path(cache_root).resolve()
    expected = {(item[0], item[1], item[2], item[3]) for item in _MOVING_PAGES}
    patterns = {"legacy": _LEGACY_DATE, "disaggregated": _DISAG_DATE, "tff": _TFF_DATE}
    proof_by_key = {}
    for row in reports:
        if not isinstance(row, dict):
            raise ValueError("CFTC moving-report proof row is malformed")
        key = (row.get("report_type"), row.get("series"), row.get("official_family"))
        if key in proof_by_key or key not in {(a, b, c) for a, b, c, _ in expected}:
            raise ValueError("CFTC moving-report proof has duplicate or unknown family")
        proof_by_key[key] = row
    artifact_by_key = {}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValueError("CFTC moving-report artifact reference is malformed")
        key = (artifact.get("report_type"), artifact.get("series"), artifact.get("official_family"))
        if key in artifact_by_key or key not in proof_by_key:
            raise ValueError("CFTC moving-report artifact reference is duplicate or unknown")
        artifact_by_key[key] = artifact
    if set(proof_by_key) != {(a, b, c) for a, b, c, _ in expected} or set(artifact_by_key) != set(proof_by_key):
        raise ValueError("CFTC moving-report proof omits a required official source family")

    verified_rows = []
    retrieved_times = []
    for report_type, series, family, stem in _MOVING_PAGES:
        key = (report_type, series, family)
        row, artifact = proof_by_key[key], artifact_by_key[key]
        for path_field in ("html_path", "receipt_path"):
            rel = Path(artifact.get(path_field, ""))
            if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                raise ValueError("CFTC moving-report artifact path is unsafe")
        html_candidate = root / artifact["html_path"]
        receipt_candidate = root / artifact["receipt_path"]
        if html_candidate.is_symlink() or receipt_candidate.is_symlink():
            raise ValueError("CFTC moving-report artifact must not be a symlink")
        html_path = html_candidate.resolve()
        receipt_path = receipt_candidate.resolve()
        if root not in html_path.parents or root not in receipt_path.parents:
            raise ValueError("CFTC moving-report artifact escaped its pinned capture root")
        raw, receipt_raw = html_path.read_bytes(), receipt_path.read_bytes()
        if (_sha(raw) != artifact.get("report_sha256") or _sha(receipt_raw) != artifact.get("receipt_sha256")
                or row.get("report_sha256") != artifact.get("report_sha256")
                or row.get("receipt_sha256") != artifact.get("receipt_sha256")):
            raise ValueError("CFTC moving-report raw source or receipt SHA mismatch")
        try:
            receipt = json.loads(receipt_raw)
        except (ValueError, UnicodeError) as exc:
            raise ValueError("CFTC moving-report receipt is invalid JSON") from exc
        area = "futures" if series == "futures_only" else "options"
        url = f"https://www.cftc.gov/dea/{area}/{stem}.htm"
        if receipt.get("source_url") != url or receipt.get("final_url") != url:
            raise ValueError("CFTC moving-report receipt URL differs from the fixed official source")
        retrieved = receipt.get("retrieved_at_utc")
        if not isinstance(retrieved, str) or not lower <= _utc(retrieved) <= upper:
            raise ValueError("CFTC moving-report receipt is outside the reservation preflight window")
        text = raw.decode("latin1", errors="replace")
        text = re.sub(r"<(?:br|/tr|/p|/div|/pre)\b[^>]*>", "\n", text, flags=re.I)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        match = patterns[report_type].search(text)
        if not match:
            raise ValueError("CFTC moving report no longer parses its expected report date")
        report_day = datetime.strptime(match.group(2), "%B %d, %Y").date().isoformat()
        if report_day != row.get("report_date") or receipt.get("report_date_in_request") != report_day:
            raise ValueError("CFTC moving report body date differs from proof/receipt")
        parsed = parse_official_release(raw, receipt, report_type, series)
        canonical = {"report_type": report_type, "series": series, "official_family": family,
            "report_date": parsed["report_date"], "updated_local_date": parsed["updated_local_date"],
            "retrieved_at_utc": parsed["retrieved_at_utc"],
            "official_public_bound_utc": parsed["official_public_bound_utc"],
            "report_sha256": _sha(raw), "receipt_sha256": _sha(receipt_raw),
            "records": [{"market_code": item["market_code"],
                         "open_interest": item["open_interest"],
                         "categories": item["categories"],
                         "raw_row_sha256": item["raw_row_sha256"]}
                        for item in parsed["records"]]}
        if row != canonical:
            raise ValueError("CFTC moving-report proof values differ from canonical reparse")
        verified_rows.append(canonical)
        retrieved_times.append(parsed["retrieved_at_utc"])
    body = {"schema": "fx-cot-moving-reports-proof-v1", "reports": verified_rows}
    proof_sha = _sha(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), allow_nan=False).encode("utf-8"))
    if proof.get("proof_sha256") != proof_sha:
        raise ValueError("CFTC moving-report canonical proof SHA mismatch")
    if proof.get("captured_after_utc") != max(retrieved_times):
        raise ValueError("CFTC moving-report receipt watermark differs from the page receipts")
    return proof
