#!/usr/bin/env python3
"""Read-only, row-level temporal audit for pinned CFTC COT snapshots.

The oracle never edits the input COT root. It writes a deterministic gzip JSONL
row ledger and a compact summary to a caller-selected output directory.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

POLICY = "ny_next_session_open_v1"
BASE_SHA = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
EXT_SHA = "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"
WARMUP_SHA = "afe25dc81cddf58d71c5d9a22c04fdde54d61f9ed4d0dc9d912fc11492c8774e"
LIVE_FEED = "abc217899055b2d0e8348a95d5d6a23a79565b079650f9be33e3dc79024f6dad"
UTC = timezone.utc
NY = ZoneInfo("America/New_York")
_SOURCE_SHA_INDEX: dict[int, dict[str, list[str]]] = {}
_RAW_EVIDENCE_CACHE: dict[tuple[str, str], bytes] = {}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def parse_utc(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp lacks timezone: {value}")
    return dt.astimezone(UTC)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def next_ny_open(local_day: str) -> datetime:
    """First Sunday–Thursday 17:00 New York strictly after the date ends."""
    day = date.fromisoformat(local_day) + timedelta(days=1)
    while day.weekday() not in {6, 0, 1, 2, 3}:
        day += timedelta(days=1)
    return datetime.combine(day, time(17), NY).astimezone(UTC)


def _row_timing(row: dict, *, live_received: str | None = None) -> dict:
    precision = row.get("release_precision") or "unknown"
    local_day = (row.get("release_updated_local_date") or row.get("updated_local_date")
                 or row.get("footer_updated_date"))
    exact = row.get("available_at_utc")
    evidence_after = None
    open_at = None
    gate = None
    inclusivity = "unknown"
    status = "unknown"
    exact_precisions = {"verified_instant", "official_release_instant",
                        "verified_publication_instant"}
    if exact and precision in exact_precisions:
        gate = parse_utc(exact)
        evidence_after = parse_utc(row["available_after_utc"]) if row.get("available_after_utc") else None
        if evidence_after:
            gate = max(gate, evidence_after)
        return {"release_precision": precision, "release_date_local": local_day,
                "estimated_session_open_utc": None,
                "strict_evidence_after_utc": iso(evidence_after),
                "effective_gate_utc": iso(gate), "gate_inclusive": False,
                "release_time_status": "已核實發布時刻", "temporal_status": "exact_instant"}
    if precision == "unknown" or not local_day:
        return {"release_precision": precision, "release_date_local": local_day,
                "estimated_session_open_utc": None, "strict_evidence_after_utc": None,
                "effective_gate_utc": None, "gate_inclusive": None,
                "release_time_status": "未知／阻擋",
                "temporal_status": "unknown_blocked"}
    if exact:
        return {"release_precision": precision, "release_date_local": local_day,
                "estimated_session_open_utc": None, "strict_evidence_after_utc": None,
                "effective_gate_utc": None, "gate_inclusive": None,
                "release_time_status": "未知／阻擋", "temporal_status": "unverified_exact_claim_blocked"}
    open_at = next_ny_open(local_day)
    if precision == "official_footer_date":
        gate = open_at
        inclusivity = "inclusive"
        status = "conservative_estimate"
        release_time_status = "發布時刻保守估計"
    elif precision == "wayback_capture_upper_bound":
        if row.get("available_after_utc"):
            evidence_after = parse_utc(row["available_after_utc"])
            gate = max(open_at, evidence_after)
            inclusivity = "inclusive" if open_at > evidence_after else "strict"
            status = "conservative_estimate_with_archive_bound"
            release_time_status = "發布時刻保守估計"
        else:
            status = "unknown_missing_archive_bound"
            release_time_status = "未知／阻擋"
    elif precision == "official_cftc_receipt_time":
        received = live_received or row.get("acquired_at_utc") or row.get("available_after_utc")
        if received:
            evidence_after = parse_utc(received)
            gate = max(open_at, evidence_after)
            inclusivity = "inclusive" if open_at > evidence_after else "strict"
            status = "conservative_estimate_with_receipt_bound"
            release_time_status = "發布時刻保守估計"
        else:
            status = "unknown_missing_receipt"
            release_time_status = "未知／阻擋"
    if gate is None:
        return {"release_precision": precision, "release_date_local": local_day,
                "estimated_session_open_utc": iso(open_at),
                "strict_evidence_after_utc": iso(evidence_after),
                "effective_gate_utc": None, "gate_inclusive": None,
                "release_time_status": release_time_status,
                "temporal_status": status}
    return {"release_precision": precision, "release_date_local": local_day,
            "estimated_session_open_utc": iso(open_at),
            "strict_evidence_after_utc": iso(evidence_after),
            "effective_gate_utc": iso(gate),
            "gate_inclusive": inclusivity == "inclusive",
            "release_time_status": release_time_status,
            "temporal_status": status}


def _manifest_path(root: Path, digest: str) -> Path:
    path = root / "snapshots" / digest / "manifest.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"pinned manifest missing: {digest}")
    raw = path.read_bytes()
    if sha(raw) != digest:
        raise ValueError(f"manifest hash mismatch: {digest}")
    return path


def _proof_indices(root: Path, manifest: dict) -> tuple[dict, dict]:
    official = {}
    wayback = {}
    for rel, entry in manifest.get("source_files", {}).items():
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        if role not in {"official_weekly_release_evidence_index", "release_evidence_index"}:
            continue
        path = root / rel
        if not path.is_file() or path.is_symlink():
            continue
        raw = path.read_bytes()
        if sha(raw) != entry.get("sha256"):
            raise ValueError(f"release evidence index SHA mismatch: {rel}")
        index = json.loads(raw)
        target = wayback if index.get("schema") == "cftc-cot-wayback-release-evidence-v1" else official
        for proof in index.get("proofs", []):
            key = (proof.get("report_type"), proof.get("series"), proof.get("market_code"), proof.get("report_date"))
            target.setdefault(key, []).append(proof)
        for proof in index.get("availability", []):
            key = (proof.get("report_type"), proof.get("series"), proof.get("market_code"), proof.get("report_date"))
            target.setdefault(key, []).append(proof)
    return official, wayback


def _raw_derived_timing(root: Path, manifest: dict, row: dict,
                        proof_maps: tuple[dict, dict], *, live_receipt: dict | None = None) -> dict:
    """Derive the gate from SHA-verified raw evidence, independently of CotStore."""
    precision = row.get("release_precision") or "unknown"
    key = (row.get("report_type"), row.get("series"), row.get("market_code"), row.get("report_date"))
    official, wayback = proof_maps
    all_sources = manifest.get("source_files", {})
    source_by_sha = _SOURCE_SHA_INDEX.get(id(manifest))
    if source_by_sha is None:
        source_by_sha = defaultdict(list)
        for rel, meta in all_sources.items():
            if isinstance(meta, dict):
                source_by_sha[meta.get("sha256")].append(rel)
        _SOURCE_SHA_INDEX[id(manifest)] = source_by_sha

    def verified_file(rel: str, digest: str) -> bytes:
        if not rel or not digest or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError("invalid evidence locator")
        cache_key = (str(root), digest)
        raw = _RAW_EVIDENCE_CACHE.get(cache_key)
        if raw is None:
            path = root / rel
            raw = path.read_bytes()
            if sha(raw) != digest:
                raise ValueError(f"raw evidence SHA mismatch: {rel}")
            _RAW_EVIDENCE_CACHE[cache_key] = raw
        meta = all_sources.get(rel)
        if meta and meta.get("sha256") != digest:
            raise ValueError(f"manifest evidence SHA mismatch: {rel}")
        return raw

    def footer_day(raw: bytes) -> str:
        text = raw.decode("latin-1", errors="replace")
        found = re.findall(r"Updated\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", text, flags=re.I)
        if len(set(found)) != 1:
            raise ValueError("raw source does not contain one unambiguous Updated footer")
        return datetime.strptime(found[0], "%B %d, %Y").date().isoformat()

    def receipt_from_sha(digest: str) -> tuple[str, dict]:
        for rel in source_by_sha.get(digest, []):
            raw = verified_file(rel, digest)
            try:
                value = json.loads(raw)
            except Exception:
                continue
            return rel, value
        raise ValueError("receipt SHA is not present in pinned source files")

    def evidence_from_sha(digest: str, suggested: str | None = None) -> bytes:
        candidates = ([suggested] if suggested in all_sources else []) + source_by_sha.get(digest, [])
        for rel in dict.fromkeys(candidates):
            raw = verified_file(rel, digest)
            return raw
        raise ValueError("raw evidence SHA is not present in pinned source files")

    if precision in {"verified_instant", "official_release_instant", "verified_publication_instant"}:
        if not row.get("available_at_utc"):
            raise ValueError("verified precision lacks timestamp")
        return _row_timing(row)
    if precision == "official_footer_date":
        proofs = [p for p in official.get(key, []) if p.get("evidence_sha256") == row.get("release_evidence_sha256")]
        if not proofs:
            return _row_timing({"release_precision": "unknown"})
        proof = proofs[0]
        raw = evidence_from_sha(proof["evidence_sha256"], proof.get("evidence_file"))
        actual_day = footer_day(raw)
        if actual_day != proof.get("updated_local_date") or actual_day != row.get("release_updated_local_date"):
            raise ValueError("official footer date does not match row/proof")
        _, receipt = receipt_from_sha(proof["receipt_sha256"])
        if receipt.get("sha256") != proof["evidence_sha256"] or receipt.get("bytes") != len(raw):
            raise ValueError("official weekly receipt does not bind raw evidence")
        independent = dict(row, release_updated_local_date=actual_day,
                           release_precision="official_footer_date", available_at_utc=None,
                           available_after_utc=None)
        return _row_timing(independent)
    if precision == "wayback_capture_upper_bound":
        proofs = [p for p in wayback.get(key, []) if p.get("evidence_sha256") == row.get("release_evidence_sha256")]
        if not proofs:
            return _row_timing({"release_precision": "unknown"})
        proof = proofs[0]
        raw = evidence_from_sha(proof["evidence_sha256"], proof.get("evidence_file"))
        actual_day = footer_day(raw)
        capture = parse_utc(proof["memento_datetime"])
        _, receipt = receipt_from_sha(proof["receipt_sha256"])
        receipt_capture = datetime.strptime(receipt["memento_datetime"], "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=UTC)
        if (actual_day != proof.get("footer_updated_date") or
                iso(capture) != iso(parse_utc(proof["available_after_utc"])) or
                iso(receipt_capture) != iso(capture)):
            raise ValueError("Wayback capture receipt/footer does not match proof")
        independent = dict(row, release_updated_local_date=actual_day,
                           release_precision=precision, available_at_utc=None,
                           available_after_utc=iso(capture))
        return _row_timing(independent)
    if precision == "official_cftc_receipt_time" and live_receipt:
        receipt_sha = live_receipt.get("receipt_sha256") or row.get("release_evidence_sha256")
        receipt_rel = row.get("release_evidence_file")
        feed_root = live_receipt.get("_feed_root")
        if not feed_root:
            return _row_timing({"release_precision": "unknown"})
        receipt_path = Path(feed_root) / receipt_rel
        raw_receipt = receipt_path.read_bytes()
        if sha(raw_receipt) != receipt_sha:
            raise ValueError("live raw receipt SHA mismatch")
        receipt = json.loads(raw_receipt)
        received = receipt.get("retrieved_at_utc")
        if not received or received != live_receipt.get("retrieved_at_utc"):
            raise ValueError("live receipt time mismatch")
        source_rel, source_sha = row.get("source_file"), row.get("source_sha256")
        source_path = Path(feed_root) / str(Path(receipt_rel).parent) / source_rel
        source_raw = source_path.read_bytes()
        if sha(source_raw) != source_sha:
            raise ValueError("live raw report SHA mismatch")
        actual_day = footer_day(source_raw)
        if actual_day != (row.get("release_updated_local_date") or row.get("updated_local_date")):
            raise ValueError("live raw footer mismatch")
        independent = dict(row, release_updated_local_date=actual_day,
                           release_precision=precision, available_at_utc=None,
                           available_after_utc=received)
        return _row_timing(independent, live_received=received)
    return _row_timing({"release_precision": "unknown"})


def _evidence_index_stats(root: Path, manifest: dict) -> dict:
    result = {}
    for rel, entry in manifest.get("source_files", {}).items():
        if not isinstance(entry, dict) or entry.get("role") not in {
                "official_weekly_release_evidence_index", "release_evidence_index"}:
            continue
        path = root / rel
        raw = path.read_bytes()
        digest = sha(raw)
        if digest != entry.get("sha256"):
            raise ValueError(f"release evidence index SHA mismatch: {rel}")
        index = json.loads(raw)
        result[rel] = {"sha256": digest, "schema": index.get("schema"),
                       "captures": len(index.get("captures", [])),
                       "availability_rows": len(index.get("availability", [])),
                       "proof_rows": len(index.get("proofs", [])),
                       "rejected_rows": len(index.get("rejected", [])),
                       "rejected": index.get("rejected", []),
                       "revision_conflict_count": len(index.get("revision_conflicts", [])),
                       "revision_conflicts": index.get("revision_conflicts", [])}
    return result


def _row_record(layer: str, manifest_sha: str, row: dict,
                proof_maps: tuple[dict, dict] = ({}, {}), *, live_meta: dict | None = None,
                timing: dict | None = None) -> dict:
    key = (row.get("report_type"), row.get("series"), row.get("market_code"), row.get("report_date"))
    official, wayback = proof_maps
    proofs = official.get(key, []) + wayback.get(key, [])
    timing = timing or _row_timing(row, live_received=(live_meta or {}).get("retrieved_at_utc"))
    return {
        "layer": layer,
        "manifest_sha256": manifest_sha,
        "report_date": row.get("report_date"),
        "report_year": (row.get("report_date") or "")[:4],
        "report_type": row.get("report_type"),
        "series": row.get("series"),
        "market_code": row.get("market_code"),
        "market_name": row.get("market_name"),
        "version_sha256": row.get("version_sha256"),
        "raw_row_sha256": row.get("raw_row_sha256"),
        "source_file": row.get("source_file"),
        "source_sha256": row.get("source_sha256"),
        "source_url": row.get("source_url"),
        "source_row": row.get("source_row"),
        "pre_source_file": row.get("pre_source_file"),
        "pre_source_sha256": row.get("pre_source_sha256"),
        "release_evidence_file": row.get("release_evidence_file"),
        "release_evidence_sha256": row.get("release_evidence_sha256"),
        "correction_evidence_file": row.get("correction_evidence_file"),
        "correction_evidence_sha256": row.get("correction_evidence_sha256"),
        "correction_receipt_file": row.get("correction_receipt_file"),
        "correction_receipt_sha256": row.get("correction_receipt_sha256"),
        "official_weekly_or_wayback_proofs": proofs,
        "live_receipt": {k: v for k, v in (live_meta or {}).items() if not k.startswith("_")},
        "timing": timing,
        "source_observation": {k: v for k, v in row.items() if not k.startswith("_")},
        "values": {k: row.get(k) for k in ("contract_units", "open_interest", "categories", "pre_value_mismatches") if k in row},
    }


def _load_live(root: Path, feed_id: str, expected_head_sha256: str | None = None) -> tuple[list[dict], dict]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from fx.data.cot_live import _load_head
    feed = root / "live" / feed_id
    if not feed.is_dir() or feed.is_symlink():
        raise ValueError(f"live feed absent: {feed_id}")
    active_head = read_json(feed / "HEAD.json")
    head, head_raw, head_sha = _load_head(feed, active_head.get("base_manifest_sha256"),
                                          expected_head_sha256)
    records = []
    for ref in head.get("releases", []):
        rel = ref.get("manifest")
        if not isinstance(rel, str) or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError("unsafe live manifest path")
        manifest_path = feed / rel
        raw = manifest_path.read_bytes()
        if sha(raw) != ref.get("manifest_sha256"):
            raise ValueError("live release manifest SHA mismatch")
        release = json.loads(raw)
        receipt_rel = str(Path(rel).parent / "receipt.json")
        receipt_path = feed / receipt_rel
        receipt_raw = receipt_path.read_bytes()
        receipt_sha = sha(receipt_raw)
        if receipt_sha != ref.get("receipt_sha256") or receipt_sha != release.get("receipt_sha256"):
            raise ValueError("live receipt SHA mismatch")
        receipt = json.loads(receipt_raw)
        received_at = receipt.get("retrieved_at_utc") or release.get("retrieved_at_utc")
        if not received_at:
            raise ValueError("live release has no trusted receipt time")
        receipt_day = receipt.get("report_date") or receipt.get("report_date_in_request")
        if receipt_day is not None and receipt_day != release.get("report_date"):
            raise ValueError("live receipt report date mismatch")
        meta = {"sequence": ref.get("sequence"), "manifest_sha256": ref.get("manifest_sha256"),
                "receipt_sha256": receipt_sha, "retrieved_at_utc": received_at,
                "official_public_bound_utc": release.get("official_public_bound_utc"),
                "correction_evidence": release.get("correction_evidence"),
                "parent_head_sha256": ref.get("parent_head_sha256")}
        for row in release.get("observations", []):
            row = dict(row)
            row["release_precision"] = "official_cftc_receipt_time"
            row["updated_local_date"] = release.get("updated_local_date")
            row["available_after_utc"] = received_at
            row["release_evidence_sha256"] = receipt_sha
            row["release_evidence_file"] = receipt_rel
            records.append((ref.get("sequence"), ref.get("manifest_sha256"), row, meta))
    return records, {"feed_id": feed_id, "head_sha256": head_sha, "_feed_root": str(feed),
                     "base_manifest_sha256": head.get("base_manifest_sha256"),
                     "sequence": head.get("sequence"), "release_count": len(head.get("releases", []))}


def _annual_summary(serialized: list[dict]) -> dict:
    output = {}
    rows_by_layer = defaultdict(list)
    for row in serialized:
        rows_by_layer[row["layer"]].append(row)
    for layer, rows in rows_by_layer.items():
        per_year = defaultdict(lambda: {"report_dates": set(), "rows": 0, "precision_rows": Counter(),
                                         "report_series_rows": Counter(), "unknown_rows": 0,
                                         "version_groups": set()})
        for row in rows:
            year = (row.get("report_date") or "")[:4]
            slot = per_year[year]
            slot["report_dates"].add(row.get("report_date"))
            slot["rows"] += 1
            slot["precision_rows"][row["timing"].get("release_precision") or "unknown"] += 1
            slot["report_series_rows"][f"{row.get('report_type')}:{row.get('series')}"] += 1
            if not row["timing"].get("effective_gate_utc"):
                slot["unknown_rows"] += 1
            slot["version_groups"].add((row.get("report_type"), row.get("series"),
                                        row.get("market_code"), row.get("report_date")))
        output[layer] = {year: {"unique_report_dates": len(slot["report_dates"]),
                                 "row_versions": slot["rows"],
                                 "unique_market_series_report_keys": len(slot["version_groups"]),
                                 "unknown_rows": slot["unknown_rows"],
                                 "precision_rows": dict(sorted(slot["precision_rows"].items())),
                                 "report_series_rows": dict(sorted(slot["report_series_rows"].items()))}
                         for year, slot in sorted(per_year.items()) if year}
    return output


def _compare_overlap(left: list[dict], right: list[dict], left_name: str,
                     right_name: str) -> dict:
    def key(row):
        return (row.get("report_date"), row.get("report_type"), row.get("series"), row.get("market_code"))
    left_map = {key(row): row for row in left}
    right_map = {key(row): row for row in right}
    overlap = sorted(set(left_map) & set(right_map))
    same_values = []
    same_version = []
    differences = []
    for identity in overlap:
        a, b = left_map[identity], right_map[identity]
        values_equal = all(a.get(field) == b.get(field)
                           for field in ("open_interest", "categories"))
        version_equal = a.get("version_sha256") == b.get("version_sha256")
        if values_equal:
            same_values.append(identity)
        else:
            differences.append({"identity": identity,
                                "left_version_sha256": a.get("version_sha256"),
                                "right_version_sha256": b.get("version_sha256"),
                                "left_values_sha256": sha(canonical_json({"open_interest": a.get("open_interest"), "categories": a.get("categories")})),
                                "right_values_sha256": sha(canonical_json({"open_interest": b.get("open_interest"), "categories": b.get("categories")})),
                                "left_correction_evidence_sha256": a.get("correction_evidence_sha256"),
                                "right_correction_evidence_sha256": b.get("correction_evidence_sha256")})
        if version_equal:
            same_version.append(identity)
    return {"left_layer": left_name, "right_layer": right_name,
            "left_row_count": len(left), "right_row_count": len(right),
            "overlap_key_count": len(overlap), "same_numeric_values_count": len(same_values),
            "same_version_sha256_count": len(same_version),
            "different_values_count": len(differences),
            "different_values_sample": differences[:100],
            "identity_fields": ["report_date", "report_type", "series", "market_code"],
            "numeric_fields_compared": ["open_interest", "categories"],
            "pass": not differences}


def _weekly_coverage(rows: list[dict]) -> dict:
    by_date = defaultdict(list)
    for row in rows:
        by_date[row.get("report_date")].append(row)
    years = defaultdict(lambda: {"report_dates": 0, "fully_time_bounded_dates": 0,
                                  "partially_time_bounded_dates": 0, "no_time_bounded_rows_dates": 0,
                                  "time_bounded_rows": 0, "row_versions": 0,
                                  "blocked_rows": 0, "unknown_report_dates": []})
    for report_date, day_rows in by_date.items():
        if not report_date:
            continue
        slot = years[report_date[:4]]
        known = sum(bool(row.get("timing", {}).get("effective_gate_utc")) for row in day_rows)
        slot["report_dates"] += 1
        slot["row_versions"] += len(day_rows)
        slot["time_bounded_rows"] += known
        slot["blocked_rows"] += len(day_rows) - known
        if known == len(day_rows):
            slot["fully_time_bounded_dates"] += 1
        elif known:
            slot["partially_time_bounded_dates"] += 1
            slot["unknown_report_dates"].append(report_date)
        else:
            slot["no_time_bounded_rows_dates"] += 1
            slot["unknown_report_dates"].append(report_date)
    return {year: {**value, "unknown_report_dates": sorted(value["unknown_report_dates"])}
            for year, value in sorted(years.items())}


def _temporal_probe(root: Path, digest: str) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from fx.data.cot import CotStore
    store = CotStore.from_manifest_sha(root, digest, verify_sources=False,
                                       release_time_policy=POLICY)
    probes = []
    cases = [
        ("winter_friday_footer", "2023-01-06", "2023-01-08T22:00:00Z"),
        ("summer_friday_footer", "2023-06-09", "2023-06-11T21:00:00Z"),
        ("weekday_delayed_footer", "2023-06-14", "2023-06-15T21:00:00Z"),
        ("dst_before_shift", "2023-03-10", "2023-03-12T21:00:00Z"),
        ("dst_after_shift", "2023-03-17", "2023-03-19T21:00:00Z"),
        ("year_boundary_footer", "2022-12-30", "2023-01-01T22:00:00Z"),
    ]
    for name, local_day, expected in cases:
        actual = iso(store._next_ny_session_open(local_day))
        probes.append({"case": name, "local_date": local_day,
                       "expected_utc": expected, "actual_utc": actual,
                       "pass": parse_utc(actual) == parse_utc(expected)})
    synthetic = {
        "schema": "fx-cot-snapshot-v1",
        "source_files": {},
        "report_dates": {"legacy:futures_only": ["2023-01-03", "2023-01-10"]},
        "requirements": {},
        "observations": [
            {"report_date": "2023-01-03", "report_type": "legacy", "series": "futures_only",
             "market_code": "099741", "market_name": "Synthetic EUR", "categories": {"noncommercial": {"long": 10, "short": 4}},
             "release_precision": "official_footer_date", "release_updated_local_date": "2023-01-06",
             "available_after_utc": "2023-01-08T22:00:00Z",
             "version_sha256": "v1"},
            {"report_date": "2023-01-03", "report_type": "legacy", "series": "futures_only",
             "market_code": "099741", "market_name": "Synthetic EUR", "categories": {"noncommercial": {"long": 12, "short": 3}},
             "release_precision": "wayback_capture_upper_bound", "release_updated_local_date": "2023-01-06",
             "available_after_utc": "2023-01-09T00:00:00Z", "version_sha256": "v2"},
            {"report_date": "2023-01-10", "report_type": "legacy", "series": "futures_only",
             "market_code": "099741", "market_name": "Synthetic EUR", "categories": {"noncommercial": {"long": 99, "short": 1}},
             "release_precision": "unknown", "version_sha256": "unknown"},
        ]}
    synthetic_store = CotStore(root, synthetic, verify_sources=False, allow_test_fixture=True,
                               release_time_policy=POLICY)
    revision_cases = [
        ("before_open", "2023-01-08T21:59:59.999999Z", None),
        ("date_gate_inclusive", "2023-01-08T22:00:00Z", "v1"),
        ("capture_boundary_strict", "2023-01-09T00:00:00Z", "v1"),
        ("capture_after_strictly_available", "2023-01-09T00:00:00.000001Z", "v2"),
        ("unknown_future_row_blocked", "2023-02-01T00:00:00Z", "v2"),
    ]
    revision_results = []
    for name, at, expected_version in revision_cases:
        try:
            observation = synthetic_store.as_of("099741", "legacy", "noncommercial", at,
                                                series="futures_only")
            actual_version = observation.version_sha256
        except Exception:
            actual_version = None
        revision_results.append({"case": name, "decision_utc": at,
                                 "expected_version": expected_version,
                                 "actual_version": actual_version,
                                 "pass": expected_version == actual_version})
    exact_cases = [
        {"release_precision": "verified_publication_instant", "available_at_utc": "2023-01-06T20:30:00Z"},
        {"release_precision": "official_footer_date", "release_updated_local_date": "2023-01-06",
         "available_at_utc": "2023-01-06T20:30:00Z"},
    ]
    exact_results = [_row_timing(case) for case in exact_cases]
    exact_checks = [
        {"case": "verified_exact_without_local_date", "pass": exact_results[0]["effective_gate_utc"] == "2023-01-06T20:30:00.000000Z"},
        {"case": "unverified_exact_claim_blocked", "pass": exact_results[1]["effective_gate_utc"] is None},
    ]
    expected_gate = parse_utc("2018-03-11T21:00:00Z")
    comparator = lambda actual: parse_utc(actual) == expected_gate
    gate_controls = [
        {"case": "utc_gate_comparison_format_good_control", "actual": "2018-03-11T21:00:00.000000Z",
         "pass": comparator("2018-03-11T21:00:00.000000Z")},
        {"case": "utc_gate_comparison_format_one_hour_negative_control", "actual": "2018-03-11T22:00:00Z",
         "pass": not comparator("2018-03-11T22:00:00Z")},
    ]
    return {"policy": POLICY, "cases": probes,
            "wayback_revision_boundary_cases": revision_results,
            "raw_precision_negative_controls": exact_checks,
            "native_gate_comparator_controls": gate_controls,
            "pass": all(x["pass"] for x in probes + revision_results + exact_checks + gate_controls)}


def _full_native_probe(root: Path, digest: str, rows: list[dict], *,
                       source_store=None, target_rows: list[dict] | None = None,
                       label: str = "snapshot",
                       oracle_timing: dict | None = None) -> dict:
    """Check each target row's gate against native as_of at boundary +/-1us."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from fx.data.cot import CotStore, CotUnavailable
    store = source_store or CotStore.from_manifest_sha(root, digest, verify_sources=True,
                                                        release_time_policy=POLICY)
    view = getattr(store, "_view", store)
    all_rows = view._observations
    target_rows = target_rows if target_rows is not None else all_rows
    def identity(row):
        return (row.get("market_code"), row.get("report_type"), row.get("series"),
                row.get("report_date"), row.get("version_sha256"),
                row.get("_live_release_receipt_sha256") or row.get("release_evidence_sha256"))
    target_ids = {identity(row) for row in target_rows}
    by_key: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    market_codes_by_timeline: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    history_pick: dict[tuple[str, str, str], str] = {}
    for row in all_rows:
        if row.get("categories") and row.get("report_date"):
            by_key[(row["market_code"], row["report_type"], row["series"],
                    next(iter(row["categories"])))].append(row)
            market_codes_by_timeline[(row["report_type"], row["series"], row["report_date"])].add(row["market_code"])
    for timeline, codes in market_codes_by_timeline.items():
        history_pick[timeline] = sorted(codes)[0]
    # Test every row transition for all qualifying categories would duplicate decisions.
    # One fully populated native category per row is sufficient to assert row selection.
    checks = Counter()
    failures = []
    missing_oracle = [identity(row) for row in target_rows if identity(row) not in (oracle_timing or {})]
    if missing_oracle:
        failures.append({"probe": "raw_oracle_identity_missing", "count": len(missing_oracle),
                         "sample": missing_oracle[:5]})
        checks["failed_raw_oracle_identity_missing"] += len(missing_oracle)
    expected_target_counts = {"base": 16672, "extension": 4800, "warmup": 1664,
                              "live_rows_on_base_timeline": 288,
                              "live_rows_on_extension_timeline": 288}
    if label in expected_target_counts and len(target_rows) != expected_target_counts[label]:
        failures.append({"probe": "target_cardinality", "expected": expected_target_counts[label],
                         "actual": len(target_rows)})
        checks["failed_target_cardinality"] += 1
    for (code, report_type, series, category), key_rows in by_key.items():
        key_rows.sort(key=lambda r: (r["report_date"], r.get("version_sha256", ""),
                                     r.get("_live_release_receipt_sha256", "")))
        transitions: dict[str, list[tuple[datetime, bool, dict]]] = defaultdict(list)
        for row in key_rows:
            timing = (oracle_timing or {}).get(identity(row))
            if not timing or not timing.get("effective_gate_utc"):
                if identity(row) in target_ids:
                    checks["unknown"] += 1
                continue
            gate = parse_utc(timing["effective_gate_utc"])
            inclusive = timing.get("gate_inclusive") is True
            native_gate = row.get("_release_time_gate_utc")
            native_inclusive = row.get("_release_time_inclusive")
            native_status = row.get("_release_time_status")
            native_gate_matches = False
            if isinstance(native_gate, str):
                try:
                    native_gate_matches = parse_utc(native_gate) == gate
                except ValueError:
                    native_gate_matches = False
            if (not native_gate_matches or native_inclusive is not inclusive or
                    native_status != timing.get("release_time_status")):
                if len(failures) < 25:
                    failures.append({"key": [code, report_type, series, category],
                                     "target_report_date": row.get("report_date"),
                                     "target_version_sha256": row.get("version_sha256"),
                                     "probe": "native_gate_vs_raw_oracle",
                                     "expected_gate_utc": iso(gate), "actual_gate_utc": native_gate,
                                     "expected_inclusive": inclusive, "actual_inclusive": native_inclusive,
                                     "expected_status": timing.get("release_time_status"),
                                     "actual_status": native_status})
                checks["failed_native_gate_comparison"] += 1
            else:
                checks["passed_native_gate_comparison"] += 1
            transitions[row["report_date"]].append((gate, inclusive, row))
        all_points = sorted({(gate, report_date, incl, row.get("version_sha256"),
                              row.get("_live_release_receipt_sha256"))
                             for report_date, versions in transitions.items()
                             for gate, incl, row in versions if identity(row) in target_ids})
        # Compare current version as the event arrives, one microsecond before and after.
        for gate, report_date, inclusive, version, live_receipt_sha in all_points:
            row = next(r for g, inc, r in transitions[report_date]
                       if g == gate and inc == inclusive and r.get("version_sha256") == version
                       and r.get("_live_release_receipt_sha256") == live_receipt_sha)
            probes = [(gate - timedelta(microseconds=1), "before", False),
                      (gate, "boundary", inclusive),
                      (gate + timedelta(microseconds=1), "after", True)]
            for decision, probe_label, should_be_visible in probes:
                # expected latest eligible source row for the latest eligible report date
                eligible = []
                for d, versions in transitions.items():
                    choices = [(g, r) for g, inc, r in versions
                               if (g < decision or (g == decision and inc))]
                    if choices:
                        latest = max(choices, key=lambda item: (item[0], item[1].get("version_sha256", "")))[1]
                        eligible.append((d, latest))
                expected = max(eligible, key=lambda item: item[0])[1] if eligible else None
                try:
                    got = store.as_of(code, report_type, category, decision, series=series)
                    got_pair = (got.report_date, got.version_sha256)
                except CotUnavailable:
                    got_pair = None
                expected_pair = ((expected["report_date"], expected.get("version_sha256"))
                                 if expected is not None else None)
                # A row transition that isn't the selected row may be masked by an already
                # available later date; compare native result to complete timeline oracle.
                if got_pair != expected_pair:
                    if len(failures) < 25:
                        failures.append({"key": [code, report_type, series, category],
                                         "target_report_date": report_date,
                                         "target_version_sha256": version,
                                         "probe": probe_label, "decision_utc": iso(decision),
                                         "expected": expected_pair, "actual": got_pair})
                    checks["failed_probes"] += 1
                else:
                    checks[f"passed_{probe_label}"] += 1
                if (probe_label == "after" and code == history_pick.get((report_type, series, report_date))
                        and expected is not None):
                    calendar = view._report_date_index.get(f"{report_type}:{series}", ())
                    suffix_count = max(1, sum(day >= report_date for day in calendar))
                    try:
                        history = store.history(code, report_type, category, decision,
                                                series=series, count=suffix_count)
                        visible = next((item for item in history if item.report_date == report_date), None)
                        actual_history = ((visible.report_date, visible.version_sha256)
                                          if visible is not None else None)
                    except CotUnavailable:
                        actual_history = None
                    expected_history = (report_date, row.get("version_sha256"))
                    if actual_history != expected_history:
                        if len(failures) < 25:
                            failures.append({"key": [code, report_type, series, category],
                                             "target_report_date": report_date,
                                             "target_version_sha256": row.get("version_sha256"),
                                             "probe": "history_specific_week_after",
                                             "decision_utc": iso(decision),
                                             "expected": expected_history, "actual": actual_history})
                        checks["failed_history_specific_week"] += 1
                    else:
                        checks["passed_history_specific_week"] += 1
        unknown_targets = [r for r in key_rows if identity(r) in target_ids and
                           not (oracle_timing or {}).get(identity(r), {}).get("effective_gate_utc")]
        if unknown_targets:
            latest_known = [t for versions in transitions.values() for t in versions]
            decision = (max((gate for gate, _, _ in latest_known), default=datetime(2200, 1, 1, tzinfo=UTC))
                        + timedelta(days=36500))
            calendar = view._report_date_index.get(f"{report_type}:{series}", ())
            try:
                history = store.history(code, report_type, category, decision, series=series,
                                        count=max(1, len(calendar)))
                visible_versions = {item.version_sha256 for item in history}
            except CotUnavailable:
                visible_versions = set()
            leaked = [r.get("version_sha256") for r in unknown_targets
                      if r.get("version_sha256") in visible_versions]
            if leaked:
                checks["failed_unknown_rows_visible_in_history"] += len(leaked)
                if len(failures) < 25:
                    failures.append({"key": [code, report_type, series, category],
                                     "probe": "unknown_rows_absent_from_history",
                                     "leaked_versions": leaked[:5]})
            else:
                checks["passed_unknown_rows_absent_from_history"] += len(unknown_targets)
        # Keep memory bounded: the production reader caches one eligible window
        # per decision instant, while this audit deliberately probes every row.
        view._window_cache.clear()
        view._selection_cache.clear()
    return {"layer": label, "manifest_sha256": digest,
            "row_count": len(rows), "target_row_count": len(target_rows),
            "key_count": len(by_key),
            "target_key_count": len({(r.get("market_code"), r.get("report_type"), r.get("series"),
                                       next(iter(r.get("categories", {})), None)) for r in target_rows}),
            "probe_counts": dict(sorted(checks.items())),
            "raw_oracle_identity_matched": len(target_rows) - len(missing_oracle),
            "raw_oracle_identity_missing": len(missing_oracle),
            "failures_sample": failures[:25], "pass": not failures}


