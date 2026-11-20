#!/usr/bin/env python3
"""Build a hash-pinned, reconciled COT snapshot from official archives and evidence."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import html
import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

PRE_REPORT_TYPES = ("legacy", "disaggregated", "tff")

CODES = {"088691", "090741", "092741", "096742", "097741", "099741", "112741", "232741"}
ARCHIVES = {
    "legacy_futures_only": ("legacy", "futures_only", "deacot{year}.zip"),
    "legacy_combined": ("legacy", "combined", "deahistfo{year}.zip"),
    "disaggregated_futures_only": ("disaggregated", "futures_only", "fut_disagg_txt_{year}.zip"),
    "disaggregated_combined": ("disaggregated", "combined", "com_disagg_txt_{year}.zip"),
    "tff_futures_only": ("tff", "futures_only", "fut_fin_txt_{year}.zip"),
    "tff_combined": ("tff", "combined", "com_fin_txt_{year}.zip"),
}
EXACT_PUBLICATION_PRECISIONS = {
    "verified_instant", "official_release_instant", "verified_publication_instant",
}
CURRENT_IMPORTER_PRECISIONS = {
    "wayback_release_index": "wayback_capture_upper_bound",
    "official_weekly_evidence": "official_footer_date",
}
# category -> annual fields (long, short, spread) and PRE API fields.
FIELDS = {
 "legacy": {
  "noncommercial": (("Noncommercial Positions-Long (All)", "Noncommercial Positions-Short (All)", "Noncommercial Positions-Spreading (All)"),
                    ("noncomm_positions_long_all", "noncomm_positions_short_all", "noncomm_postions_spread_all")),
  "commercial": (("Commercial Positions-Long (All)", "Commercial Positions-Short (All)", None),
                 ("comm_positions_long_all", "comm_positions_short_all", None)),
  "nonreportable": (("Nonreportable Positions-Long (All)", "Nonreportable Positions-Short (All)", None),
                    ("nonrept_positions_long_all", "nonrept_positions_short_all", None)),
 },
 "disaggregated": {
  "producer_merchant": (("Prod_Merc_Positions_Long_All", "Prod_Merc_Positions_Short_All", None), ("prod_merc_positions_long", "prod_merc_positions_short", None)),
  "swap_dealer": (("Swap_Positions_Long_All", "Swap__Positions_Short_All", "Swap__Positions_Spread_All"), ("swap_positions_long_all", "swap__positions_short_all", "swap__positions_spread_all")),
  "managed_money": (("M_Money_Positions_Long_All", "M_Money_Positions_Short_All", "M_Money_Positions_Spread_All"), ("m_money_positions_long_all", "m_money_positions_short_all", "m_money_positions_spread")),
  "other_reportable": (("Other_Rept_Positions_Long_All", "Other_Rept_Positions_Short_All", "Other_Rept_Positions_Spread_All"), ("other_rept_positions_long", "other_rept_positions_short", "other_rept_positions_spread")),
  "nonreportable": (("NonRept_Positions_Long_All", "NonRept_Positions_Short_All", None), ("nonrept_positions_long_all", "nonrept_positions_short_all", None)),
 },
 "tff": {
  "dealer": (("Dealer_Positions_Long_All", "Dealer_Positions_Short_All", "Dealer_Positions_Spread_All"), ("dealer_positions_long_all", "dealer_positions_short_all", "dealer_positions_spread_all")),
  "asset_manager": (("Asset_Mgr_Positions_Long_All", "Asset_Mgr_Positions_Short_All", "Asset_Mgr_Positions_Spread_All"), ("asset_mgr_positions_long", "asset_mgr_positions_short", "asset_mgr_positions_spread")),
  "leveraged_money": (("Lev_Money_Positions_Long_All", "Lev_Money_Positions_Short_All", "Lev_Money_Positions_Spread_All"), ("lev_money_positions_long", "lev_money_positions_short", "lev_money_positions_spread")),
  "other_reportable": (("Other_Rept_Positions_Long_All", "Other_Rept_Positions_Short_All", "Other_Rept_Positions_Spread_All"), ("other_rept_positions_long", "other_rept_positions_short", "other_rept_positions_spread")),
  "nonreportable": (("NonRept_Positions_Long_All", "NonRept_Positions_Short_All", None), ("nonrept_positions_long_all", "nonrept_positions_short_all", None)),
 },
}


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def number(value):
    if value is None or str(value).strip() in ("", "."):
        return None
    return int(str(value).strip().replace(",", ""))


def canonical_sha(value) -> str:
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value).astimezone(timezone.utc)


def select_release_candidate(candidates):
    """Prefer verified publication instants over derived date/capture bounds."""
    exact = [candidate for candidate in candidates
             if isinstance(candidate.get("available_at_utc"), str)
             and candidate.get("precision") in EXACT_PUBLICATION_PRECISIONS]
    selected = exact or list(candidates)
    return min(selected, key=lambda candidate: (
        parse_utc(candidate.get("available_at_utc") or candidate["available_after_utc"]),
        candidate.get("evidence_kind", "wayback"))) if selected else None


def validate_importer_precision(candidate: dict, importer: str) -> None:
    """Keep the current date/capture importers from asserting exact publication time."""
    if importer not in CURRENT_IMPORTER_PRECISIONS:
        raise ValueError(f"unknown COT evidence importer: {importer}")
    precision = candidate.get("precision")
    expected = CURRENT_IMPORTER_PRECISIONS[importer]
    if precision in EXACT_PUBLICATION_PRECISIONS:
        raise ValueError(
            f"{importer} cannot establish exact publication precision {precision!r}; "
            "use a separately verified, hash-pinned publication-time source observation"
        )
    if precision != expected:
        raise ValueError(f"{importer} evidence precision must be {expected!r}, got {precision!r}")


def release_time_build_info() -> dict:
    """Versioned semantics for snapshots produced after the policy rollout."""
    return {
        "release_time_policy": "ny_next_session_open_v1",
        "date_only_bound_interpretation": (
            "For compatibility and audit, official_footer_date rows retain the legacy "
            "available_after_utc value at next New York calendar-day midnight. Under "
            "ny_next_session_open_v1 this stored field is not the release-time gate: "
            "the footer date maps to the first Sunday–Thursday 17:00 America/New_York "
            "session open strictly after that local date ends, inclusive unless a "
            "separate strict capture/receipt bound applies."
        ),
        "release_time_semantics": {
            "policy_id": "ny_next_session_open_v1",
            "legacy_available_after_utc": (
                "Retained unchanged as historical compatibility/audit metadata; it is "
                "not interpreted as the new policy's date-only publication time."
            ),
            "official_footer_date": (
                "A verified CFTC page footer supplies a report's local calendar date; "
                "the policy derives the next eligible New York session open."
            ),
            "wayback_capture_upper_bound": (
                "Uses the verified footer date's derived session open and additionally "
                "requires the actual Memento capture time to be strictly earlier than "
                "the strategy decision."
            ),
            "official_cftc_receipt_time": (
                "A receipt is a strict evidence-availability bound, not an exact "
                "publication instant; the verified report date still uses the policy estimate."
            ),
            "exact_publication_instant": {
                "accepted_precisions": sorted(EXACT_PUBLICATION_PRECISIONS),
                "qualification": (
                    "Only an independently verified, hash-pinned source observation "
                    "whose timestamp means actual publication may use an exact precision. "
                    "A dated footer, archive capture, receipt, or PRE write timestamp does not qualify."
                ),
                "current_builder_inputs": (
                    "The current official-weekly and Wayback importers emit date/capture "
                    "precision only; neither can assert an exact publication instant."
                ),
            },
            "pre_created_at_updated_at": (
                "PRE record write timestamps are retained for audit only and never used "
                "as public availability or publication-time evidence."
            ),
            "eligible_precisions": [
                "official_footer_date", "wayback_capture_upper_bound",
                "official_cftc_receipt_time", *sorted(EXACT_PUBLICATION_PRECISIONS),
            ],
        },
    }


def versioned_evidence_path(prefix: str, sha256: str, relative: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("evidence source SHA-256 is malformed")
    return f"{prefix}/{sha256[:16]}/{Path(relative).as_posix()}"


def materialize_sources(root: Path, sources: dict[str, dict], source_paths: dict[str, Path]) -> None:
    """Copy every pinned source into the bundle, refusing changed existing bytes."""
    for rel, entry in sources.items():
        source_path = source_paths.get(rel)
        if source_path is None:
            raise ValueError(f"no materialization source registered for {rel}")
        raw_sha = entry["sha256"]
        target = (root / rel).resolve()
        if target != root.resolve() and root.resolve() not in target.parents:
            raise ValueError(f"source target escaped bundle root: {rel}")
        if source_path.resolve() == target:
            raw = target.read_bytes()
            if digest(raw) != raw_sha:
                raise ValueError(f"pinned source changed in place: {rel}")
            continue
        if target.exists():
            if digest(target.read_bytes()) != raw_sha:
                raise ValueError(f"existing pinned source differs; use a new versioned path: {rel}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as out, source_path.open("rb") as inp:
                shutil.copyfileobj(inp, out, length=1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
            tmp = Path(tmp_name)
            if digest(tmp.read_bytes()) != raw_sha:
                raise ValueError(f"source changed while copying: {source_path}")
            try:
                os.link(tmp, target)
            except FileExistsError:
                if digest(target.read_bytes()) != raw_sha:
                    raise ValueError(f"concurrent source install differs: {rel}")
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)


def add_methodology_sources(root: Path, directory: Path | None, sources: dict[str, dict],
                            source_paths: dict[str, Path]) -> dict:
    if directory is None:
        return {}
    directory = directory.resolve()
    result = {}
    for label, quote in (("historical_release_dates",
                          "There is not a list of historical release dates; the only available release dates are for the 13 months of reports that are published on the Commission’s website."),
                         ("historical_corrections",
                          "No, historical data is not updated once published.")):
        stem = "faq"
        html_path, receipt_path = directory / f"{stem}.htm", directory / f"{stem}.json"
        raw, receipt_raw = html_path.read_bytes(), receipt_path.read_bytes()
        receipt = json.loads(receipt_raw)
        actual_sha = digest(raw)
        if receipt.get("sha256") != actual_sha:
            raise ValueError(f"official CFTC methodology source SHA mismatch: {html_path}")
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw.decode("utf-8", errors="replace"))))
        if quote not in text:
            raise ValueError(f"expected official CFTC FAQ statement not found in {html_path}: {label}")
        for suffix, path, payload, role in ((".htm", html_path, raw, "official_cftc_methodology_page"),
                                             (".json", receipt_path, receipt_raw, "official_cftc_methodology_receipt")):
            rel = versioned_evidence_path("release-evidence/official-methodology", digest(payload),
                                          f"{stem}{suffix}")
            sources[rel] = {"sha256": digest(payload), "size_bytes": len(payload), "role": role,
                            "url": receipt.get("source_url")}
            source_paths[rel] = path
        result[label] = {"quote": quote, "source_url": receipt["source_url"],
                         "html_sha256": actual_sha, "receipt_sha256": digest(receipt_raw)}
    # The correction index is preserved too, but it does not supply the cited FAQ
    # statements and is not used as a substitute for per-row revision evidence.
    stem = "corrections"
    html_path, receipt_path = directory / f"{stem}.htm", directory / f"{stem}.json"
    raw, receipt_raw = html_path.read_bytes(), receipt_path.read_bytes()
    receipt = json.loads(receipt_raw)
    if receipt.get("sha256") != digest(raw):
        raise ValueError(f"official CFTC corrections page SHA mismatch: {html_path}")
    for suffix, path, payload, role in ((".htm", html_path, raw, "official_cftc_corrections_page"),
                                         (".json", receipt_path, receipt_raw, "official_cftc_corrections_receipt")):
        rel = versioned_evidence_path("release-evidence/official-methodology", digest(payload),
                                      f"{stem}{suffix}")
        sources[rel] = {"sha256": digest(payload), "size_bytes": len(payload), "role": role,
                        "url": receipt.get("source_url")}
        source_paths[rel] = path
    result["corrections_index"] = {"source_url": receipt["source_url"],
                                   "html_sha256": digest(raw), "receipt_sha256": digest(receipt_raw),
                                   "usage": "retained for per-report-date correction review; no blanket timestamp inferred"}
    return result


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def get_archive_rows(path: Path, report_type: str, series: str, market_codes=CODES):
    file_sha = digest(path.read_bytes())
    with zipfile.ZipFile(path) as zf:
        members = [n for n in zf.namelist() if n.lower().endswith((".txt", ".csv"))]
        if len(members) != 1:
            raise ValueError(f"expected one CFTC table in {path}")
        member = members[0]
        raw = zf.read(member)
    text = raw.decode("utf-8-sig", errors="strict")
    physical = text.splitlines(keepends=True)
    output = []
    global_dates = set()
    for row_number, row in enumerate(csv.DictReader(io.StringIO(text)), start=2):
        global_date = row.get("As of Date in Form YYYY-MM-DD", row.get("Report_Date_as_YYYY-MM-DD", "")).strip()
        if global_date:
            global_dates.add(global_date)
        code = row.get("CFTC Contract Market Code", row.get("CFTC_Contract_Market_Code", "")).strip()
        if code not in market_codes:
            continue
        report_date = row.get("As of Date in Form YYYY-MM-DD", row.get("Report_Date_as_YYYY-MM-DD", "")).strip()
        if not report_date:
            continue
        line = physical[row_number - 1].encode("utf-8") if row_number - 1 < len(physical) else b""
        output.append({"row": row, "raw_row_sha256": digest(line), "source_row": f"{member}:{row_number}",
                       "report_date": report_date, "market_code": code, "source_sha256": file_sha})
    return output, file_sha, member, global_dates


def pre_index(pre_root: Path):
    index, files = {}, {}
    for report_type in PRE_REPORT_TYPES:
        path = pre_root / f"pre-{report_type}-000000.json"
        raw = path.read_bytes()
        files[path.name] = {"sha256": digest(raw), "size_bytes": len(raw), "role": "raw_cftc_pre_capture"}
        for row in json.loads(raw):
            try:
                code = str(row["cftc_contract_market_code"])
                report_date = row["report_date_as_yyyy_mm_dd"][:10]
                series = "combined" if str(row["futonly_or_combined"]).lower().startswith("combined") else "futures_only"
                report_type = report_type
                key = (report_type, code, series, report_date)
                index[key] = row
            except (KeyError, TypeError):
                continue
    return index, files


def normalized_category_values(report_type, archive_row):
    categories = {}
    for category, (annual_fields, _) in FIELDS[report_type].items():
        categories[category] = {"long": number(archive_row.get(annual_fields[0])),
                                "short": number(archive_row.get(annual_fields[1])),
                                "spread": number(archive_row.get(annual_fields[2])) if annual_fields[2] else None}
    return categories


def reconcile_pre(report_type, archive_row, pre_row):
    if pre_row is None:
        return None
    mismatches = []
    for category, (annual_fields, pre_fields) in FIELDS[report_type].items():
        for name, archive_field, pre_field in zip(("long", "short", "spread"), annual_fields, pre_fields):
            if not archive_field:
                continue
            if number(archive_row.get(archive_field)) != number(pre_row.get(pre_field)):
                mismatches.append(f"{category}.{name}")
    if number(archive_row.get("Open Interest (All)", archive_row.get("Open_Interest_All"))) != number(pre_row.get("open_interest_all")):
        mismatches.append("open_interest")
    return mismatches


def main_build(root: Path, archive_dir: Path, pre_dir: Path, release_path: Path | None,
               requirements_path: Path | None, start_year: int, end_year: int,
               weekly_evidence_path: Path | None = None, weekly_root: Path | None = None,
               methodology_dir: Path | None = None,
               extension_of_base_manifest_sha256: str | None = None):
    if extension_of_base_manifest_sha256 is not None and not re.fullmatch(
            r"[0-9a-f]{64}", extension_of_base_manifest_sha256):
        raise ValueError("extension base manifest SHA-256 is malformed")
    root.mkdir(parents=True, exist_ok=True)
    sources: dict[str, dict] = {}
    source_paths: dict[str, Path] = {}
    archives = read_json(archive_dir / "archive-manifest.json")["archives"]
    archive_metadata = {(item["series"], item["year"]): item for item in archives}
    for item in archives:
        path = archive_dir / item["path"]
        raw = path.read_bytes()
        if digest(raw) != item["sha256"]:
            raise ValueError(f"official archive digest mismatch: {path}")
        sources[f"official-originals/{path.name}"] = {"sha256": item["sha256"], "size_bytes": len(raw), "role": "official_cftc_annual_archive", "url": item["url"]}
        source_paths[f"official-originals/{path.name}"] = path
    pindex, pfiles = pre_index(pre_dir)
    pre_source_prefix = f"pre-{start_year}-{str(end_year)[-2:]}"
    for name, entry in pfiles.items():
        sources[f"{pre_source_prefix}/{name}"] = entry
        source_paths[f"{pre_source_prefix}/{name}"] = pre_dir / name
    release_candidates: dict[tuple[str, str, str, str], list[dict]] = {}
    weekly_import_audit = {"rejected": [], "revision_conflicts": []}
    if release_path:
        invalid_release_sha: set[str] = set()
        release_source_issues = []
        release_obj = read_json(release_path)
        rel_sha = digest(release_path.read_bytes())
        release_rel = f"release-evidence/indexes/wayback-{rel_sha}.json"
        sources[release_rel] = {"sha256": rel_sha, "size_bytes": release_path.stat().st_size, "role": "release_evidence_index"}
        source_paths[release_rel] = release_path
        for item in release_obj.get("availability", []):
            validate_importer_precision(item, "wayback_release_index")
            key = (item["report_type"], item["market_code"], item["series"], item["report_date"])
            release_candidates.setdefault(key, []).append(item)
        # Keep each WARC capture, receipt, and direct report copy as individually pinned source evidence.
        wayback_refs = {}
        for capture in release_obj.get("captures", []):
            capture_bad = False
            for name_key, sha_key, role in (("html", "html_sha256", "cftc_wayback_report_copy"),
                                             ("receipt", "receipt_sha256", "wayback_capture_receipt")):
                name = capture[name_key]
                candidates = list(release_path.parent.rglob(name))
                matched = next(((path, path.read_bytes()) for path in candidates
                                if digest(path.read_bytes()) == capture[sha_key]), None)
                if matched is None:
                    capture_bad = True
                    release_source_issues.append({"name": name, "expected_sha256": capture[sha_key],
                                                  "reason": "missing or digest-mismatched Wayback source; bound excluded"})
                    continue
                path, raw = matched
                rel = versioned_evidence_path(
                    f"release-evidence/wayback/{capture.get('capture_group', 'unknown')}",
                    capture[sha_key], name)
                sources[rel] = {"sha256": capture[sha_key], "size_bytes": len(raw), "role": role}
                source_paths[rel] = path
                wayback_refs[(capture.get("capture_group", "unknown"), name, capture[sha_key])] = rel
            if capture_bad:
                invalid_release_sha.add(capture.get("html_sha256"))
        for candidates in release_candidates.values():
            for candidate in candidates:
                group = candidate.get("capture_group", "unknown")
                candidate["evidence_path"] = wayback_refs.get((group, candidate.get("evidence_file"),
                                                                candidate.get("evidence_sha256")))
                candidate["receipt_path"] = wayback_refs.get((group, candidate.get("receipt_file"),
                                                               candidate.get("receipt_sha256")))
        release_candidates = {key: [item for item in items
                                    if item.get("evidence_sha256") not in invalid_release_sha]
                              for key, items in release_candidates.items()}
        release_candidates = {key: items for key, items in release_candidates.items() if items}
    else:
        release_source_issues = []
    if weekly_evidence_path:
        if weekly_root is None:
            raise ValueError("--weekly-root is required with --weekly-evidence")
        weekly_root = weekly_root.resolve()
        weekly_obj = read_json(weekly_evidence_path)
        for item in weekly_obj.get("availability", []):
            validate_importer_precision(item, "official_weekly_evidence")
        weekly_import_audit = {"rejected": weekly_obj.get("rejected", []),
                               "revision_conflicts": weekly_obj.get("revision_conflicts", [])}
        official_indexes = [item for item in weekly_obj.get("index_sources", [])
                            if item.get("role") == "official_historical_index"
                            and isinstance(item.get("observed_through_report_date"), str)
                            and isinstance(item.get("retrieved_at_utc"), str)]
        if official_indexes:
            official_indexes.sort(key=lambda item: (item["retrieved_at_utc"], item["sha256"]))
            index = official_indexes[-1]
            coverage_watermark = {"source": "official_cftc_historical_viewable_index",
                                  "index_sha256": index["sha256"],
                                  "index_receipt_sha256": index["receipt_sha256"],
                                  "source_url": index.get("source_url"),
                                  "retrieved_at_utc": index["retrieved_at_utc"],
                                  "observed_through_report_date": index["observed_through_report_date"]}
        else:
            coverage_watermark = None
        weekly_raw = weekly_evidence_path.read_bytes()
        weekly_index_rel = versioned_evidence_path("release-evidence/indexes", digest(weekly_raw),
                                                   "official-weekly-evidence.json")
        sources[weekly_index_rel] = {"sha256": digest(weekly_raw), "size_bytes": len(weekly_raw),
                                     "role": "official_weekly_release_evidence_index"}
        source_paths[weekly_index_rel] = weekly_evidence_path
        for index_source in weekly_obj.get("index_sources", []):
            for field, sha_field, role in (("file", "sha256", index_source.get("role", "official_index")),
                                           ("receipt_file", "receipt_sha256", "official_index_receipt")):
                rel_input = Path(index_source[field])
                if rel_input.is_absolute() or ".." in rel_input.parts:
                    raise ValueError(f"unsafe official index evidence path: {rel_input}")
                file_path = (weekly_root / rel_input).resolve()
                if weekly_root not in file_path.parents:
                    raise ValueError(f"official index evidence escaped input root: {rel_input}")
                raw = file_path.read_bytes()
                expected_sha = index_source[sha_field]
                if digest(raw) != expected_sha:
                    raise ValueError(f"official index evidence digest mismatch: {file_path}")
                src_rel = versioned_evidence_path("release-evidence/official-indexes", expected_sha,
                                                  rel_input.as_posix())
                sources[src_rel] = {"sha256": expected_sha, "size_bytes": len(raw), "role": role}
                source_paths[src_rel] = file_path
        # Pin every imported weekly report and receipt, including duplicate proofs that
        # were not selected. This makes re-running and auditing the import reproducible.
        for proof in weekly_obj.get("proofs", []):
            for field, sha_field, role in (("evidence_file", "evidence_sha256", "official_weekly_report"),
                                           ("receipt_file", "receipt_sha256", "official_weekly_receipt"),
                                           ("weekly_index_file", "weekly_index_sha256", "official_weekly_index"),
                                           ("weekly_index_receipt_file", "weekly_index_receipt_sha256", "official_weekly_index_receipt"),
                                           ("historical_index_file", "historical_index_sha256", "official_historical_index"),
                                           ("historical_index_receipt_file", "historical_index_receipt_sha256", "official_historical_index_receipt")):
                if field not in proof or sha_field not in proof:
                    continue
                rel_input = Path(proof[field])
                if rel_input.is_absolute() or ".." in rel_input.parts:
                    raise ValueError(f"unsafe official weekly evidence path: {rel_input}")
                file_path = (weekly_root / rel_input).resolve()
                if weekly_root not in file_path.parents:
                    raise ValueError(f"official weekly evidence escaped input root: {rel_input}")
                raw = file_path.read_bytes()
                expected_sha = proof[sha_field]
                if digest(raw) != expected_sha:
                    raise ValueError(f"official weekly evidence digest mismatch: {file_path}")
                src_rel = versioned_evidence_path("release-evidence/official-weekly", expected_sha,
                                                  rel_input.as_posix())
                sources[src_rel] = {"sha256": expected_sha, "size_bytes": len(raw), "role": role}
                source_paths[src_rel] = file_path
        for item in weekly_obj.get("availability", []):
            key = (item["report_type"], item["market_code"], item["series"], item["report_date"])
            item = dict(item)
            item["evidence_kind"] = "official_weekly"
            for field, sha_field, out_field in (("evidence_file", "evidence_sha256", "evidence_path"),
                                                 ("receipt_file", "receipt_sha256", "receipt_path")):
                rel_input = Path(item[field])
                if rel_input.is_absolute() or ".." in rel_input.parts:
                    raise ValueError(f"unsafe selected weekly evidence path: {rel_input}")
                selected_path = (weekly_root / rel_input).resolve()
                if weekly_root not in selected_path.parents:
                    raise ValueError(f"selected weekly evidence escaped input root: {rel_input}")
                selected_raw = selected_path.read_bytes()
                if digest(selected_raw) != item[sha_field]:
                    raise ValueError(f"selected official weekly evidence digest mismatch: {selected_path}")
                item[out_field] = versioned_evidence_path("release-evidence/official-weekly",
                                                          item[sha_field], rel_input.as_posix())
                source_paths[item[out_field]] = selected_path
            release_candidates.setdefault(key, []).append(item)
        # Preserve rejected official pages and receipts as well. They explain gaps,
        # delayed posts, misindexed dates, and revision disagreements in this build.
        for rejected in weekly_obj.get("rejected", []):
            rel_input = Path(rejected["file"])
            if rel_input.is_absolute() or ".." in rel_input.parts:
                raise ValueError(f"unsafe rejected weekly evidence path: {rel_input}")
            file_path = (weekly_root / rel_input).resolve()
            if weekly_root not in file_path.parents:
                raise ValueError(f"rejected weekly evidence escaped input root: {rel_input}")
            for path in (file_path, file_path.with_suffix(".json")):
                if not path.exists():
                    continue
                raw = path.read_bytes()
                rel = versioned_evidence_path("release-evidence/official-weekly", digest(raw),
                                              path.relative_to(weekly_root).as_posix())
                sources[rel] = {"sha256": digest(raw), "size_bytes": len(raw),
                                "role": "rejected_official_weekly_report" if path == file_path else "rejected_official_weekly_receipt"}
                source_paths[rel] = path
    requirements = read_json(requirements_path) if requirements_path else {}
    requirements = requirements.get("requirements", requirements) if isinstance(requirements, dict) else {}
    methodology_evidence = add_methodology_sources(root, methodology_dir, sources, source_paths)
    rows, audit = [], []
    global_calendar: dict[str, set[str]] = {}
    counts = {"archive_rows": 0, "pre_matched": 0, "pre_value_mismatch": 0, "release_verified": 0,
              "release_precision_counts": {}}
    coverage = {}
    for archive in archives:
        if not (start_year <= archive["year"] <= end_year):
            continue
        report_type, series, pattern = ARCHIVES[archive["series"]]
        path = archive_dir / pattern.format(year=archive["year"])
        parsed, archive_sha, member, dates = get_archive_rows(path, report_type, series)
        global_calendar.setdefault(f"{report_type}:{series}", set()).update(dates)
        for item in parsed:
            counts["archive_rows"] += 1
            row, code, report_date = item["row"], item["market_code"], item["report_date"]
            key = (report_type, code, series, report_date)
            source_meta = archive_metadata[(archive["series"], archive["year"])]
            pre_row = pindex.get(key)
            mismatch = reconcile_pre(report_type, row, pre_row)
            if pre_row is not None:
                counts["pre_matched"] += 1
                if mismatch:
                    counts["pre_value_mismatch"] += 1
            # Select the earliest conservative bound among independently value-checked
            # direct official pages and archived official copies. Never substitute a
            # PRE backfill timestamp for a missing historical publication bound.
            candidates = release_candidates.get(key, [])
            value_candidates = []
            expected_values = {"open_interest": number(row.get("Open Interest (All)", row.get("Open_Interest_All"))),
                               "categories": normalized_category_values(report_type, row)}
            for candidate in candidates:
                values = candidate.get("verified_values")
                if values is not None and values != expected_values:
                    continue
                bound = candidate.get("available_at_utc") or candidate.get("available_after_utc")
                if bound:
                    value_candidates.append(candidate)
            # If a genuinely verified publication instant exists for this exact
            # version, retain it. A prior NY-midnight/date bound or archive capture
            # must not outrank and relabel that instant as the publication time.
            release = select_release_candidate(value_candidates)
            pre_creation = pre_row.get(":created_at") if pre_row else None
            pre_update = pre_row.get(":updated_at") if pre_row else None
            availability_candidates = []
            if release:
                release_bound = release.get("available_at_utc") or release.get("available_after_utc")
                availability_candidates.append((release_bound, release.get("precision", "unknown"), release))
            if availability_candidates:
                # PRE :created_at/:updated_at are internal PRE write timestamps, not
                # proof of when the row became public or an official release instant.
                # Only a row-value-verified official page or WARC copy can grant as-of.
                selected_bound, precision, selected_evidence = min(availability_candidates,
                                                                    key=lambda item: parse_utc(item[0]))
                avail_at = selected_evidence.get("available_at_utc")
                avail_after = selected_evidence.get("available_after_utc")
                release_source_sha = selected_evidence.get("evidence_sha256")
                release_evidence_file = selected_evidence.get("evidence_path")
                release_source_url = selected_evidence.get("source_url", source_meta["url"])
                counts["release_verified"] += 1
                counts["release_precision_counts"][precision] = counts["release_precision_counts"].get(precision, 0) + 1
            else:
                avail_at = avail_after = release_source_sha = None
                release_evidence_file = None
                release_source_url = source_meta["url"]
                precision = "unknown"
            categories = normalized_category_values(report_type, row)
            row_identity = {"report_type": report_type, "market_code": code, "series": series,
                            "report_date": report_date, "categories": categories,
                            "open_interest": number(row.get("Open Interest (All)", row.get("Open_Interest_All")))}
            version_sha = canonical_sha(row_identity)
            manifest_row = {"market_code": code, "report_type": report_type, "series": series,
                            "report_date": report_date,
                            "market_name": row.get("Market and Exchange Names", row.get("Market_and_Exchange_Names", "")).strip(),
                            "categories": categories,
                            "open_interest": row_identity["open_interest"],
                            "available_at_utc": avail_at, "available_after_utc": avail_after,
                            "release_precision": precision, "release_evidence_sha256": release_source_sha,
                            "release_evidence_file": release_evidence_file,
                            "release_updated_local_date": ((release or {}).get("updated_local_date") or
                                                            (release or {}).get("footer_updated_date")),
                            "source_url": release_source_url,
                            "source_file": f"official-originals/{path.name}", "source_sha256": archive_sha,
                            "source_member": member, "source_row": item["source_row"],
                            "raw_row_sha256": item["raw_row_sha256"], "version_sha256": version_sha,
                            "pre_source_sha256": sources.get(f"{pre_source_prefix}/pre-{report_type}-000000.json", {}).get("sha256"),
                            "pre_source_file": f"{pre_source_prefix}/pre-{report_type}-000000.json" if pre_row else None,
                            "pre_write_created_at": pre_creation, "pre_write_updated_at": pre_update,
                            "pre_value_mismatches": mismatch or [],
                            "contract_units": row.get("Contract Units", row.get("Contract_Units"))}
            rows.append(manifest_row)
            year_key = f"{report_type}:{series}:{code}:{report_date[:4]}"
            stat = coverage.setdefault(year_key, {"observations": 0, "release_verified": 0, "pre_matched": 0, "pre_mismatch": 0})
            stat["observations"] += 1
            stat["release_verified"] += avail_at is not None or avail_after is not None
            stat["pre_matched"] += pre_row is not None
            stat["pre_mismatch"] += bool(mismatch)
            if avail_at is not None or avail_after is not None:
                stat.setdefault("release_precision_counts", {})[precision] = (
                    stat.setdefault("release_precision_counts", {}).get(precision, 0) + 1)
            audit.append({"market_code": code, "report_type": report_type, "series": series,
                          "report_date": report_date, "source_file": f"official-originals/{path.name}",
                          "source_row": item["source_row"], "raw_row_sha256": item["raw_row_sha256"],
                          "pre_matched": pre_row is not None, "pre_value_mismatches": mismatch or [],
                          "release_precision": precision, "available_at_utc": avail_at,
                          "available_after_utc": avail_after})
    report_dates = {key: sorted(values) for key, values in global_calendar.items()}
    body = {"schema": "fx-cot-snapshot-v1", "requirements": requirements,
            "report_dates": report_dates, "source_files": sources, "observations": rows,
            "build_info": {"coverage_years": [start_year, end_year], "contract_codes": sorted(CODES),
                           **release_time_build_info(),
                           **({"extension_of_base_manifest_sha256": extension_of_base_manifest_sha256}
                              if extension_of_base_manifest_sha256 else {}),
                           **({"official_coverage_watermark": coverage_watermark}
                              if weekly_evidence_path else {}),
                           "archive_row_reconciliation": counts, "coverage_by_report_code_year": coverage,
                           "excluded_release_sources": release_source_issues,
                           "official_methodology": methodology_evidence,
                           "official_weekly_import_audit": weekly_import_audit}}
    raw = (json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
    snapshot_sha = digest(raw)
    materialize_sources(root, sources, source_paths)
    snapshot_dir = root / "snapshots" / snapshot_sha
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = snapshot_dir / "manifest.json"
    if manifest_path.exists() and manifest_path.read_bytes() != raw:
        raise ValueError("existing snapshot hash directory contains different manifest bytes")
    if not manifest_path.exists():
        fd, tmp_name = tempfile.mkstemp(prefix=".manifest.", dir=snapshot_dir)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(raw); out.flush(); os.fsync(out.fileno())
            os.replace(tmp_name, manifest_path)
        finally:
            if os.path.exists(tmp_name): os.unlink(tmp_name)
    audit_raw = (json.dumps({"schema": "fx-cot-row-audit-v1", "snapshot_sha256": snapshot_sha,
                             "rows": audit}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
    audit_path = snapshot_dir / "row-audit.json"
    audit_path.write_bytes(audit_raw)
    summary = {"snapshot_sha256": snapshot_sha, "manifest": str(manifest_path.relative_to(root)),
               "row_audit": str(audit_path.relative_to(root)), "row_audit_sha256": digest(audit_raw), "rows": len(rows),
               "source_files": len(sources), "archive_row_reconciliation": counts,
               "release_verified": sum(bool(r["available_at_utc"] or r["available_after_utc"]) for r in rows),
               "release_precision_counts": counts["release_precision_counts"],
               "coverage_by_report_code_year": coverage,
               "built_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    summary_path = snapshot_dir / "build-summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True, help="self-contained data root to receive pinned sources and snapshots/")
    parser.add_argument("--archives", type=Path, required=True)
    parser.add_argument("--pre", type=Path, required=True)
    parser.add_argument("--release-evidence", type=Path)
    parser.add_argument("--weekly-evidence", type=Path, help="verified official weekly HTML evidence index")
    parser.add_argument("--weekly-root", type=Path, help="root containing the original weekly HTML/receipts")
    parser.add_argument("--methodology-dir", type=Path, help="directory containing captured CFTC FAQ/corrections HTML and receipts")
    parser.add_argument("--requirements", type=Path)
    parser.add_argument("--start-year", type=int, default=2014)
    parser.add_argument("--end-year", type=int, default=2023)
    parser.add_argument("--extension-of-base-manifest-sha256",
                        help="bind this independent year-range snapshot to a frozen base manifest SHA")
    args = parser.parse_args()
    summary = main_build(args.root, args.archives, args.pre, args.release_evidence,
                         args.requirements, args.start_year, args.end_year,
                         args.weekly_evidence, args.weekly_root, args.methodology_dir,
                         args.extension_of_base_manifest_sha256)
    print(json.dumps({key: value for key, value in summary.items() if key != "coverage_by_report_code_year"},
                     ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
