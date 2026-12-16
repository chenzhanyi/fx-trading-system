#!/usr/bin/env python3
"""Build and run isolated worker/source QA for the final additive COT set.

The output is a review-only bundle under .cache. Its candidate manifest is
based on the locked 444f parent and combines the broad-source candidates with
research_ops's imported/variant source mappings. It does not edit registry or
any formal store, screen job, or historical result.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PARENT_SHA = "444f626f5d37d87fe246add08be54872d0bcdd56fd32c908b0605e1180f84918"
DISPOSITIONS = ROOT / "docs/cot-broad-eurusd-and-imported-variant-final-dispositions-2026-11-20.json"
OUTPUT = ROOT / ".cache/cot-broad-source-probes/final-444-plus17.json"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def load_promotion_helper():
    path = ROOT / "scripts/archive/promote_cot_unimported_exact.py"
    spec = importlib.util.spec_from_file_location("cot_promotion_helper_final", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load isolated source-bound worker helper")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def build(source_root: Path, cot_root: Path) -> dict:
    promo = load_promotion_helper()
    dispositions = json.loads(DISPOSITIONS.read_text(encoding="utf-8"))
    body = dict(dispositions)
    declared = body.pop("artifact_sha256")
    if sha(canonical(body)) != declared:
        raise ValueError("combined source dispositions SHA mismatch")
    approved = [row for row in dispositions["items"]
                if row["decision"] in {
                    "source_mapping_approved_candidate",
                    "already_imported_main",
                    "variant_inherits_parent_cot",
                    "variant_inherits_parent_eur_leg_only",
                    "variant_inherits_parent_gold_cot",
                }]
    candidate_keys = {row["key"] for row in approved}
    if len(approved) != 17 or len(candidate_keys) != 17:
        raise ValueError(f"expected 17 unique approved source keys, got {len(candidate_keys)}")
    rows = []
    for signed in approved:
        if signed.get("formal_symbol") != signed.get("target_symbol"):
            raise ValueError(f"symbol mapping missing or mismatched: {signed['key']}")
        requirements = signed.get("runtime_requirements")
        if not requirements:
            raise ValueError(f"runtime requirements missing: {signed['key']}")
        rows.append({
            "key": signed["key"],
            "source_path": signed["source_path"],
            "source_fingerprint": signed["source_fingerprint"],
            "source_requirement_sha256": signed["source_requirement_sha256"],
            "decision_time": signed["author_publication_date"] + "T00:00:00Z",
            "index_symbol": signed["formal_symbol"],
            "requirements_candidates": [requirements],
        })

    parent_path = ROOT / "config/cot/eligibility-history" / f"{PARENT_SHA}.json"
    parent = json.loads(parent_path.read_text(encoding="utf-8"))
    if parent.get("manifest_sha256") != PARENT_SHA:
        raise ValueError("candidate parent manifest SHA mismatch")
    registry = json.loads((ROOT / "config/cot/eligibility-registry.json").read_text(encoding="utf-8"))
    original_template = promo.verification_template
    disposition_sha = sha(DISPOSITIONS.read_bytes())

    def signed_template(row, requirements, runtime_sha):
        verification = original_template(row, requirements, runtime_sha)
        verification["verification_evidence_refs"]["final_source_dispositions"] = {
            "path": "docs/cot-broad-eurusd-and-imported-variant-final-dispositions-2026-11-20.json",
            "sha256": disposition_sha,
        }
        verification.pop("verification_evidence_sha256", None)
        verification["verification_evidence_sha256"] = sha(canonical(verification))
        return verification

    promo.verification_template = signed_template
    staged = promo.build_manifest(parent, rows, {row["key"]: {} for row in rows},
                                  {row["key"]: "0" * 64 for row in rows})
    staged_registry = promo.with_sha({
        "schema": registry["schema"],
        "current_manifest_sha256": staged["manifest_sha256"],
        "reviewed_manifest_sha256s": list(dict.fromkeys([
            *registry["reviewed_manifest_sha256s"], staged["manifest_sha256"]])),
    }, "registry_sha256")
    _, runtime_hashes = promo.isolated_probe(staged, rows, source_root, cot_root, staged_registry)

    candidate = promo.build_manifest(parent, rows, {row["key"]: {} for row in rows}, runtime_hashes)
    candidate_registry = promo.with_sha({
        "schema": registry["schema"],
        "current_manifest_sha256": candidate["manifest_sha256"],
        "reviewed_manifest_sha256s": list(dict.fromkeys([
            *registry["reviewed_manifest_sha256s"], candidate["manifest_sha256"]])),
    }, "registry_sha256")
    outputs, final_hashes = promo.isolated_probe(candidate, rows, source_root, cot_root, candidate_registry)
    if final_hashes != runtime_hashes:
        raise ValueError("runtime evidence changed after final manifest binding")
    parent_entries = parent["entries"]
    if set(candidate["entries"]) != set(parent_entries):
        raise ValueError("candidate changed parent key set")
    if any(key not in parent_entries for key in candidate_keys):
        raise ValueError("candidate contains a new key absent from the pinned parent")
    preserved = sum(candidate["entries"][key] == value for key, value in parent_entries.items()
                    if key not in candidate_keys)
    if preserved != len(parent_entries) - len(candidate_keys):
        raise ValueError("candidate modified noncandidate parent entries")

    return {
        "schema": "fx-cot-final-source-bound-supplement-v1",
        "predecessor_manifest_sha256": PARENT_SHA,
        "candidate_manifest_sha256": candidate["manifest_sha256"],
        "candidate_registry_sha256": candidate_registry["registry_sha256"],
        "source_dispositions_sha256": disposition_sha,
        "base_manifest_sha256": promo.BASE_SHA,
        "extension_manifest_sha256": promo.EXT_SHA,
        "warmup_manifest_sha256": promo.WARMUP_SHA,
        "eligibility_authorized": False,
        "summary": {
            "unique_candidate_keys": len(candidate_keys),
            "native_source_archive_binding_worker_COT_queries_passed": len(outputs),
            "preserved_parent_entries": preserved,
            "candidate_manifest_entries": len(candidate["entries"]),
            "variant_items_stay_variants": sum(item["decision"].startswith("variant_") for item in approved),
            "already_imported_main_items_preserved": sum(item["decision"] == "already_imported_main" for item in approved),
        },
        "candidate_manifest": candidate,
        "candidate_registry_for_review_only": candidate_registry,
        "items": outputs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path("/Users/mac/Projects/外匯交易系統"))
    parser.add_argument("--cot-root", type=Path, default=Path("/Users/mac/Projects/外匯交易系統/data/cot"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    bundle = build(args.source_root.resolve(), args.cot_root.resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    args.output.write_text(rendered, encoding="utf-8")
    print(json.dumps({
        "candidate_manifest_sha256": bundle["candidate_manifest_sha256"],
        "registry_sha256_review_only": bundle["candidate_registry_sha256"],
        "source_dispositions_sha256": bundle["source_dispositions_sha256"],
        "proof_sha256": sha(rendered.encode("utf-8")),
        "summary": bundle["summary"],
        "output": str(args.output),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
