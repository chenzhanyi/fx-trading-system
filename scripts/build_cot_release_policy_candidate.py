#!/usr/bin/env python3
"""Build an unactivated, policy-only COT eligibility candidate.

The candidate preserves every source/eligibility entry and data pin from the
reviewed predecessor. It is written to .cache by default and never changes the
active registry or data/cot/eligibility.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREDECESSOR = "2165af0a8a97248d8cf501acf75ad7ff2271941df5de1bd84d8ecea222bfd501"
POLICY = "ny_next_session_open_v1"
REGISTRY_SCHEMA = "fx-cot-eligibility-registry-v1"


def canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def build(source: Path) -> dict:
    predecessor = json.loads(source.read_text(encoding="utf-8"))
    if predecessor.get("manifest_sha256") != PREDECESSOR:
        raise ValueError("source eligibility artifact is not the fixed 2165 predecessor")
    body = dict(predecessor)
    body.pop("manifest_sha256", None)
    if hashlib.sha256(canonical(body)).hexdigest() != PREDECESSOR:
        raise ValueError("predecessor canonical SHA does not match its pin")
    entries = body.get("entries")
    if not isinstance(entries, dict) or len(entries) != 187:
        raise ValueError("predecessor must contain exactly 187 entries")
    verified = sum(isinstance(item, dict) and item.get("status") == "verified"
                   for item in entries.values())
    blocked = sum(isinstance(item, dict) and item.get("status") == "blocked_unverified"
                  for item in entries.values())
    if (verified, blocked) != (57, 130):
        raise ValueError("predecessor eligibility counts drifted")
    body["release_time_policy"] = POLICY
    body["manifest_sha256"] = hashlib.sha256(canonical(body)).hexdigest()
    candidate = {**body}
    if candidate["entries"] != predecessor["entries"]:
        raise AssertionError("candidate changed per-source entries")
    return candidate


def build_registry(source: Path, candidate_sha: str) -> dict:
    registry = json.loads(source.read_text(encoding="utf-8"))
    if registry.get("schema") != REGISTRY_SCHEMA:
        raise ValueError("unsupported eligibility registry schema")
    body = dict(registry)
    expected = body.pop("registry_sha256", None)
    if hashlib.sha256(canonical(body)).hexdigest() != expected:
        raise ValueError("predecessor registry canonical SHA does not match")
    reviewed = registry.get("reviewed_manifest_sha256s")
    if not isinstance(reviewed, list) or PREDECESSOR not in reviewed:
        raise ValueError("registry reviewed digest list is invalid or candidate already present")
    if registry.get("current_manifest_sha256") == candidate_sha:
        if candidate_sha not in reviewed:
            raise ValueError("active candidate is absent from the reviewed digest list")
        # Idempotent audit after activation: preserve any later reviewed history
        # entries rather than reconstructing or rewriting the registry.
        return registry
    if registry.get("current_manifest_sha256") != PREDECESSOR or candidate_sha in reviewed:
        raise ValueError("registry current is neither the fixed predecessor nor this candidate")
    body["current_manifest_sha256"] = candidate_sha
    body["reviewed_manifest_sha256s"] = [*reviewed, candidate_sha]
    body["registry_sha256"] = hashlib.sha256(canonical(body)).hexdigest()
    return body


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "config/cot/eligibility-history"
                        / f"{PREDECESSOR}.json")
    parser.add_argument("--output", type=Path, default=ROOT / ".cache/cot-release-time-policy"
                        / "eligibility-candidate.json")
    parser.add_argument("--registry", type=Path, default=ROOT / "config/cot/eligibility-registry.json")
    parser.add_argument("--registry-output", type=Path, default=ROOT / ".cache/cot-release-time-policy"
                        / "eligibility-registry-candidate.json")
    args = parser.parse_args()
    candidate = build(args.source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(candidate, ensure_ascii=False, sort_keys=True, indent=2,
                     allow_nan=False).encode("utf-8") + b"\n"
    if args.output.exists() and args.output.read_bytes() != raw:
        raise SystemExit(f"refusing to overwrite different candidate: {args.output}")
    args.output.write_bytes(raw)
    registry_candidate = build_registry(args.registry, candidate["manifest_sha256"])
    registry_raw = json.dumps(registry_candidate, ensure_ascii=False, sort_keys=True, indent=2,
                              allow_nan=False).encode("utf-8") + b"\n"
    args.registry_output.parent.mkdir(parents=True, exist_ok=True)
    active_candidate = (registry_candidate["current_manifest_sha256"] == candidate["manifest_sha256"])
    cache_registry_output = (ROOT / ".cache/cot-release-time-policy/eligibility-registry-candidate.json").resolve()
    if (args.registry_output.exists() and args.registry_output.read_bytes() != registry_raw
            and not (active_candidate and args.registry_output.resolve() == cache_registry_output)):
        raise SystemExit(f"refusing to overwrite different registry candidate: {args.registry_output}")
    args.registry_output.write_bytes(registry_raw)
    print(json.dumps({"candidate": str(args.output), "manifest_sha256": candidate["manifest_sha256"],
                      "predecessor_sha256": PREDECESSOR, "release_time_policy": POLICY,
                      "entries": len(candidate["entries"]), "verified": 57, "blocked": 130,
                      "registry_candidate": str(args.registry_output),
                      "registry_sha256": registry_candidate["registry_sha256"],
                      "input_registry_current_sha256": registry_candidate["current_manifest_sha256"],
                      "candidate_is_current": (registry_candidate["current_manifest_sha256"]
                                                == candidate["manifest_sha256"]),
                      "registry_written_to_active_path": False},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
