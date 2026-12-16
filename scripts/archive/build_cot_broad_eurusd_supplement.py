#!/usr/bin/env python3
"""Build an isolated candidate manifest for signed EURUSD base-role COT rules.

The candidate is based on the locked 5007 first-wave manifest. The script
replays source archive/binding/loader/COT adapter checks in a temporary root,
then writes only a review bundle under .cache. It never updates eligibility
history, registry, inbox, screening records, or strategy results.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PARENT_SHA = "5007e315b3c48d696d85c6b2def256d022bb49eb547f7ef26be7cb841a817d42"
SIGNOFF = ROOT / "docs/cot-broad-eurusd-source-signoff-2026-11-20.json"
PROBE = ROOT / ".cache/cot-broad-source-probes/eurusd-base-role-candidates.json"
OUTPUT = ROOT / ".cache/cot-broad-source-probes/second-wave-5007-plus6.json"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def load_promotion_helper():
    helper_path = ROOT / "scripts/archive/promote_cot_unimported_exact.py"
    spec = importlib.util.spec_from_file_location("cot_promotion_helper", helper_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load the shared isolated promotion helper")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def build(source_root: Path, cot_root: Path) -> dict:
    promo = load_promotion_helper()
    signoff = json.loads(SIGNOFF.read_text(encoding="utf-8"))
    signoff_body = dict(signoff)
    claimed_signoff_sha = signoff_body.pop("artifact_sha256")
    if sha(canonical(signoff_body)) != claimed_signoff_sha:
        raise ValueError("source mapping signoff self-hash mismatch")
    probe = json.loads(PROBE.read_text(encoding="utf-8"))
    probe_by_key = {item["key"]: item for item in probe["items"]}
    rows = []
    for signed in signoff["items"]:
        if signed["decision"] != "same_base_role_mapping_approved_by_research_ops":
            raise ValueError(f"unsigned source mapping: {signed['key']}")
        item = probe_by_key.get(signed["key"])
        if not item:
            raise ValueError(f"missing isolated worker probe: {signed['key']}")
        if (item["source_fingerprint"] != signed["source_fingerprint"]
                or item["source_requirement_sha256"] != signed["source_requirement_sha256"]
                or item["index_symbol"] != "EURUSD"):
            raise ValueError(f"source/index identity mismatch: {signed['key']}")
        rows.append({
            "key": signed["key"],
            "source_path": signed["source_path"],
            "source_fingerprint": signed["source_fingerprint"],
            "source_requirement_sha256": signed["source_requirement_sha256"],
            "decision_time": item["decision_time"],
            "index_symbol": "EURUSD",
            "requirements_candidates": [item["requirements"]],
        })

    history_path = ROOT / "config/cot/eligibility-history" / f"{PARENT_SHA}.json"
    parent = json.loads(history_path.read_text(encoding="utf-8"))
    if parent.get("manifest_sha256") != PARENT_SHA:
        raise ValueError("locked first-wave parent manifest SHA mismatch")
    registry = json.loads((ROOT / "config/cot/eligibility-registry.json").read_text(encoding="utf-8"))
    original_template = promo.verification_template
    signoff_sha = sha(SIGNOFF.read_bytes())

    def signed_template(row, requirements, runtime_sha):
        verification = original_template(row, requirements, runtime_sha)
        verification["verification_evidence_refs"]["broad_symbol_source_signoff"] = {
            "path": "docs/cot-broad-eurusd-source-signoff-2026-11-20.json",
            "sha256": signoff_sha,
        }
        verification.pop("verification_evidence_sha256", None)
        verification["verification_evidence_sha256"] = sha(canonical(verification))
        return verification

    promo.verification_template = signed_template
    placeholder_hashes = {row["key"]: "0" * 64 for row in rows}
    stage = promo.build_manifest(parent, rows, {row["key"]: {} for row in rows}, placeholder_hashes)
    stage_registry = promo.with_sha({
        "schema": registry["schema"],
        "current_manifest_sha256": stage["manifest_sha256"],
        "reviewed_manifest_sha256s": list(dict.fromkeys([
            *registry["reviewed_manifest_sha256s"], stage["manifest_sha256"]])),
    }, "registry_sha256")
    _, runtime_hashes = promo.isolated_probe(stage, rows, source_root, cot_root, stage_registry)

    candidate = promo.build_manifest(parent, rows, {row["key"]: {} for row in rows}, runtime_hashes)
    candidate_registry = promo.with_sha({
        "schema": registry["schema"],
        "current_manifest_sha256": candidate["manifest_sha256"],
        "reviewed_manifest_sha256s": list(dict.fromkeys([
            *registry["reviewed_manifest_sha256s"], candidate["manifest_sha256"]])),
    }, "registry_sha256")
    outputs, final_hashes = promo.isolated_probe(candidate, rows, source_root, cot_root, candidate_registry)
    if final_hashes != runtime_hashes:
        raise ValueError("runtime evidence changed after candidate manifest binding")

    parent_entries = parent["entries"]
    if any(row["key"] not in parent_entries for row in rows):
        raise ValueError("expected six pre-existing blocked source keys in parent manifest")
    if len(candidate["entries"]) != len(parent_entries):
        raise ValueError("candidate changed parent entry cardinality")
    preserved = sum(candidate["entries"].get(key) == value for key, value in parent_entries.items()
                    if key not in {row["key"] for row in rows})
    if preserved != len(parent_entries) - len(rows):
        raise ValueError("candidate modified entries outside the six reviewed keys")

    return {
        "schema": "fx-cot-broad-eurusd-second-wave-candidate-v1",
        "predecessor_manifest_sha256": PARENT_SHA,
        "candidate_manifest_sha256": candidate["manifest_sha256"],
        "candidate_registry_sha256": candidate_registry["registry_sha256"],
        "source_signoff_sha256": signoff_sha,
        "source_probe_parent_sha256": probe["candidate_manifest_sha256"],
        "base_manifest_sha256": promo.BASE_SHA,
        "extension_manifest_sha256": promo.EXT_SHA,
        "warmup_manifest_sha256": promo.WARMUP_SHA,
        "eligibility_authorized": False,
        "summary": {
            "source_mapping_signed": len(rows),
            "preexisting_blocked_entries_promoted_in_candidate": len(rows),
            "parent_entries_preserved_unmodified": preserved,
            "candidate_entries_total": len(candidate["entries"]),
            "isolated_native_source_binding_and_COT_adapter_passed": len(outputs),
            "history_queries": sum(item["rows_returned"] > 1 for item in outputs),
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
        "source_signoff_sha256": bundle["source_signoff_sha256"],
        "proof_sha256": sha(rendered.encode("utf-8")),
        "summary": bundle["summary"],
        "output": str(args.output),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
