#!/usr/bin/env python3
"""Reproduce the reviewed three-key COT source-binding worker acceptance.

All writes are confined to TemporaryDirectory. Source documents, frozen COT
snapshots, and official source files are read from the supplied roots.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tempfile
from pathlib import Path

import pandas as pd

from fx.data import config
from fx.data.cot import CotStore
from fx.data.cot_extension import CotExtensionStore
from fx.genflow import state as gen_state
from fx.inbox import extract, packet, scan
from fx.inbox.cot_eligibility import (
    PINNED_ELIGIBILITY_MANIFEST_SHA256,
    authorize,
    load_manifest,
    verify_binding,
    verify_source_binding,
)
from fx.inbox.ingest import SourceArchive
from fx.strategies.loader import load_class

BASE_SHA = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
EXTENSION_SHA = "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"
WARMUP_SHA = "afe25dc81cddf58d71c5d9a22c04fdde54d61f9ed4d0dc9d912fc11492c8774e"
KEYS = ("1q2OhsZVCBU:I01", "cV7jNJ9pOAw:I01", "i0obul0-TtM:I01")


class OneDecisionContext:
    symbol = "EURUSD"
    position = None

    def __init__(self, now: str):
        self.now = pd.Timestamp(now)

    def bars(self, *_args):
        return ()


def _copy_rel(source_root: Path, target_root: Path, relative: str) -> None:
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe COT source reference: {relative}")
    source = source_root / rel
    target = target_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        shutil.copy2(source, target)


def run(source_root: Path, cot_source_root: Path) -> list[dict]:
    repo_root = Path(__file__).resolve().parents[1]
    evidence = json.loads((repo_root / "docs/cot-key-specific-source-runtime-evidence-2026-11-20.json").read_text())
    evidence_by_key = {item["key"]: item for item in evidence["items"]}
    if set(evidence_by_key) != set(KEYS):
        raise AssertionError("source evidence key set changed")
    if PINNED_ELIGIBILITY_MANIFEST_SHA256 != "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285":
        raise AssertionError("this fixture is pinned to a different reviewed eligibility manifest")

    with tempfile.TemporaryDirectory(prefix="cot-source-bound-worker-") as tmp:
        temp_root = Path(tmp)
        data_root = temp_root / "data"
        cot_root = data_root / "cot"
        (cot_root / "snapshots").mkdir(parents=True)
        shutil.copy2(repo_root / "config/cot/eligibility-history" /
                     f"{PINNED_ELIGIBILITY_MANIFEST_SHA256}.json", cot_root / "eligibility.json")
        for digest in (BASE_SHA, EXTENSION_SHA, WARMUP_SHA):
            shutil.copytree(cot_source_root / "snapshots" / digest,
                            cot_root / "snapshots" / digest)

        # Copy only official files needed by the report rows exercised below.
        selected_dates: dict[tuple[str, str, str, str], set[str]] = {}
        for item in evidence_by_key.values():
            observations = item["actual_cot_api_observations"]
            first = observations[0]
            identity = (first["market_code"], first["report_type"], first["series"], first["category"])
            dates = selected_dates.setdefault(identity, set())
            for row in observations:
                dates.add(row["report_date"])
                if row.get("previous_report_date"):
                    dates.add(row["previous_report_date"])
        for digest in (BASE_SHA, WARMUP_SHA):
            manifest = json.loads((cot_source_root / "snapshots" / digest / "manifest.json").read_text())
            for row in manifest["observations"]:
                identity = (row.get("market_code"), row.get("report_type"), row.get("series"))
                selected = any(
                    selected_identity[:3] == identity
                    and selected_identity[3] in (row.get("categories") or {})
                    and row.get("report_date") in dates
                    for selected_identity, dates in selected_dates.items())
                if not selected:
                    continue
                for name in ("source_file", "release_evidence_file", "pre_source_file"):
                    if row.get(name):
                        _copy_rel(cot_source_root, cot_root, row[name])

        old_data_dir, old_cot_dir = config.data_dir, config.cot_data_dir
        config.data_dir = lambda: data_root
        config.cot_data_dir = lambda: cot_root
        try:
            manifest = load_manifest(expected_sha256=PINNED_ELIGIBILITY_MANIFEST_SHA256)
            base = CotStore.from_manifest_sha(cot_root, BASE_SHA)
            extension = CotStore.from_manifest_sha(cot_root, EXTENSION_SHA)
            store = CotExtensionStore(
                base, extension,
                expected_base_manifest_sha256=BASE_SHA,
                expected_extension_manifest_sha256=EXTENSION_SHA,
            )
            archive = SourceArchive(data_root / "source_archive")
            results = []
            for index, key in enumerate(KEYS):
                evidence_item = evidence_by_key[key]
                source_path = source_root / evidence_item["source_path"]
                raw = source_path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != evidence_item["source_raw_doc_sha256"]:
                    raise AssertionError(f"raw source digest changed: {key}")
                parsed = packet.parse(extract.extract_bytes(raw, ".docx"))
                idea_id = key.rsplit(":", 1)[1]
                matches = [row for row in parsed.get("ideas", []) if row.get("id") == idea_id]
                if len(matches) != 1:
                    raise AssertionError(f"source idea missing or duplicated: {key}")
                idea = matches[0]
                fingerprint = scan.idea_fingerprint(parsed, idea)
                if fingerprint != evidence_item["source_fingerprint"]:
                    raise AssertionError(f"source fingerprint changed: {key}")
                binding = authorize(key, fingerprint, idea, parsed, manifest=manifest)
                if binding is None or not verify_binding(binding):
                    raise AssertionError(f"source is not authorized by current reviewed manifest: {key}")
                expected_warmup = key in ("1q2OhsZVCBU:I01", "i0obul0-TtM:I01")
                if bool(binding.get("cot_warmup_manifest_sha256")) != expected_warmup:
                    raise AssertionError(f"unexpected warmup binding: {key}")

                receipt = archive.put(raw, filename=source_path.name)
                code = f"cot_probe_{index}"
                code_dir = temp_root / "strategies" / code
                code_dir.mkdir(parents=True)
                gen_state.write(code_dir, {
                    "origin": {"cot_binding": binding},
                    "source_capture": {
                        "kind": "inbox", "cot_binding": binding, "archive": receipt,
                        "raw_sha256": receipt["sha256"], "key": key,
                        "fingerprint": fingerprint,
                    },
                })
                if not verify_source_binding(code_dir, binding):
                    raise AssertionError(f"persisted source binding failed: {key}")

                requirement = binding["requirements"][0]
                alias = requirement["id"]
                minimum = requirement.get("minimum_history_reports", 1)
                query = (f'ctx.cot.history("{alias}", lookback_reports={minimum})'
                         if minimum > 1 else f'ctx.cot.as_of("{alias}").values')
                (code_dir / "strategy.py").write_text(
                    "class Strategy:\n"
                    f" COT_REQUIREMENTS = {binding['requirements']!r}\n"
                    " def on_bar(self, ctx):\n"
                    f"  return {query}\n"
                    "DEFAULTS = {}\n",
                    encoding="utf-8",
                )
                bound_class = load_class(
                    code_dir, cot_binding=json.loads(json.dumps(binding)), cot_store=store)
                result = bound_class().on_bar(OneDecisionContext(evidence_item["decision_time"]))
                count = len(result) if isinstance(result, tuple) else 1
                if count != evidence_item["history_observations_returned"]:
                    raise AssertionError(f"COT query count differs from reviewed evidence: {key}")
                results.append({"key": key, "source_binding": True, "worker_load": True,
                                "query_count": count,
                                "warmup_bound": expected_warmup})
            return results
        finally:
            config.data_dir, config.cot_data_dir = old_data_dir, old_cot_dir


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="root containing the original 收件 files")
    parser.add_argument("--cot-data-root", type=Path,
                        help="read-only data/cot root; defaults to --source-root/data/cot")
    args = parser.parse_args()
    results = run(args.source_root.resolve(),
                   (args.cot_data_root or args.source_root / "data/cot").resolve())
    print(json.dumps({"manifest_sha256": PINNED_ELIGIBILITY_MANIFEST_SHA256,
                      "results": results}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
