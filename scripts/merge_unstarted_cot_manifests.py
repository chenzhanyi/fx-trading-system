#!/usr/bin/env python3
"""Create one immutable 44-key COT execution manifest from four unstarted registrations.

This tool only reads the four registered manifests and the latest signed COT
eligibility artifact. It never dispatches work, changes any source manifest,
or modifies a checkpoint. The scheduler rechecks unstarted status immediately
before the aggregate's first dispatch.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = Path("/Users/mac/Projects/外匯交易系統/docs")
ELIGIBILITY_PATH = ROOT / "config/cot/eligibility-history/2165af0a8a97248d8cf501acf75ad7ff2271941df5de1bd84d8ecea222bfd501.json"
SEED = "20261120-cot-main-v1"
EXPECTED_SOURCES = [
    (1, "cot-main-batch-001-7af9f629076f.json", "7af9f629076ffa4a88415cd0f191b9130ea122f256772f864e74b6cc760191f8"),
    (2, "cot-main-batch-002-c687dacfeb41.json", "c687dacfeb4110979b9e926624f95acfd895b943705004f333590b7cc2672026"),
    (3, "cot-main-batch-003-66ec7d72ca6f.json", "66ec7d72ca6fdc3114835443a544cabee5e1815086d21134a47322f9de0daab4"),
    (4, "cot-main-batch-004-942711fd0d7c.json", "942711fd0d7cd9beee663c38e32dd8feaeee788b2c06112b5b4a6a3b261fb44b"),
]
ELIGIBILITY_SHA = "2165af0a8a97248d8cf501acf75ad7ff2271941df5de1bd84d8ecea222bfd501"
BATCH_SIZE = 30


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def self_hash(value: dict, field: str = "manifest_sha256") -> str:
    body = dict(value)
    stated = body.pop(field, None)
    if not isinstance(stated, str) or stated != sha(canonical(body)):
        raise ValueError(f"bad {field} commitment")
    return stated


def build_aggregate(source_paths: list[Path], eligibility: dict, *, created_at_utc=None) -> dict:
    if self_hash(eligibility) != ELIGIBILITY_SHA:
        raise ValueError("latest eligibility SHA mismatch")
    if len(source_paths) != 4:
        raise ValueError("aggregate requires exactly the four pinned source manifests")
    rows = []
    source_records = []
    common_bindings = None
    common_settings = None
    seen = set()
    for expected, path in zip(EXPECTED_SOURCES, source_paths):
        sequence, name, expected_sha = expected
        if Path(path).name != name:
            raise ValueError(f"source order/name mismatch: expected {name}")
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if self_hash(data) != expected_sha or data.get("sequence") != sequence:
            raise ValueError(f"source manifest immutable bytes mismatch: {name}")
        bindings = data.get("source_bindings") or {}
        invariant_keys = ("semantic_review_sha256", "source_index_sha256", "source_index_scanned_at",
                          "inbox_api_scanned_at", "strategy_store_sha256")
        projection = {key: bindings.get(key) for key in invariant_keys}
        if common_bindings is None:
            common_bindings = projection
        elif projection != common_bindings:
            raise ValueError("source manifests do not share the same source/index/store snapshot")
        settings = data.get("plan_settings")
        if common_settings is None:
            common_settings = dict(settings or {})
        elif settings != common_settings:
            raise ValueError("source manifests do not share identical plan_settings")
        manifest_keys = []
        for batch in data.get("batches") or []:
            body = {key: batch[key] for key in batch if key != "sha256"}
            if batch.get("sha256") != sha(canonical(body)):
                raise ValueError(f"source batch commitment mismatch: {name}/{batch.get('number')}")
            if batch.get("number") != len([r for r in rows if r["source_sequence"] == sequence]) + 1:
                raise ValueError(f"source batch numbering mismatch: {name}")
            for key in batch.get("keys") or []:
                if key in seen:
                    raise ValueError(f"overlapping original COT member: {key}")
                seen.add(key)
                manifest_keys.append(key)
                snapshot = batch.get("idea_snapshots", {}).get(key)
                family = batch.get("family_ids", {}).get(key)
                if not isinstance(snapshot, dict) or snapshot.get("family_id") != family:
                    raise ValueError(f"source snapshot/family mismatch: {key}")
                latest = eligibility.get("entries", {}).get(key) or {}
                if (latest.get("status") != "verified"
                        or latest.get("source_fingerprint") != snapshot.get("fingerprint")):
                    raise ValueError(f"latest signed eligibility does not bind source snapshot: {key}")
                rows.append({"key": key, "family_id": family, "snapshot": dict(snapshot),
                             "source_sequence": sequence, "source_manifest_id": data["manifest_id"],
                             "source_manifest_sha256": expected_sha})
        source_records.append({"sequence": sequence, "manifest_id": data["manifest_id"],
            "manifest_sha256": expected_sha, "filename": name, "keys": manifest_keys,
            "keyset_sha256": (data.get("selection") or {}).get("keyset_sha256"),
            "source_bindings": dict(bindings)})

    if len(rows) != 44 or len(seen) != 44:
        raise ValueError(f"expected 44 unique registered members; got {len(seen)}")
    rows.sort(key=lambda row: (sha((SEED + "\0" + row["key"]).encode()), row["key"]))
    ordered_keys = [row["key"] for row in rows]
    family_ids = {row["key"]: row["family_id"] for row in rows}
    snapshots = {row["key"]: row["snapshot"] for row in rows}
    source_by_key = {row["key"]: {"sequence": row["source_sequence"],
                    "manifest_id": row["source_manifest_id"],
                    "manifest_sha256": row["source_manifest_sha256"]} for row in rows}

    batches = []
    for start in range(0, len(rows), BATCH_SIZE):
        items = rows[start:start + BATCH_SIZE]
        number = len(batches) + 1
        keys = [item["key"] for item in items]
        body = {"number": number, "keys": keys,
                "family_ids": {key: family_ids[key] for key in keys},
                "idea_snapshots": {key: snapshots[key] for key in keys},
                "source_manifest_by_key": {key: source_by_key[key] for key in keys}}
        body["sha256"] = sha(canonical(body))
        batches.append(body)

    namespace = f"cot-main-005-{ELIGIBILITY_SHA[:12]}"
    supersedes = {"policy": "coalesce only the four pinned, still-unstarted registrations",
        "must_be_unstarted_at_first_dispatch": True,
        "source_manifests": source_records,
        "unique_key_count": 44,
        "keyset": ordered_keys,
        "keyset_sha256": sha(canonical(ordered_keys)),
        "source_snapshot_sha256": sha(canonical({"bindings": common_bindings,
                                                   "source_manifests": source_records,
                                                   "source_locks": snapshots}))}
    body = {
        "schema_version": 1,
        "manifest_id": namespace,
        "coordinator_namespace": namespace,
        "created_at_utc": created_at_utc or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "purpose": "single 30+14 COT cohort coalescing four immutable unstarted registrations; no new selection",
        "supersedes": supersedes,
        "source_bindings": {"eligibility_manifest_sha256": ELIGIBILITY_SHA,
            **common_bindings,
            "superseded_manifest_sha256s": [row["manifest_sha256"] for row in source_records]},
        "sequence": 5,
        "selection": {"type": "main", "requirement": "the exact union of four pinned source registrations; eligibility and source snapshots unchanged",
            "exclude": ["variant", "already imported", "previously registered COT key"],
            "seed": SEED, "ordering": "SHA256(seed + NUL + key), ascending digest; key ascending tie-break",
            "batch_size": BATCH_SIZE, "parallel": 1,
            "keyset_sha256": sha(canonical(ordered_keys)), "total": 44,
            "batch_count": len(batches),
            "source_manifest_union_sha256": sha(canonical(source_records)),
            "symbol_policy": "preserve original trusted index symbol; no source or family remapping"},
        "plan_settings": common_settings,
        "batches": batches,
    }
    body["manifest_sha256"] = sha(canonical(body))
    return body


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=SOURCE_DIR)
    parser.add_argument("--eligibility", type=Path, default=ELIGIBILITY_PATH)
    parser.add_argument("--output", type=Path, default=None,
                        help="explicit output path; filename must use the computed manifest SHA prefix")
    args = parser.parse_args()
    source_paths = [args.source_dir / name for _, name, _ in EXPECTED_SOURCES]
    eligibility = json.loads(args.eligibility.read_text(encoding="utf-8"))
    result = build_aggregate(source_paths, eligibility)
    output = args.output or (ROOT / "docs" / f"cot-main-batch-005-{result['manifest_sha256'][:12]}.json")
    canonical_name = f"cot-main-batch-005-{result['manifest_sha256'][:12]}.json"
    if output.name != canonical_name:
        raise ValueError(f"output filename must be {canonical_name}")
    if output.exists():
        raise FileExistsError(f"refusing to overwrite aggregate manifest: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"path": str(output), "manifest_id": result["manifest_id"],
        "manifest_sha256": result["manifest_sha256"], "total": result["selection"]["total"],
        "batch_sizes": [len(row["keys"]) for row in result["batches"]],
        "keyset_sha256": result["selection"]["keyset_sha256"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