def build(root: Path, out_dir: Path, *, native_probe: bool = True,
          live_head_sha256: str | None = None) -> dict:
    root = root.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    layer_rows: dict[str, list[dict]] = {}
    manifest_shas = {"base": BASE_SHA, "extension": EXT_SHA, "warmup": WARMUP_SHA}
    serialized: list[dict] = []
    layer_specs = [("base", BASE_SHA), ("extension", EXT_SHA), ("warmup", WARMUP_SHA)]
    proof_index_shas = {}
    proof_index_stats = {}
    manifest_evidence_summary = {}
    for layer, digest in layer_specs:
        path = _manifest_path(root, digest)
        manifest = read_json(path)
        proof_maps = _proof_indices(root, manifest)
        proof_index_stats[layer] = _evidence_index_stats(root, manifest)
        build_info = manifest.get("build_info", {})
        manifest_evidence_summary[layer] = {
            "manifest_sha256": digest,
            "source_file_count": len(manifest.get("source_files", {})),
            "archive_row_reconciliation": build_info.get("archive_row_reconciliation"),
            "contract_codes": build_info.get("contract_codes"),
            "coverage_years": build_info.get("coverage_years"),
            "date_only_bound_interpretation": build_info.get("date_only_bound_interpretation"),
            "release_time_semantics": build_info.get("release_time_semantics"),
            "excluded_release_sources": build_info.get("excluded_release_sources"),
            "official_weekly_import_audit": build_info.get("official_weekly_import_audit")}
        proof_index_shas[layer] = {k: v for k, v in manifest.get("source_files", {}).items()
                                   if isinstance(v, dict) and v.get("role") in {
                                       "official_weekly_release_evidence_index", "release_evidence_index"}}
        rows = manifest.get("observations", [])
        layer_rows[layer] = rows
        for row in rows:
            serialized.append(_row_record(layer, digest, row, proof_maps,
                                          timing=_raw_derived_timing(root, manifest, row, proof_maps)))

    live_records, live_meta = _load_live(root, LIVE_FEED, live_head_sha256)
    manifest_shas["live_head_sha256"] = live_meta["head_sha256"]
    layer_rows["live"] = []
    live_observations = []
    for seq, digest, row, receipt in live_records:
        enriched = dict(row)
        enriched["release_precision"] = "official_cftc_receipt_time"
        enriched["updated_local_date"] = row.get("updated_local_date")
        layer_rows["live"].append(enriched)
        live_observations.append(enriched)
        live_info = {**receipt, "release_sequence": seq, "_feed_root": str(root / "live" / LIVE_FEED)}
        rec = _row_record("live", digest, enriched, live_meta=live_info,
                          timing=_raw_derived_timing(root, {"source_files": {}}, enriched, ({}, {}),
                                                     live_receipt=live_info))
        serialized.append(rec)

    # A report date is counted complete only if every captured market/report/series
    # row at that date has a conservative time gate. Overlap prefers the historical
    # extension when it has evidence; live receipt can fill an actually absent/unknown key.
    rows_by_layer = {layer: [row for row in serialized if row["layer"] == layer]
                     for layer in ("base", "extension", "warmup", "live")}
    ext_and_live = { (row.get("report_date"), row.get("report_type"), row.get("series"), row.get("market_code")): row
                     for row in rows_by_layer["extension"] }
    for row in rows_by_layer["live"]:
        identity = (row.get("report_date"), row.get("report_type"), row.get("series"), row.get("market_code"))
        prior = ext_and_live.get(identity)
        if prior is None or (not prior.get("timing", {}).get("effective_gate_utc")
                             and row.get("timing", {}).get("effective_gate_utc")):
            ext_and_live[identity] = row
    temporal_coverage = {layer: _weekly_coverage(rows) for layer, rows in rows_by_layer.items()}
    temporal_coverage["extension_plus_live_deduplicated"] = _weekly_coverage(list(ext_and_live.values()))

    # Preserve every exact source row/position as received from pinned manifests.
    ledger_path = out_dir / "cot-temporal-rows-2026-11-20.jsonl.gz"
    with ledger_path.open("wb") as raw_out:
        with gzip.GzipFile(fileobj=raw_out, mode="wb", filename="", mtime=0, compresslevel=9) as gz:
            for record in sorted(serialized, key=lambda r: (r["layer"], r.get("report_date") or "",
                                                             r.get("report_type") or "", r.get("series") or "",
                                                             r.get("market_code") or "", r.get("version_sha256") or "")):
                gz.write(canonical_json(record) + b"\n")
    ledger_sha = sha(ledger_path.read_bytes())
    annual = _annual_summary(serialized)
    # Consolidated date count deduplicates report_date across products/series/markets.
    report_dates_by_year = defaultdict(set)
    for rows in layer_rows.values():
        for row in rows:
            if row.get("report_date"):
                report_dates_by_year[row["report_date"][:4]].add(row["report_date"])
    selected_period = {y: len(dates) for y, dates in sorted(report_dates_by_year.items())
                       if y and (int(y) <= 2022 or int(y) >= 2023)}
    # Derive all row temporal statuses from the same oracle as the JSONL output.
    temporal_counts = {layer: dict(Counter(r["timing"]["temporal_status"] for r in serialized
                                            if r["layer"] == layer))
                       for layer in ("base", "extension", "warmup", "live")}
    oracle_timing = {}
    for record in serialized:
        key = (record.get("market_code"), record.get("report_type"), record.get("series"),
               record.get("report_date"), record.get("version_sha256"),
               record.get("release_evidence_sha256"))
        oracle_timing[key] = record["timing"]
    market_codes_by_report = defaultdict(set)
    for layer in ("base", "extension", "warmup"):
        manifest = read_json(_manifest_path(root, manifest_shas[layer]))
        for row in manifest.get("observations", []):
            market_codes_by_report[f"{row.get('report_type')}:{row.get('series')}"].add(row.get("market_code"))
    policy_probe = _temporal_probe(root, BASE_SHA)
    native = None
    if native_probe:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from fx.data.cot import CotStore
        from fx.data.cot_live import CotLiveStore
        from fx.data.cot_extension import CotExtensionStore
        base_store = CotStore.from_manifest_sha(root, BASE_SHA, verify_sources=True,
                                                release_time_policy=POLICY)
        ext_store = CotStore.from_manifest_sha(root, EXT_SHA, verify_sources=True,
                                               release_time_policy=POLICY)
        warm_store = CotStore.from_manifest_sha(root, WARMUP_SHA, verify_sources=True,
                                                release_time_policy=POLICY)
        live_root = root / "live" / LIVE_FEED
        live_store = CotLiveStore(base_store, live_root,
                                  index_sha256=live_meta["head_sha256"],
                                  release_time_policy=POLICY)
        extension_live_store = CotExtensionStore(
            base_store, ext_store, live_store=live_store,
            expected_base_manifest_sha256=BASE_SHA,
            expected_extension_manifest_sha256=EXT_SHA,
            expected_live_manifest_sha256=live_meta["head_sha256"],
            release_time_policy=POLICY)
        live_targets = [row for row in live_store._view._observations
                        if row.get("_live_release_receipt_sha256")]
        extension_live_targets = [row for row in extension_live_store._view._observations
                                  if row.get("_live_release_receipt_sha256")]
        native = {
            "base": _full_native_probe(root, BASE_SHA, layer_rows["base"],
                                       source_store=base_store, label="base", oracle_timing=oracle_timing),
            "extension": _full_native_probe(root, EXT_SHA, layer_rows["extension"],
                                            source_store=ext_store, label="extension", oracle_timing=oracle_timing),
            "warmup": _full_native_probe(root, WARMUP_SHA, layer_rows["warmup"],
                                          source_store=warm_store, label="warmup", oracle_timing=oracle_timing),
            "live_against_base": _full_native_probe(root, live_store.composite_manifest_sha256,
                                                    live_targets, source_store=live_store,
                                                    target_rows=live_targets, label="live_rows_on_base_timeline",
                                                    oracle_timing=oracle_timing),
            "live_against_extension": _full_native_probe(
                root, extension_live_store.composite_manifest_sha256,
                extension_live_targets, source_store=extension_live_store,
                target_rows=extension_live_targets, label="live_rows_on_extension_timeline",
                oracle_timing=oracle_timing)}
    summary = {
        "schema": "fx-cot-temporal-evidence-audit-v1",
        "policy": POLICY,
        "created_at": "reproducible_build; see operator execution receipt",
        "input_root": str(root),
        "pinned_inputs": manifest_shas,
        "snapshot_row_counts": {layer: len(rows) for layer, rows in layer_rows.items()},
        "manifest_evidence_summary": manifest_evidence_summary,
        "unique_report_dates_by_year_deduplicated_across_markets_and_series": selected_period,
        "annual_layer_summary": annual,
        "temporal_week_coverage": temporal_coverage,
        "market_rows_per_report_week": {key: {"market_count": len(codes),
                                               "market_codes": sorted(codes)}
                                         for key, codes in sorted(market_codes_by_report.items())},
        "cross_layer_overlap": [
            _compare_overlap(layer_rows["base"], layer_rows["extension"], "base", "extension"),
            _compare_overlap(layer_rows["extension"], live_observations, "extension", "live"),
            _compare_overlap(layer_rows["base"], live_observations, "base", "live")],
        "temporal_status_row_counts": temporal_counts,
        "live_feed": live_meta,
        "release_evidence_index_refs": proof_index_shas,
        "release_evidence_index_audit": proof_index_stats,
        "policy_boundary_probes": policy_probe,
        "native_full_row_probes": native,
        "row_ledger": {"path": ledger_path.name, "sha256": ledger_sha,
                       "compressed_bytes": ledger_path.stat().st_size,
                       "jsonl_records": len(serialized), "canonicalization": "UTF-8 JSON sorted keys, compact separators, one LF per record; gzip mtime=0"},
        "interpretation": {
            "official_footer_date": "date-only; effective conservative bound is first Sunday–Thursday 17:00 America/New_York after footer date; inclusive at that boundary",
            "wayback_capture_upper_bound": "not an exact CFTC publication instant; availability requires both the derived NY session open and strictly later than the verified Memento capture timestamp when they coincide",
            "live_receipt": "availability is strictly later than trusted platform retrieval receipt and cannot precede derived official footer-date bound",
            "unknown": "blocked; no date or scheduled day inferred",
            "static_historical_download_receipt": "not used as historical publication time; current archival retrieval only proves present custody",
            "report_date_year_counts": "unique report dates counted once across report products, series and market rows; row/version counts are separately reported"
        }
    }
    summary_path = out_dir / "cot-temporal-evidence-audit-2026-11-20.json"
    summary_path.write_bytes(canonical_json(summary) + b"\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cot-root", type=Path, required=True,
                        help="read-only COT data root containing snapshots/ and live/")
    parser.add_argument("--out-dir", type=Path, required=True,
                        help="output directory for compressed row ledger and summary")
    parser.add_argument("--probe-only", action="store_true",
                        help="run policy calendar probes only; do not produce row ledger")
    parser.add_argument("--skip-native-probe", action="store_true",
                        help="skip full native as_of row-boundary comparison")
    parser.add_argument("--live-head-sha256", default=None,
                        help="reopen this active HEAD or verified ancestor SHA for reproducible evidence")
    args = parser.parse_args()
    if args.probe_only:
        result = _temporal_probe(args.cot_root.resolve(), BASE_SHA)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["pass"] else 1
    result = build(args.cot_root, args.out_dir, native_probe=not args.skip_native_probe,
                   live_head_sha256=args.live_head_sha256)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    native_ok = (not result["native_full_row_probes"] or all(
        probe["pass"] for probe in result["native_full_row_probes"].values()))
    return 0 if result["policy_boundary_probes"]["pass"] and native_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
