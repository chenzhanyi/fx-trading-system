#!/usr/bin/env python3
"""Prepare a source-locked, additive COT main manifest after signed eligibility."""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
FORMAL_ROOT = pathlib.Path("/Users/mac/Projects/外匯交易系統")
ELIGIBILITY = ROOT / "data/cot/eligibility.json"
REVIEW = ROOT / "docs/cot-187-semantic-review-2026-11-20.json"
MAIN_MANIFEST = ROOT / "docs/main-batch-manifest-2026-11-20.json"
SEED = "20261120-cot-main-v1"
BATCH_SIZE = 30


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def sha_file(path):
    return digest(pathlib.Path(path).read_bytes())


def validate_self_hash(manifest):
    body = dict(manifest)
    stated = body.pop("manifest_sha256", None)
    if not isinstance(stated, str) or stated != digest(canonical(body)):
        raise RuntimeError("manifest SHA-256 commitment mismatch")
    return stated


def validate_existing(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    stated = validate_self_hash(value)
    if value.get("schema_version") != 1 or not str(value.get("coordinator_namespace", "")).startswith("cot-main-"):
        raise RuntimeError(f"invalid COT batch manifest: {path.name}")
    return value


def _verified_gate(key, gate):
    from fx.inbox import cot_eligibility
    if gate.get("status") != "verified":
        return False
    fingerprint = gate.get("source_fingerprint")
    source_req = gate.get("source_requirement_sha256")
    if not (isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            and isinstance(source_req, str) and re.fullmatch(r"[0-9a-f]{64}", source_req)):
        return False
    try:
        reqs = [dict(row) for row in cot_eligibility.normalize_requirements(gate.get("requirements"))]
    except (TypeError, ValueError, RuntimeError):
        return False
    verification = gate.get("verification")
    if not isinstance(verification, dict) or any(
            verification.get(name) is not True for name in cot_eligibility._REQUIRED_ATTESTATIONS):
        return False
    req_sha = digest(canonical(reqs))
    if (verification.get("source_requirement_sha256") != source_req
            or verification.get("requirements_sha256") != req_sha
            or not isinstance(verification.get("cot_data_manifest_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", verification["cot_data_manifest_sha256"])):
        return False
    evidence_sha = verification.get("verification_evidence_sha256")
    evidence_body = {k: v for k, v in verification.items() if k != "verification_evidence_sha256"}
    return isinstance(evidence_sha, str) and evidence_sha == digest(canonical(evidence_body))


def _family_id(key):
    # Match the server's deterministic native Inbox identity contract.
    from fx.inbox.lineage import family_id_for_key
    return family_id_for_key(key)


def _verified_retail_gate(key, gate, indexed, live, index):
    """Recognize only the native, fingerprint-bound independent retail block.

    A COT-verified key with a different/unknown reason remains an error. This
    exception only excludes sources whose exact packet matches the tracked
    retail-dependency registry and whose live Inbox row reports that same gate.
    """
    from fx.inbox import retail_dependency
    packet_sha = indexed.get("sha")
    packet = (index.get("packets") or {}).get(packet_sha)
    if not isinstance(packet, dict):
        return False
    idea_id = key.rsplit(":", 1)[-1]
    idea = next((row for row in packet.get("ideas", [])
                 if isinstance(row, dict) and row.get("id") == idea_id), None)
    if not isinstance(idea, dict):
        return False
    result = retail_dependency.classify(idea, packet)
    live_dependency = live.get("dependency")
    return bool(
        isinstance(result, dict) and result.get("blocked") is True
        and result.get("label") == retail_dependency.LABEL
        and result.get("source_fingerprint") == gate.get("source_fingerprint")
        and result.get("source_requirement_sha256") == gate.get("source_requirement_sha256")
        and isinstance(live_dependency, dict) and live_dependency.get("blocked") is True
        and live_dependency.get("label") == result.get("label")
        and live_dependency.get("source_fingerprint") == result.get("source_fingerprint")
        and live_dependency.get("source_requirement_sha256") == result.get("source_requirement_sha256")
    )


def build_manifest(*, eligibility, review, index, inbox, store, main_manifest,
                   existing_manifests=(), index_sha256, store_sha256, scanned_at,
                   sequence=None, prepared_at=None):
    from fx.inbox import cot_eligibility
    if not cot_eligibility._validate_manifest_commitment(eligibility):
        raise RuntimeError("COT eligibility is not the currently code-pinned, signed manifest")
    eligible_audit = {row["key"]: row for row in review.get("items", [])}
    if len(eligible_audit) != 187 or len(eligible_audit) != len(review.get("items", [])):
        raise RuntimeError("the reviewed 187-key source registry is missing or duplicated")
    review_body = dict(review)
    review_sha = review_body.pop("manifest_sha256", None)
    if not isinstance(review_sha, str) or review_sha != digest(canonical(review_body)):
        raise RuntimeError("COT source review SHA-256 commitment mismatch")
    # The semantic source review is a frozen audit snapshot and may predate the
    # eventual signed eligibility manifest. Current eligibility must instead
    # match each reviewed source fingerprint exactly below.

    index_rows = {row.get("key"): row for row in (index.get("ideas") or [])}
    api_rows = {row.get("key"): row for row in (inbox.get("ideas") or [])}
    imported = (store.get("ideas") or {})
    previously_reserved = set()
    max_sequence = 0
    for entry in existing_manifests:
        value = entry if isinstance(entry, dict) else validate_existing(pathlib.Path(entry))
        validate_self_hash(value)
        if value.get("coordinator_namespace", "").startswith("cot-main-"):
            max_sequence = max(max_sequence, int(value.get("sequence", 0)))
            for batch in value.get("batches", []):
                previously_reserved.update(batch.get("keys", []))
    if sequence is None:
        sequence = max_sequence + 1
    if sequence != max_sequence + 1:
        raise RuntimeError("COT manifest sequence must extend the existing registered queue")

    candidates = []
    for key, gate in eligibility.get("entries", {}).items():
        if gate.get("status") != "verified":
            continue
        if not _verified_gate(key, gate):
            raise RuntimeError(f"COT key marked verified without complete source/data attestations: {key}")
        source = eligible_audit.get(key)
        if not source:
            raise RuntimeError(f"verified COT key is outside the audited source registry: {key}")
        if source.get("source_fingerprint") != gate.get("source_fingerprint"):
            raise RuntimeError(f"verified COT key fingerprint differs from the frozen semantic review: {key}")
        if source.get("idea_type") != "main":
            continue  # variants never enter the fixed main queue
        indexed, live = index_rows.get(key), api_rows.get(key)
        if not indexed or indexed.get("type") != "main":
            raise RuntimeError(f"verified main key missing trusted source-index row: {key}")
        if indexed.get("fingerprint") != gate.get("source_fingerprint"):
            raise RuntimeError(f"source fingerprint differs from signed COT eligibility: {key}")
        if not live or live.get("type") != "main":
            raise RuntimeError(f"verified key is not a main idea in native Inbox API: {key}")
        if key in imported or key in previously_reserved:
            continue
        if live.get("sampling_eligible") is not True:
            if _verified_retail_gate(key, gate, indexed, live, index):
                continue
            raise RuntimeError(f"verified key is not currently sampling-eligible in native Inbox API: {key}")
        symbol = indexed.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            raise RuntimeError(f"trusted index symbol is missing: {key}")
        candidates.append({"key": key, "fingerprint": gate["source_fingerprint"],
                           "index_symbol": symbol, "group": key.rsplit(":", 1)[0],
                           "idea_id": key.rsplit(":", 1)[1], "family_id": _family_id(key)})

    ordered = sorted(candidates, key=lambda row: (digest((SEED + "\0" + row["key"]).encode()), row["key"]))
    keyset = [row["key"] for row in ordered]
    if not keyset:
        return None
    main_body = dict(main_manifest)
    main_body.pop("manifest_sha256", None)
    plan_settings = dict(main_body["plan_settings"])
    plan_settings.update({"max_items": BATCH_SIZE, "parallel": 1})
    manifest_id = f"cot-main-{sequence:03d}-{eligibility['manifest_sha256'][:12]}"
    batches = []
    for start in range(0, len(ordered), BATCH_SIZE):
        rows = ordered[start:start + BATCH_SIZE]
        number = len(batches) + 1
        keys = [row["key"] for row in rows]
        families = {row["key"]: row["family_id"] for row in rows}
        snapshots = {row["key"]: {k: row[k] for k in ("fingerprint", "index_symbol", "group", "idea_id", "family_id")}
                     for row in rows}
        batch_body = {"number": number, "keys": keys, "family_ids": families,
                      "idea_snapshots": snapshots}
        batch_body["sha256"] = digest(canonical(batch_body))
        batches.append(batch_body)
    body = {
        "schema_version": 1,
        "manifest_id": manifest_id,
        "coordinator_namespace": manifest_id,
        "created_at_utc": prepared_at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "purpose": "additive COT-qualified main ideas; no COT key is selected until code-pinned eligibility is verified",
        "source_bindings": {
            "eligibility_manifest_sha256": eligibility["manifest_sha256"],
            "semantic_review_sha256": review_sha,
            "source_index_sha256": index_sha256,
            "source_index_scanned_at": index.get("scanned_at"),
            "inbox_api_scanned_at": inbox.get("scanned_at"),
            "strategy_store_sha256": store_sha256,
        },
        "sequence": sequence,
        "selection": {"type": "main", "requirement": "eligibility.status == verified and native Inbox sampling_eligible == true",
                      "exclude": ["variant", "already imported", "previously registered COT key"],
                      "seed": SEED, "ordering": "SHA256(seed + NUL + key), ascending digest; key ascending tie-break",
                      "batch_size": BATCH_SIZE, "parallel": 1, "keyset_sha256": digest(canonical(keyset)),
                      "total": len(keyset), "batch_count": len(batches),
                      "symbol_policy": "preserve trusted index symbol; do not rewrite original market conditions"},
        "plan_settings": plan_settings,
        "batches": batches,
    }
    body["manifest_sha256"] = digest(canonical(body))
    return body


def _atomic_write(path, data):
    path = pathlib.Path(path)
    if path.exists():
        raise FileExistsError(f"refusing to overwrite registered manifest: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def prepare(*, eligibility_path=ELIGIBILITY, review_path=REVIEW, index_path=None,
            store_path=None, manifest_root=ROOT / "docs", api=None, existing_paths=None,
            formal_root=FORMAL_ROOT, prepared_at=None):
    from fx.inbox import cot_eligibility
    eligibility = cot_eligibility.load_manifest(pathlib.Path(eligibility_path))
    review = json.loads(pathlib.Path(review_path).read_text(encoding="utf-8"))
    formal_root = pathlib.Path(formal_root)
    index_path = pathlib.Path(index_path or (formal_root / "收件/_索引.json"))
    store_path = pathlib.Path(store_path or (formal_root / "strategies/_收件庫.json"))
    index_bytes, store_bytes = index_path.read_bytes(), store_path.read_bytes()
    index, store = json.loads(index_bytes), json.loads(store_bytes)
    if api is None:
        import main_batch_coordinator as coordinator
        api = coordinator.json_request
    inbox = api("/api/inbox")
    main_manifest = json.loads(pathlib.Path(MAIN_MANIFEST).read_text(encoding="utf-8"))
    paths = list(existing_paths if existing_paths is not None else pathlib.Path(manifest_root).glob("cot-main-batch-*.json"))
    existing = [validate_existing(path) for path in sorted(paths)]
    data = build_manifest(eligibility=eligibility, review=review, index=index, inbox=inbox,
                          store=store, main_manifest=main_manifest, existing_manifests=existing,
                          index_sha256=digest(index_bytes), store_sha256=digest(store_bytes),
                          scanned_at=inbox.get("scanned_at"), prepared_at=prepared_at)
    if data is None:
        return {"prepared": False, "reason": "no verified, eligible, not-yet-imported COT main keys", "count": 0}
    path = pathlib.Path(manifest_root) / f"cot-main-batch-{data['sequence']:03d}-{data['manifest_sha256'][:12]}.json"
    _atomic_write(path, data)
    return {"prepared": True, "path": str(path), "manifest_id": data["manifest_id"],
            "manifest_sha256": data["manifest_sha256"], "count": data["selection"]["total"],
            "batch_count": data["selection"]["batch_count"], "keyset_sha256": data["selection"]["keyset_sha256"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eligibility", type=pathlib.Path, default=ELIGIBILITY)
    parser.add_argument("--review", type=pathlib.Path, default=REVIEW)
    parser.add_argument("--formal-root", type=pathlib.Path, default=FORMAL_ROOT)
    parser.add_argument("--manifest-root", type=pathlib.Path, default=ROOT / "docs")
    args = parser.parse_args()
    result = prepare(eligibility_path=args.eligibility, review_path=args.review,
                     formal_root=args.formal_root, manifest_root=args.manifest_root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("prepared") else 3


if __name__ == "__main__":
    raise SystemExit(main())
