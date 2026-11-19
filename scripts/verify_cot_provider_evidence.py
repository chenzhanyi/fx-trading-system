#!/usr/bin/env python3
"""Re-read source-bound COT observations against an independently installed cache.

This is a read-only verifier for coordinator/worker evidence. It requires a
reviewed eligibility artifact and registry, opens only the pinned base and
optional extension/warmup manifests, then asks the normal CotAwareStrategy
adapter to repeat the same as-of/history query at the recorded UTC cutoff.
It does not read market prices or execute a trading strategy.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

from fx.data import config
from fx.data.cot import CotStore
from fx.data.cot_context import adapt_strategy
from fx.data.cot_extension import CotExtensionStore
from fx.data.cot_prefix import CotWarmupStore
from fx.inbox import cot_eligibility


_OBS_FIELDS = (
    "market_code", "report_type", "category", "series", "source_url", "source_row",
    "report_date", "available_at_utc", "available_after_utc", "release_precision",
    "version_sha256", "raw_row_sha256", "source_sha256", "source_sha256s",
    "base_manifest_sha256", "extension_manifest_sha256", "warmup_manifest_sha256",
    "live_manifest_sha256", "composite_manifest_sha256", "previous_report_date",
    "previous_version_sha256", "previous_raw_row_sha256", "required_values",
)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _read(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular file: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _items(document: dict, eligibility_override: str | None = None) -> tuple[str, list[dict], str | None]:
    schema = document.get("schema")
    if schema == "fx-cot-key-specific-source-runtime-evidence-v1":
        manifest_sha = document.get("eligibility_manifest_sha256") or eligibility_override
        rows = []
        for item in document.get("items", []):
            rows.append({
                "key": item["key"], "source_fingerprint": item["source_fingerprint"],
                "source_requirement_sha256": item["source_requirement_sha256"],
                "decision_time": item["decision_time"],
                "requirements": item.get("candidate_requirements"),
                "observations": item.get("actual_cot_api_observations"),
                "rows_returned": item.get("history_observations_returned"),
                "query_kind": "history" if len(item.get("actual_cot_api_observations") or []) > 1 else "as_of",
            })
        return manifest_sha, rows, document.get("extension_manifest_sha256")
    if schema == "fx-cot-additional-source-bound-worker-acceptance-v1":
        return (document.get("candidate_manifest_sha256") or eligibility_override,
                [dict(item) for item in document.get("items", [])],
                document.get("extension_manifest_sha256"))
    if schema == "fx-cot-broad-eurusd-second-wave-candidate-v1":
        return (document.get("candidate_manifest_sha256") or eligibility_override,
                [dict(item) for item in document.get("items", [])],
                document.get("extension_manifest_sha256"))
    if schema == "fx-cot-final-source-bound-supplement-v1":
        return (document.get("candidate_manifest_sha256") or eligibility_override,
                [dict(item) for item in document.get("items", [])],
                document.get("extension_manifest_sha256"))
    raise ValueError(f"unsupported evidence schema: {schema!r}")


def _build_binding(key: str, item: dict, manifest: dict, extension_sha: str | None) -> dict:
    entry = (manifest.get("entries") or {}).get(key)
    if not isinstance(entry, dict) or entry.get("status") != "verified":
        raise ValueError(f"pinned eligibility manifest does not authorize {key}")
    if (entry.get("source_fingerprint") != item.get("source_fingerprint")
            or entry.get("source_requirement_sha256") != item.get("source_requirement_sha256")):
        raise ValueError(f"source identity differs from reviewed manifest: {key}")
    requirements = entry.get("requirements")
    item_requirements = item.get("requirements")
    if isinstance(item_requirements, dict):
        item_requirements = [item_requirements]
    if _canonical(requirements) != _canonical(item_requirements):
        raise ValueError(f"requirement contract differs from reviewed manifest: {key}")
    verification = entry.get("verification") or {}
    requirements_sha = _sha(requirements)
    if verification.get("requirements_sha256") != requirements_sha:
        raise ValueError(f"reviewed requirement digest is invalid: {key}")
    binding = {
        "source_key": key,
        "source_fingerprint": item["source_fingerprint"],
        "source_requirement_sha256": item["source_requirement_sha256"],
        "eligibility_manifest_sha256": manifest["manifest_sha256"],
        "cot_data_manifest_sha256": verification.get("cot_data_manifest_sha256"),
        "cot_live_feed_id": cot_eligibility._live_feed_id(verification.get("cot_data_manifest_sha256", "")),
        "requirements": requirements,
        "requirements_sha256": requirements_sha,
    }
    if verification.get("cot_warmup_manifest_sha256"):
        binding["cot_warmup_manifest_sha256"] = verification["cot_warmup_manifest_sha256"]
        binding["cot_warmup_requirement_ids"] = verification.get("cot_warmup_requirement_ids")
    if extension_sha is not None:
        binding["cot_extension_manifest_sha256"] = extension_sha
    if not cot_eligibility.verify_binding(binding, manifest=manifest):
        raise ValueError(f"native eligibility binding validation failed: {key}")
    return binding


class _EvidenceContext:
    position = None

    def __init__(self, decision_time: str):
        stamp = pd.Timestamp(decision_time)
        if stamp.tzinfo is None:
            raise ValueError("decision_time must be UTC-aware")
        self.now = stamp.tz_convert("UTC")


class _EvidenceQuery:
    def __init__(self, requirements: list[dict], query_kind: str, count: int):
        self.COT_REQUIREMENTS = requirements
        self._query_kind = query_kind
        self._count = count

    def on_bar(self, ctx):
        result = None
        for req in self.COT_REQUIREMENTS:
            if self._query_kind == "history":
                result = ctx.cot.history(req["id"], lookback_reports=self._count)
            elif self._query_kind == "as_of":
                result = ctx.cot.as_of(req["id"])
            else:
                raise ValueError("query_kind must be as_of or history")
        return result


def _open_store(cot_root: Path, binding: dict):
    base_sha = binding["cot_data_manifest_sha256"]
    base = CotStore.from_manifest_sha(cot_root, base_sha)
    extension_sha = binding.get("cot_extension_manifest_sha256")
    if extension_sha:
        from fx.strategies.loader import REVIEWED_SHADOW_COT_EXTENSION_SHA256
        if extension_sha != REVIEWED_SHADOW_COT_EXTENSION_SHA256:
            raise ValueError("COT extension SHA is not in the trusted worker code pin")
        extension = CotStore.from_manifest_sha(cot_root, extension_sha)
        store = CotExtensionStore(base, extension,
            expected_base_manifest_sha256=base_sha,
            expected_extension_manifest_sha256=extension_sha)
    else:
        store = base
    warmup_sha = binding.get("cot_warmup_manifest_sha256")
    if warmup_sha:
        def load_prefix(digest: str):
            return CotStore.from_manifest_sha(cot_root, digest)
        store = CotWarmupStore(store, warmup_sha, binding["requirements"], load_prefix)
    return store


def verify_document(document: dict, *, cot_root: Path, registry_path: Path,
                    manifest_path: Path | None = None,
                    eligibility_sha256: str | None = None) -> dict:
    input_sha = _sha(document)
    manifest_sha, items, extension_sha = _items(document, eligibility_sha256)
    if not isinstance(manifest_sha, str) or len(manifest_sha) != 64:
        raise ValueError("evidence must pin its reviewed eligibility manifest SHA")
    manifest = cot_eligibility.load_manifest(
        manifest_path, expected_sha256=manifest_sha, registry_path=registry_path)
    old_config = config.cot_data_dir
    old_env = os.environ.get("FX_COT_DATA_DIR")
    config.cot_data_dir = lambda: cot_root
    os.environ["FX_COT_DATA_DIR"] = str(cot_root)
    results = []
    try:
        for item in items:
            key = item["key"]
            requirements = item.get("requirements")
            if isinstance(requirements, dict):
                requirements = [requirements]
            expected_rows = item.get("observations")
            if not isinstance(requirements, list) or not requirements or not isinstance(expected_rows, list) or not expected_rows:
                raise ValueError(f"evidence lacks requirements/observation rows: {key}")
            count = item.get("rows_returned", len(expected_rows))
            if type(count) is not int or count != len(expected_rows):
                raise ValueError(f"evidence row count is inconsistent: {key}")
            query_kind = item.get("query_kind") or ("history" if count > 1 else "as_of")
            if query_kind == "as_of" and count != 1:
                raise ValueError(f"as_of proof must have exactly one observation: {key}")
            binding = _build_binding(key, item, manifest, extension_sha)
            store = _open_store(cot_root, binding)
            strategy = adapt_strategy(_EvidenceQuery(requirements, query_kind, count), store)
            strategy.on_bar(_EvidenceContext(item["decision_time"]))
            actual_evidence = strategy.evidence()
            if not isinstance(actual_evidence, dict):
                raise ValueError(f"native adapter did not emit evidence: {key}")
            actual_rows = actual_evidence.get("observations") or []
            projected_expected = [{field: row[field] for field in _OBS_FIELDS if field in row}
                                  for row in expected_rows]
            projected_actual = [{field: actual_rows[index][field] for field in expected
                                 if field in actual_rows[index]}
                                for index, expected in enumerate(projected_expected)
                                if index < len(actual_rows)]
            if _canonical(projected_actual) != _canonical(projected_expected):
                raise ValueError(f"home/provider COT rows differ from source proof: {key}")
            if len(actual_rows) != count or actual_evidence.get("decision_count") != 1:
                raise ValueError(f"provider returned a different observation count: {key}")
            if (actual_evidence.get("manifest_sha256") != binding["cot_data_manifest_sha256"]
                    or actual_evidence.get("extension_manifest_sha256") != extension_sha):
                raise ValueError(f"provider used different pinned base/extension identities: {key}")
            results.append({"key": key, "decision_time": item["decision_time"],
                            "query_kind": query_kind, "rows": count,
                            "row_evidence_sha256": _sha(projected_actual),
                            "decision_chain_sha256": actual_evidence["decision_chain_sha256"],
                            "passed": True})
    finally:
        config.cot_data_dir = old_config
        if old_env is None:
            os.environ.pop("FX_COT_DATA_DIR", None)
        else:
            os.environ["FX_COT_DATA_DIR"] = old_env
    return {"schema": "fx-cot-provider-reread-v1", "input_sha256": input_sha,
            "eligibility_manifest_sha256": manifest_sha,
            "base_manifest_sha256": next((entry.get("verification", {}).get("cot_data_manifest_sha256")
                for entry in manifest.get("entries", {}).values()
                if entry.get("status") == "verified"), None),
            "extension_manifest_sha256": extension_sha,
            "items": results, "passed": len(results), "total": len(items)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--cot-root", type=Path, required=True,
                        help="independently installed data/cot root; read-only")
    parser.add_argument("--registry", type=Path, default=Path(__file__).resolve().parents[1] /
                        "config/cot/eligibility-registry.json")
    parser.add_argument("--manifest", type=Path,
                        help="optional immutable eligibility JSON path; SHA must be registry-reviewed")
    parser.add_argument("--eligibility-sha", help="reviewed manifest SHA when the evidence file omits it")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = verify_document(_read(args.evidence), cot_root=args.cot_root.resolve(),
                             registry_path=args.registry.resolve(),
                             manifest_path=args.manifest.resolve() if args.manifest else None,
                             eligibility_sha256=args.eligibility_sha)
    raw = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        args.output.write_text(raw, encoding="utf-8")
    print(raw, end="")


if __name__ == "__main__":
    main()
