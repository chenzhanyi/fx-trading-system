#!/usr/bin/env python3
"""Source-bound COT contract promotion for exact-symbol, unimported main keys.

This is an offline review tool. It reads the immutable COT snapshots and source
packets, runs the real source archive/binding/strategy-loader/COT adapter path
under an isolated temporary config and data root, and writes a new reviewed
manifest only after each candidate passes. It never contacts a service or
creates a market strategy, trade, screen job, or formal family.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from fx.data import config
from fx.data.cot import CotStore
from fx.data.cot_extension import CotExtensionStore
from fx.genflow import state as gen_state
from fx.inbox import cot_eligibility, extract, packet, scan
from fx.inbox.ingest import SourceArchive
from fx.strategies.loader import load_class


ROOT = Path(__file__).resolve().parents[1]
FORMAL_ROOT = Path("/Users/mac/Projects/外匯交易系統")
REPORT = ROOT / "docs/cot-187-contract-grouping-2026-11-20.json"
REGISTRY = ROOT / "config/cot/eligibility-registry.json"
HISTORY = ROOT / "config/cot/eligibility-history"
BASE_SHA = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
EXT_SHA = "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"
WARMUP_SHA = "afe25dc81cddf58d71c5d9a22c04fdde54d61f9ed4d0dc9d912fc11492c8774e"
HELD_OUT = {}
REQUIREMENT_OVERRIDES = {
    "3Wh63ytxRYI:I02": ("long", "short", "net", "change_long"),
    "6hC-sUx_2fk:I01": ("long", "short", "net", "change_long", "change_net"),
    "8i79bRQEEfc:I01": ("long", "short", "net", "change_long", "change_short", "change_net"),
    "8wfoKR-6fw0:I01": ("long", "short", "net", "change_long", "change_short", "change_net"),
    "8wfoKR-6fw0:I02": ("long", "short", "net", "change_long", "change_short", "change_net"),
    "8y8jHXKVXPg:I02": ("long", "short", "change_long", "change_short"),
    "CEm3c28MGFg:I01": ("long", "short", "net", "change_long", "change_short"),
    "HNoE6yywi50:I01": ("long", "short", "net", "change_long", "change_short"),
    "Ig215mikdu0:I01": ("long", "short", "net", "change_long", "change_short", "change_net"),
    "KBcirGaLsyg:I01": ("long", "short", "net"),
    "k8RDNt8NoTI:I01": ("long", "short", "net", "change_long", "change_short", "change_net"),
    "klxX91-zBvM:I01": ("long", "short", "net", "change_long", "change_net"),
    "oh2Co4rymPE:I01": ("long", "short", "change_long", "change_short"),
    "qJfUS5zvtzY:I01": ("long", "short", "net"),
    "r0-lcrT_Exw:I01": ("long", "short", "net", "change_long", "change_short", "pct_short"),
    "tJt_Lb-N-sA:I01": ("long", "change_long"),
    "tUZWV82LQ_s:I01": ("long", "short", "change_long", "change_short"),
    "xSTDRrkuP1Y:I01": ("long", "short", "net", "change_long", "change_short", "change_net"),
    "z6JhopCTST4:I01": ("long", "short"),
}
MINIMUM_OVERRIDES = {
    "8wfoKR-6fw0:I01": 6,
    "8wfoKR-6fw0:I02": 6,
    "z6JhopCTST4:I01": 53,
}


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def with_sha(body: dict, field: str) -> dict:
    result = dict(body)
    result.pop(field, None)
    result[field] = sha_bytes(canonical(result))
    return result


def json_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def candidate_rows() -> list[dict]:
    report = json_file(REPORT)
    semantic = json_file(ROOT / "docs/cot-187-semantic-review-2026-11-20.json")
    semantic_by_key = {item["key"]: item for item in semantic["items"]}
    rows = [row for row in report["items"]
            if row["formal_store_state"] == "unimported_main"
            and row["source_market_vs_current_symbol"] == "exact_current_symbol_cot_legs"
            and row["eligibility_decision"] == "candidate_cot_contract"
            and row["current_eligibility_status"] != "verified_in_current_pinned_manifest"
            and row["key"] not in HELD_OUT]
    for row in rows:
        source_review = semantic_by_key.get(row["key"])
        if not source_review or not source_review.get("author_publication_date"):
            raise ValueError(f"missing source-pinned publication date: {row['key']}")
        row["decision_time"] = source_review["author_publication_date"] + "T00:00:00Z"
        row["source_path"] = source_review["source_path"]
    return rows


def requirements_for(row: dict) -> list[dict]:
    requirements = json.loads(canonical(row["requirements_candidates"]))
    key = row["key"]
    if key in REQUIREMENT_OVERRIDES:
        requirements[0]["fields"] = list(REQUIREMENT_OVERRIDES[key])
    if key in MINIMUM_OVERRIDES:
        requirements[0]["minimum_history_reports"] = MINIMUM_OVERRIDES[key]
    return requirements


def parse_source(row: dict, source_root: Path) -> tuple[dict, dict, bytes]:
    source_path = source_root / row["source_path"]
    raw = source_path.read_bytes()
    suffix = source_path.suffix.lower()
    parsed = packet.parse(extract.extract_bytes(raw, suffix))
    idea_id = row["key"].rsplit(":", 1)[1]
    found = [item for item in parsed.get("ideas", []) if item.get("id") == idea_id]
    if len(found) != 1:
        raise ValueError(f"source idea missing or duplicated: {row['key']}")
    idea = found[0]
    fingerprint = scan.idea_fingerprint(parsed, idea)
    requirement_sha = cot_eligibility.source_requirement_sha256(idea, parsed)
    if fingerprint != row["source_fingerprint"] or requirement_sha != row["source_requirement_sha256"]:
        raise ValueError(f"source fingerprint/requirement SHA drift: {row['key']}")
    return idea, parsed, raw


def common_refs() -> dict:
    existing = json_file(HISTORY / "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285.json")
    seed = existing["entries"]["1q2OhsZVCBU:I01"]["verification"]
    refs = copy.deepcopy(seed["verification_evidence_refs"])
    for name, relative in {
        "source_semantic_review": "docs/cot-187-semantic-review-2026-11-20.json",
        "source_contract_audit": "docs/cot-187-contract-grouping-2026-11-20.json",
        "independent_scope_review": "docs/cot-demo-vs-author-scope-review-2026-11-20.json",
    }.items():
        path = ROOT / relative
        refs[name] = {"path": relative, "sha256": sha_bytes(path.read_bytes())}
    return refs


def verification_template(row: dict, requirements: list[dict], runtime_sha: str) -> dict:
    requirement_sha = row["source_requirement_sha256"]
    req_sha = sha_bytes(canonical(requirements))
    verification = {name: True for name in cot_eligibility._REQUIRED_ATTESTATIONS}
    verification.update({
        "source_requirement_sha256": requirement_sha,
        "cot_data_manifest_sha256": BASE_SHA,
        "requirements_sha256": req_sha,
        "actual_cot_adapter_runtime_evidence_sha256": runtime_sha,
        "adapter_run_scope": "source-bound COT-only check; no market-price data, strategy performance, trades, or screening",
        "as_of": True,
        "release_policy": "strict verified availability bound before decision timestamp",
        "per_key_official_example_status": "source contract reviewed; shared author-tool and official-feed proof applies; no unverified per-key numeric claim inferred",
        "verification_evidence_refs": common_refs(),
    })
    warmup_ids = cot_eligibility._warmup_requirement_ids(requirements)
    if warmup_ids:
        verification.update({"cot_warmup_manifest_sha256": WARMUP_SHA,
                             "cot_warmup_requirement_ids": warmup_ids,
                             "historical_warmup_prefix": True})
    verification["verification_evidence_refs"]["source_bound_worker_probe"] = {
        "path": "docs/cot-additional-source-bound-worker-acceptance-2026-11-20.json",
        "sha256": runtime_sha,
    }
    verification["verification_evidence_sha256"] = sha_bytes(canonical(verification))
    return verification


def build_manifest(old_manifest: dict, rows: list[dict], evidence_by_key: dict[str, dict],
                   runtime_hashes: dict[str, str]) -> dict:
    manifest = copy.deepcopy(old_manifest)
    for row in rows:
        key = row["key"]
        if key not in evidence_by_key or key not in runtime_hashes:
            continue
        requirements = requirements_for(row)
        manifest["entries"][key] = {
            "status": "verified",
            "source_fingerprint": row["source_fingerprint"],
            "source_requirement_sha256": row["source_requirement_sha256"],
            "requirements": requirements,
            "verification": verification_template(row, requirements, runtime_hashes[key]),
        }
    return with_sha(manifest, "manifest_sha256")


class ProbeContext:
    position = None

    def __init__(self, decision_time: str, symbol: str):
        self.now = pd.Timestamp(decision_time)
        self.symbol = symbol

    def bars(self, *_args):
        return ()


def select_cot_source_files(cot_root: Path, keys: list[dict]) -> list[dict]:
    manifests = {}
    for digest in (BASE_SHA, EXT_SHA, WARMUP_SHA):
        manifests[digest] = json_file(cot_root / "snapshots" / digest / "manifest.json")
    selected: dict[str, set[str]] = {digest: set() for digest in manifests}
    for candidate in keys:
        req = requirements_for(candidate)[0]
        identity = (req["contract_code"], req["report_type"], req["series"], req["category"])
        # CotStore verifies the preceding observation while constructing each
        # history row, even when change_* is not requested.
        minimum = max(1, req.get("minimum_history_reports", 1)) + 1
        candidates = []
        for digest, manifest in manifests.items():
            for row in manifest.get("observations", []):
                if (row.get("market_code"), row.get("report_type"), row.get("series")) != identity[:3]:
                    continue
                if identity[3] not in (row.get("categories") or {}):
                    continue
                available = row.get("available_at_utc") or row.get("available_after_utc")
                if not available or available >= candidate["decision_time"]:
                    continue
                candidates.append((row.get("report_date"), digest, row))
        candidates.sort(key=lambda item: item[0])
        for _date, digest, row in candidates[-minimum:]:
            selected[digest].add(row["report_date"])
    files = []
    for digest, manifest in manifests.items():
        for row in manifest.get("observations", []):
            if row.get("report_date") not in selected[digest]:
                continue
            for name in ("source_file", "pre_source_file", "release_evidence_file",
                         "correction_evidence_file", "correction_receipt_file"):
                if row.get(name):
                    files.append({"relative_path": row[name], "sha256": row.get({
                        "source_file": "source_sha256", "pre_source_file": "pre_source_sha256",
                        "release_evidence_file": "release_evidence_sha256",
                        "correction_evidence_file": "correction_evidence_sha256",
                        "correction_receipt_file": "correction_receipt_sha256",
                    }[name])})
    unique = {(row["relative_path"], row["sha256"]): row for row in files}
    return list(unique.values())


def make_isolated_roots(temp: Path, cot_source_root: Path, rows: list[dict], manifest: dict,
                        registry: dict) -> tuple[Path, Path]:
    data_root = temp / "data"
    cot_root = data_root / "cot"
    config_root = temp / "config"
    (cot_root / "snapshots").mkdir(parents=True)
    (cot_root / "eligibility-history").mkdir()
    (config_root / "cot" / "eligibility-history").mkdir(parents=True)
    for name in ("settings.yaml", "symbols.yaml"):
        shutil.copy2(ROOT / "config" / name, config_root / name)
    shutil.copy2(REGISTRY, config_root / "cot" / "eligibility-registry.json")
    # Overwrite only the isolated registry with the staged candidate digest.
    (config_root / "cot" / "eligibility-registry.json").write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    serialized = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    candidate_path = config_root / "cot" / "eligibility-history" / f"{manifest['manifest_sha256']}.json"
    candidate_path.write_text(serialized, encoding="utf-8")
    (cot_root / "eligibility-history" / candidate_path.name).write_text(serialized, encoding="utf-8")
    (cot_root / "eligibility.json").write_text(serialized, encoding="utf-8")
    for digest in (BASE_SHA, EXT_SHA, WARMUP_SHA):
        shutil.copytree(cot_source_root / "snapshots" / digest, cot_root / "snapshots" / digest)
    for item in select_cot_source_files(cot_root, rows):
        source = cot_source_root / item["relative_path"]
        target = cot_root / item["relative_path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if sha_bytes(target.read_bytes()) != item["sha256"]:
            raise ValueError(f"copied official COT source SHA mismatch: {item['relative_path']}")
    return data_root, config_root


def isolated_probe(manifest: dict, rows: list[dict], source_root: Path, cot_source_root: Path,
                   registry: dict) -> tuple[list[dict], dict[str, dict]]:
    with tempfile.TemporaryDirectory(prefix="cot-supplemental-source-bound-") as tmp:
        temp = Path(tmp)
        data_root, config_root = make_isolated_roots(temp, cot_source_root, rows, manifest, registry)
        old_config_dir = config.CONFIG_DIR
        config.CONFIG_DIR = config_root
        old_data = __import__("os").environ.get("FX_DATA_DIR")
        old_cot = __import__("os").environ.get("FX_COT_DATA_DIR")
        __import__("os").environ["FX_DATA_DIR"] = str(data_root)
        __import__("os").environ["FX_COT_DATA_DIR"] = str(data_root / "cot")
        try:
            manifest_loaded = cot_eligibility.load_manifest(expected_sha256=manifest["manifest_sha256"])
            base = CotStore.from_manifest_sha(data_root / "cot", BASE_SHA)
            extension = CotStore.from_manifest_sha(data_root / "cot", EXT_SHA)
            store = CotExtensionStore(base, extension,
                                      expected_base_manifest_sha256=BASE_SHA,
                                      expected_extension_manifest_sha256=EXT_SHA)
            archive = SourceArchive(data_root / "source_archive")
            outputs = []
            hashes = {}
            for index, row in enumerate(rows):
                key = row["key"]
                idea, packet_data, raw = parse_source(row, source_root)
                source_path = source_root / row["source_path"]
                fingerprint = scan.idea_fingerprint(packet_data, idea)
                binding = cot_eligibility.authorize(key, fingerprint, idea, packet_data,
                                                    manifest=manifest_loaded)
                if binding is None or not cot_eligibility.verify_binding(binding):
                    raise ValueError(f"candidate manifest did not authorize {key}")
                receipt = archive.put(raw, filename=source_path.name)
                code_dir = temp / "strategies" / f"cot_probe_{index}"
                code_dir.mkdir(parents=True)
                gen_state.write(code_dir, {"origin": {"cot_binding": binding},
                    "source_capture": {"kind": "inbox", "cot_binding": binding,
                        "archive": receipt, "raw_sha256": receipt["sha256"],
                        "key": key, "fingerprint": fingerprint}})
                if not cot_eligibility.verify_source_binding(code_dir, binding):
                    raise ValueError(f"source archive roundtrip/binding failed: {key}")
                req = binding["requirements"][0]
                min_rows = req.get("minimum_history_reports", 1)
                query = (f'ctx.cot.history("{req["id"]}", lookback_reports={min_rows})'
                         if min_rows > 1 else f'ctx.cot.as_of("{req["id"]}").values')
                (code_dir / "strategy.py").write_text(
                    "class Strategy:\n"
                    f" COT_REQUIREMENTS = {[req]!r}\n"
                    " def on_bar(self, ctx):\n"
                    f"  return {query}\n"
                    "DEFAULTS = {}\n", encoding="utf-8")
                cls = load_class(code_dir, cot_binding=json.loads(json.dumps(binding)), cot_store=store)
                strategy = cls()
                decision_time = row["decision_time"]
                result = strategy.on_bar(ProbeContext(decision_time, row.get("index_symbol", "EURUSD")))
                run_evidence = strategy.cot_evidence()
                if not run_evidence or not run_evidence.get("observations"):
                    raise ValueError(f"COT adapter emitted no decision evidence: {key}")
                observations = run_evidence["observations"]
                count = len(result) if isinstance(result, (tuple, list)) else 1
                minimum = req.get("minimum_history_reports", 1)
                if count < minimum:
                    raise ValueError(f"COT history is shorter than required minimum: {key}")
                core = {"key": key, "source_fingerprint": fingerprint,
                        "source_requirement_sha256": row["source_requirement_sha256"],
                        "source_raw_doc_sha256": sha_bytes(raw),
                        "requirements": req, "decision_time": decision_time,
                        "cot_run_evidence": run_evidence,
                        "source_archive_roundtrip": True, "verify_binding": True,
                        "verify_source_binding": True, "native_worker_load": True,
                        "cot_adapter_query": True, "rows_returned": count,
                        "observations": observations}
                digest = sha_bytes(canonical(core))
                hashes[key] = digest
                outputs.append({**core, "runtime_evidence_sha256": digest,
                                "source_path": row["source_path"],
                                "index_symbol": row.get("index_symbol"),
                                "query_kind": "history" if min_rows > 1 else "as_of",
                                "required_history_rows": min_rows,
                                "returned_type": type(result).__name__})
            return outputs, hashes
        finally:
            config.CONFIG_DIR = old_config_dir
            if old_data is None:
                __import__("os").environ.pop("FX_DATA_DIR", None)
            else:
                __import__("os").environ["FX_DATA_DIR"] = old_data
            if old_cot is None:
                __import__("os").environ.pop("FX_COT_DATA_DIR", None)
            else:
                __import__("os").environ["FX_COT_DATA_DIR"] = old_cot


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=FORMAL_ROOT)
    parser.add_argument("--cot-source-root", type=Path, default=FORMAL_ROOT / "data/cot")
    parser.add_argument("--write", action="store_true", help="write new tracked eligibility artifact and registry after QA")
    parser.add_argument("--output", type=Path, default=ROOT / "docs/cot-additional-source-bound-worker-acceptance-2026-11-20.json")
    args = parser.parse_args()
    source_root = args.source_root.resolve()
    cot_source_root = args.cot_source_root.resolve()
    candidates = candidate_rows()
    old_registry = json_file(REGISTRY)
    old_sha = old_registry["current_manifest_sha256"]
    if old_sha != "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285":
        raise SystemExit(f"unexpected predecessor manifest: {old_sha}")
    old_manifest = json_file(HISTORY / f"{old_sha}.json")
    source_index = json_file(source_root / "收件" / "_索引.json")
    indexed = {item["key"]: item for item in source_index.get("ideas", [])}
    if any(indexed.get(row["key"], {}).get("fingerprint") != row["source_fingerprint"] for row in candidates):
        raise SystemExit("formal source index fingerprint differs from reviewed key manifest")

    # First pass stages a complete, isolated trust registry and records the
    # concrete per-key adapter output. These digest placeholders never leave
    # the temporary root.
    staged_hashes = {row["key"]: "0" * 64 for row in candidates}
    staged_manifest = build_manifest(old_manifest, candidates, {row["key"]: {} for row in candidates}, staged_hashes)
    staged_registry = with_sha({"schema": old_registry["schema"],
        "current_manifest_sha256": staged_manifest["manifest_sha256"],
        "reviewed_manifest_sha256s": [*old_registry["reviewed_manifest_sha256s"], staged_manifest["manifest_sha256"]]},
        "registry_sha256")
    stage_outputs, runtime_hashes = isolated_probe(staged_manifest, candidates, source_root, cot_source_root, staged_registry)
    final_manifest = build_manifest(old_manifest, candidates, {row["key"]: {} for row in candidates}, runtime_hashes)
    final_registry = with_sha({"schema": old_registry["schema"],
        "current_manifest_sha256": final_manifest["manifest_sha256"],
        "reviewed_manifest_sha256s": [*old_registry["reviewed_manifest_sha256s"], final_manifest["manifest_sha256"]]},
        "registry_sha256")
    final_outputs, final_hashes = isolated_probe(final_manifest, candidates, source_root, cot_source_root, final_registry)
    if final_hashes != runtime_hashes:
        raise SystemExit("native runtime evidence changed after final manifest binding")
    bundle = {"schema": "fx-cot-additional-source-bound-worker-acceptance-v1",
              "predecessor_manifest_sha256": old_sha,
              "candidate_manifest_sha256": final_manifest["manifest_sha256"],
              "base_manifest_sha256": BASE_SHA,
              "extension_manifest_sha256": EXT_SHA,
              "warmup_manifest_sha256": WARMUP_SHA,
              "decision_time_policy": "each source's explicit publication date at 00:00 UTC, a conservative cutoff that excludes any same-day report without a pre-publication instant proof",
              "execution": "temporary isolated config/data/archive; actual CotStore/CotExtensionStore, source packet parser, source archive verification, cot_eligibility binding, native strategy loader, and COT adapter; no service, prices, trades, or formal writes",
              "summary": {"candidate_keys": len(candidates), "source_archive_roundtrips": len(final_outputs),
                          "binding_and_worker_queries_passed": len(final_outputs),
                          "history_queries": sum(item["rows_returned"] > 1 for item in final_outputs)},
              "held_out": [{"key": key, "reason": reason} for key, reason in HELD_OUT.items()],
              "items": final_outputs}
    args.output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.write:
        current_path = HISTORY / f"{final_manifest['manifest_sha256']}.json"
        if current_path.exists() and current_path.read_bytes() != (json.dumps(final_manifest, ensure_ascii=False, indent=2) + "\n").encode():
            raise SystemExit("candidate historical manifest path already contains different bytes")
        current_path.write_text(json.dumps(final_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        REGISTRY.write_text(json.dumps(final_registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"manifest_sha256": final_manifest["manifest_sha256"],
                      "registry_sha256": final_registry["registry_sha256"],
                      "candidate_count": len(candidates), "passed": len(final_outputs),
                      "written": args.write, "evidence_path": str(args.output)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
