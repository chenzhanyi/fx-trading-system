#!/usr/bin/env python3
"""Capture and compare paired-screen audit artifacts.

`capture-screen` is an explicit real-run operation. It calls the native scorer
with a cache-free injected runner and writes an isolated artifact plus, for a
remote run, the raw result envelope sidecar. It does not call the screening
coordinator or family/validation ledger.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, fields, replace
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys

SCRIPT_ROOT = Path(__file__).resolve().parents[1]
_AUDIT_SPEC = importlib.util.spec_from_file_location("paired_screen_audit", SCRIPT_ROOT / "src/fx/screen/audit.py")
_AUDIT = importlib.util.module_from_spec(_AUDIT_SPEC)
_AUDIT_SPEC.loader.exec_module(_AUDIT)
CAPTURE_SCHEMA = _AUDIT.CAPTURE_SCHEMA
canonical_json_bytes = _AUDIT.canonical_json_bytes
make_trade_audit = _AUDIT.make_trade_audit
validate_trade_audit = _AUDIT.validate_trade_audit


def _select_project(path: Path):
    project = path.resolve()
    source = str(project / "src")
    sys.path.insert(0, source)
    for name in tuple(sys.modules):
        if name == "fx" or name.startswith("fx."):
            del sys.modules[name]
    return project


CASE = {
    "code": "yt_itvdvr1ojxg_b435_i01", "version": 1, "symbol": "XAUUSD",
    "timeframe": "D1", "ruleset_id": "two_round_v2",
    "development": ["2015-01-01T00:00:00Z", "2024-01-01T00:00:00Z"],
    "sheet_sha256": "1559c7b358ad0bee31e026c9135a4b7cf13bd6e79bfdc0a4909f2b262d3eab26",
    "code_sha256": "cfd39a78a5a533c931138afa67b5683f5b104810d1e1ebec7223848a01050da3",
    "rules_raw_sha256": "41c8bb72fa5811a08e5a84da5ae5b04fabec82a3c1e1514755dc4a25853d5c6f",
    "rules_canonical_sha256": "a872809e263a52f7fb8fa7873f30869a130b599d642e0be7f977e6761fee1cfd",
}


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                                allow_nan=False).encode("utf-8") + b"\n")


def _market_manifest(spec) -> list[dict]:
    base = Path(spec.data_dir) / "m1" / spec.symbol
    years = []
    for year in spec.data_years():
        path = base / f"{year}.parquet"
        if not path.is_file():
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        years.append({"year": year, "sha256": digest, "size_bytes": path.stat().st_size})
    return years


def _validate_compact_projection(result: dict, audit: dict):
    from collections import Counter
    import pandas as pd

    def projection(row):
        return {"entry_time": pd.Timestamp(row["entry_time"]).tz_convert("UTC").isoformat(),
                "exit_time": pd.Timestamp(row["exit_time"]).tz_convert("UTC").isoformat(),
                "direction": row["direction"], "lots": float(row["lots"]),
                "size_factor": float(row.get("size_factor", 1.0)),
                "pnl_pips": float(row["pnl_pips"]), "pnl_usd": float(row["pnl_usd"]),
                "n_partials": len(row.get("partial_exits") or ()), "exit_reason": row["exit_reason"]}

    full_rows = audit["canonical_trades"]
    compact = result.get("trades")
    if not isinstance(compact, list) or len(compact) != len(full_rows):
        raise ValueError("complete trade audit count differs from scorer's native trade sequence")
    left = Counter(canonical_json_bytes(projection(row)) for row in full_rows)
    right = Counter(canonical_json_bytes(row) for row in compact)
    if left != right:
        raise ValueError("complete trade audit does not reproduce the native compact result projection")


def _source_record_check(score: dict, source: dict) -> dict:
    source_gates = json.loads(json.dumps(source.get("gates") or {}))
    official_a4 = source_gates.get("A4") or {}
    cohort = source.get("cohort") or {}
    cohort_id = cohort.get("cohort_id")
    metadata_fields = ("candidate", "reason", "cohort_id")
    metadata_values = {key: official_a4.get(key) for key in metadata_fields}
    cohort_check = {
        "gate_status_not_reached": official_a4.get("status") == "not_reached",
        "cohort_status_statistical_fail": cohort.get("status") == "statistical_fail",
        "candidate_false": metadata_values["candidate"] is False and cohort.get("candidate") is False,
        "reason_matches": metadata_values["reason"] == cohort.get("reason") == "統計門未通過",
        "cohort_id_matches": bool(cohort_id) and metadata_values["cohort_id"] == cohort_id,
        "null_selection_metadata": official_a4.get("selected_by") is None and official_a4.get("pearson") is None,
        "candidate_record_matches": source.get("candidate_passed") is False,
        "statistical_record_matches": (source.get("statistical_passed") is False
                                       and score.get("passed") is False),
    }
    for key in ("candidate", "reason", "cohort_id", "selected_by", "pearson"):
        official_a4.pop(key, None)
    score_source_fields = ("round1", "stopped_at", "passed", "first_round_passed",
                           "ranges", "weighting", "correlation_series", "rules_hash")
    checks = {field: {"matches": canonical_json_bytes(score.get(field)) ==
                      canonical_json_bytes(source.get(field))}
              for field in score_source_fields}
    checks["gates"] = {"matches": canonical_json_bytes(score.get("gates")) ==
                       canonical_json_bytes(source_gates)}
    source_lineage = {key: (source.get("lineage") or {}).get(key)
                      for key in ("family_id", "classification", "family_n", "ruleset_id", "rules_hash")}
    scored_lineage = {key: (score.get("lineage") or {}).get(key)
                      for key in ("family_id", "classification", "family_n", "ruleset_id", "rules_hash")}
    checks["lineage"] = {"matches": source_lineage == scored_lineage,
                         "source": source_lineage, "captured": scored_lineage}
    checks["post_cohort_metadata"] = {"matches": all(cohort_check.values()),
                                      "checks": cohort_check,
                                      "values": {"gate_status": official_a4.get("status"),
                                                 "cohort_status": cohort.get("status"),
                                                 **metadata_values}}
    checks["all_match"] = all(row["matches"] for row in checks.values())
    return checks


def capture_screen(args):
    """Run the native scorer with injected, cache-free execution and no coordinator writes."""
    project = _select_project(args.project_root)
    from fx.data import config
    from fx.screen import core, runs, v2
    from fx.stratgen.freeze import FREEZE_NAME
    from fx.screen.v2_rules import canonical_hash
    import pandas as pd

    record_path = args.n_record.resolve()
    source_bytes = record_path.read_bytes()
    source = json.loads(source_bytes)
    lineage = source.get("lineage") or {}
    family_n = lineage.get("family_n", source.get("family_n"))
    rules_snapshot = source.get("rules_snapshot") or {}
    if source.get("code") != CASE["code"] or source.get("version") != CASE["version"]:
        raise ValueError("N/rules source record is not the registered A9 strategy version")
    if source.get("symbol") != CASE["symbol"] or source.get("timeframe") != CASE["timeframe"]:
        raise ValueError("N/rules source record has the wrong symbol or timeframe")
    if lineage.get("classification") != "A" or type(family_n) is not int or family_n != 1:
        raise ValueError("source record must prove the existing A family N=1")
    raw_rules_path = project / "config" / "screen_v2.yaml"
    raw_rules_sha = hashlib.sha256(raw_rules_path.read_bytes()).hexdigest()
    if raw_rules_sha != CASE["rules_raw_sha256"]:
        raise ValueError("source project raw screen_v2.yaml SHA256 differs from the pre-registered file")
    if (source.get("rules_hash") != CASE["rules_canonical_sha256"] or
            rules_snapshot.get("rules_hash") != CASE["rules_canonical_sha256"] or
            canonical_hash(rules_snapshot.get("rules_config")) != CASE["rules_canonical_sha256"]):
        raise ValueError("source record canonical rules snapshot differs from pre-registered content")
    if (source.get("sheet_sha256"), source.get("code_sha256")) != (CASE["sheet_sha256"], CASE["code_sha256"]):
        raise ValueError("source record frozen strategy fingerprints differ from the pre-registered case")
    if rules_snapshot.get("ruleset_id") != CASE["ruleset_id"] or not isinstance(rules_snapshot.get("rules_config"), dict):
        raise ValueError("source record is missing the full frozen two-round rules snapshot")
    scorer_rules = {"ruleset_id": rules_snapshot["ruleset_id"], "enabled": True,
                    "config_sha256": rules_snapshot["rules_hash"], "mode": rules_snapshot.get("rules_mode", "v2"),
                    "config": rules_snapshot["rules_config"]}

    strategy_dir = project / "strategies" / CASE["code"]
    target = core.load_target(strategy_dir, config.symbols(), expected_version=CASE["version"],
                              expected_fingerprint=(CASE["sheet_sha256"], CASE["code_sha256"]))
    registered_range = source.get("ranges", {}).get("development")
    if not isinstance(registered_range, list) or len(registered_range) != 2 or any(
            pd.Timestamp(left) != pd.Timestamp(right)
            for left, right in zip(registered_range, CASE["development"])):
        raise ValueError("source record development interval differs from the registered half-open interval")
    ctx = core.make_ctx(data_dir=args.data_dir, cache_dir=None, workers=1, progress=lambda _line: None)
    ctx.cache_dir = None
    settings = config.settings()
    rules_submission = core.submission_snapshot(cfg=settings["screen"], segments=settings["segments"])
    if rules_submission.get("snapshot_sha256") != source.get("submission_snapshot_sha256"):
        raise ValueError("source record submission snapshot cannot be reconstructed from this project settings")
    ctx.screen_authorization = {"protocol": "fx-screen-a9-v1", "stage": "first_round",
                               "classification": "A", "warmup_days": int(ctx.warmup_days),
                               "rules_submission": rules_submission}
    a, b = (pd.Timestamp(x) for x in CASE["development"])
    interval_cfg = scorer_rules["config"]["intervals"]
    segments = {
        "tune": [a.isoformat(), b.isoformat()],
        "validate": [a.isoformat(), b.isoformat()],
        "holdout": [interval_cfg["holdout"]["start"], interval_cfg["holdout"]["end_exclusive"]],
    }
    ctx.segments = segments
    ctx.ranges = {"development": (a, b), "tune": (a, b), "validate": (a, b)}
    probe_spec = core._spec(ctx, target, "development", target.defaults, "data", None, 0.0, "A9 baseline")
    market_before = _market_manifest(probe_spec)
    market_years = {item["year"] for item in market_before}
    required_years = set(range(2015, 2024))
    if required_years - market_years:
        raise FileNotFoundError(f"required development market years missing: {sorted(required_years - market_years)}")

    if args.worker != "local":
        from fx.screen.remote import assigned_host
        host = assigned_host(args.worker)
        if host.market_cache_only is not True:
            raise ValueError("authorized home worker is not configured market_cache_only")

    captured_runs = {}
    raw_envelopes = {}

    def injected_runner(specs, *, workers=1, cache_dir=None, progress=None):
        if cache_dir is not None:
            raise RuntimeError("paired audit runner must not read or write the result cache")
        if captured_runs:
            raise RuntimeError("registered case advanced beyond A1; stop before running any later gate")
        upgraded = []
        for offset, spec in enumerate(specs, start=1):
            envelope_path = None
            if "audit_full_trades" in {field.name for field in fields(runs.RunSpec)}:
                changes = {"audit_full_trades": True}
                if args.worker != "local" and "audit_artifact_path" in {field.name for field in fields(runs.RunSpec)}:
                    envelope_path = args.output.with_name(f"{args.output.stem}-remote-{len(captured_runs) + offset:02d}.json")
                    if envelope_path.exists():
                        raise FileExistsError(f"raw remote result artifact already exists: {envelope_path}")
                    changes["audit_artifact_path"] = str(envelope_path)
                spec = replace(spec, **changes)
            upgraded.append(spec)
            if envelope_path is not None:
                raw_envelopes[id(spec)] = envelope_path
        if args.worker != "local":
            previous = os.environ.get("FX_SCREEN_WORKER")
            os.environ["FX_SCREEN_WORKER"] = args.worker
            try:
                results = runs.run_many(upgraded, workers=1, cache_dir=None, progress=lambda _line: None)
            finally:
                if previous is None:
                    os.environ.pop("FX_SCREEN_WORKER", None)
                else:
                    os.environ["FX_SCREEN_WORKER"] = previous
        else:
            import fx.backtest as backtest
            results = []
            for spec in upgraded:
                raw_trades = []
                native_run = backtest.run_backtest

                def tap_run(*call_args, **call_kwargs):
                    outcome = native_run(*call_args, **call_kwargs)
                    raw_trades.extend(outcome.trades)
                    return outcome

                backtest.run_backtest = tap_run
                try:
                    result = runs.execute(spec)
                finally:
                    backtest.run_backtest = native_run
                if "trade_audit" not in result:
                    result["trade_audit"] = make_trade_audit(raw_trades)
                audit = validate_trade_audit(result["trade_audit"])
                _validate_compact_projection(result, audit)
                result["cached"] = False
                results.append(result)
        if len(results) != len(upgraded):
            raise RuntimeError("runner returned an incomplete result list")
        for index, (spec, result) in enumerate(zip(upgraded, results)):
            audit = validate_trade_audit(result.get("trade_audit"))
            _validate_compact_projection(result, audit)
            key = f"run_{len(captured_runs) + index + 1:02d}"
            receipt = None
            envelope_path = raw_envelopes.get(id(spec))
            if envelope_path is not None:
                if not envelope_path.is_file():
                    raise RuntimeError("remote worker did not preserve the raw result envelope")
                body = envelope_path.read_bytes()
                proof = result.get("remote_evidence") or {}
                digest = hashlib.sha256(body).hexdigest()
                if (digest != proof.get("raw_envelope_sha256") or len(body) != proof.get("raw_envelope_bytes")
                        or digest != proof.get("result_sha256")):
                    raise RuntimeError("raw remote envelope does not match coordinator receipt")
                envelope = json.loads(body)
                if envelope.get("manifest_sha256") != proof.get("manifest_sha256"):
                    raise RuntimeError("raw remote envelope manifest identity does not match receipt")
                receipt = {"path": str(envelope_path), "sha256": digest, "bytes": len(body),
                           "manifest_sha256": proof["manifest_sha256"], "result_sha256": proof["result_sha256"]}
                raw_envelopes[key] = receipt
            captured_runs[key] = {"run_spec": {k: v for k, v in asdict(spec).items()
                                                if k not in ("code_dir", "data_dir", "label",
                                                             "audit_full_trades", "audit_artifact_path", "cacheable",
                                                             "screen_authorization")},
                                  "result": result, "trade_audit": audit,
                                  "remote_evidence": result.get("remote_evidence"),
                                  "raw_result_envelope": receipt}
        return results

    reservation = {"family_n": family_n, "family_id": lineage.get("family_id"),
                   "rules_hash": scorer_rules["config_sha256"], "ruleset_id": scorer_rules["ruleset_id"],
                   "request_fingerprint": lineage.get("request_fingerprint")}
    outcome = v2.screen_v2([target], ctx, config=scorer_rules["config"], family_n=family_n,
                           ruleset_snapshot=scorer_rules,
                           classifications={target.code: "A"},
                           family_ids={target.code: lineage.get("family_id")},
                           reservations={target.code: reservation},
                           run_many_fn=injected_runner, progress=lambda _line: None)
    if set(outcome) != {target.code}:
        raise RuntimeError("native A scorer did not produce exactly the requested case")
    score, _base_result = outcome[target.code]
    if score.get("gates", {}).get("A1", {}).get("status") != "fail":
        raise RuntimeError("observed A1 decision differs from registered early-stop case; stop for review")
    if any(score["gates"].get(key, {}).get("status") != "not_reached" for key in ("A2", "A3", "A4")):
        raise RuntimeError("expected A1 early-stop record has an unexpected later-gate state")
    source_check = _source_record_check(score, source)
    market_after = _market_manifest(core._spec(ctx, target, "development", target.defaults,
                                               "data", None, 0.0, "A9 baseline"))
    if market_before != market_after:
        raise RuntimeError("market cache SHA/size changed during the capture")
    frozen_bytes = (strategy_dir / FREEZE_NAME).read_bytes()
    freeze_sha = hashlib.sha256(frozen_bytes).hexdigest()
    capture = {
        "schema": CAPTURE_SCHEMA, "role": args.role,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "identity": {**CASE, "family_n": family_n, "family_id": lineage.get("family_id"),
                     "freeze_sha256": freeze_sha,
                     "system_sha256": core.system_sha256()["combined"],
                     "project_root": str(project), "source_record_sha256": hashlib.sha256(source_bytes).hexdigest()},
        "run_specs": {key: row["run_spec"] for key, row in captured_runs.items()},
        "market_files": {"mode": "market_cache_only", "files": market_after,
                         "requested_years": probe_spec.data_years(),
                         "missing_candidate_years": sorted(set(probe_spec.data_years()) -
                                                            {item["year"] for item in market_after})},
        "runs": {key: {"result": row["result"], "trade_audit": row["trade_audit"],
                       "remote_evidence": row["remote_evidence"],
                       "raw_result_envelope": row["raw_result_envelope"]}
                 for key, row in captured_runs.items()},
        "raw_remote_envelopes": {key: value for key, value in raw_envelopes.items()
                                  if isinstance(value, dict)},
        "gates": score["gates"],
        "score_summary": {key: score.get(key) for key in
                          ("gates", "round1", "stopped_at", "passed", "first_round_passed",
                           "ranges", "weighting", "correlation_series", "lineage", "rules_hash")},
        "score_record": score,
        "official_record_check": {"record_path": str(record_path),
                                  "source_record_sha256": hashlib.sha256(source_bytes).hexdigest(),
                                  "checks": source_check,
                                  "cohort_fields_excluded": ["cohort", "candidate_passed",
                                                             "statistical_passed", "family_id", "family_n",
                                                             "submission_request_id", "submission_snapshot_sha256"]},
        "post_cohort_metadata": source_check["post_cohort_metadata"]["values"],
        "score_record_sha256": hashlib.sha256(canonical_json_bytes(score)).hexdigest(),
        "source_record_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "notes": {"formal_ledger_written": False, "family_reservation_created": False,
                  "holdout_or_validation_run": False, "result_cache_used": False,
                  "market_cache_only": True,
                  "m1_payload_uploaded": (captured_runs.get("run_01", {}).get("remote_evidence") or {})
                  .get("m1_bytes_uploaded", 0 if args.worker == "local" else None)},
    }
    _write_json(args.output, capture)
    base = captured_runs["run_01"]["trade_audit"]
    print(json.dumps({"output": str(args.output), "role": args.role, "trade_count": base["trade_count"],
                      "trades_sha256": base["trades_sha256"], "family_n": family_n,
                      "gates": score["gates"]}, ensure_ascii=False))


def compare(args):
    captures = {role: _read_json(Path(path)) for role, path in
                (("before", args.before), ("after", args.after), ("home", args.home))}
    for role, capture in captures.items():
        _refresh_source_check(capture, role=role)
    expected_identity = {"code": CASE["code"], "version": CASE["version"],
                         "symbol": CASE["symbol"], "timeframe": CASE["timeframe"],
                         "ruleset_id": CASE["ruleset_id"], "development": CASE["development"],
                         "sheet_sha256": CASE["sheet_sha256"], "code_sha256": CASE["code_sha256"],
                         "rules_raw_sha256": CASE["rules_raw_sha256"],
                         "rules_canonical_sha256": CASE["rules_canonical_sha256"], "family_n": 1}
    for key, row in captures["home"].get("runs", {}).items():
        receipt = row.get("raw_result_envelope") or {}
        path = Path(receipt.get("path", ""))
        if not path.is_file():
            raise FileNotFoundError(f"raw home result envelope missing for {key}: {path}")
        body = path.read_bytes()
        proof = row.get("remote_evidence") or {}
        digest = hashlib.sha256(body).hexdigest()
        if (digest != receipt.get("sha256") or digest != proof.get("raw_envelope_sha256")
                or digest != proof.get("result_sha256") or len(body) != receipt.get("bytes")):
            raise ValueError(f"raw home result envelope receipt invalid for {key}")
        envelope = json.loads(body)
        if envelope.get("manifest_sha256") != proof.get("manifest_sha256"):
            raise ValueError(f"raw home result manifest mismatch for {key}")
        remote_result = envelope.get("result") or {}
        if (remote_result.get("trade_audit") != row.get("trade_audit") or
                remote_result.get("trades") != (row.get("result") or {}).get("trades")):
            raise ValueError(f"raw home result does not contain the captured trade evidence for {key}")
    report = _AUDIT.compare_captures(captures, expected_identity=expected_identity)
    _write_json(args.output, report)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    if not report["all_match"]:
        raise SystemExit(1)


def _refresh_source_check(capture: dict, *, role: str) -> None:
    score = capture.get("score_record")
    info = capture.get("official_record_check") or {}
    record_path = info.get("record_path")
    if not isinstance(score, dict) or not isinstance(record_path, str):
        raise ValueError(f"{role} capture is missing its scorer result or official record path")
    if hashlib.sha256(canonical_json_bytes(score)).hexdigest() != capture.get("score_record_sha256"):
        raise ValueError(f"{role} scorer record content hash is invalid")
    source_bytes = Path(record_path).read_bytes()
    digest = hashlib.sha256(source_bytes).hexdigest()
    expected = capture.get("source_record_sha256") or info.get("source_record_sha256")
    if digest != expected or info.get("source_record_sha256") != digest:
        raise ValueError(f"{role} official record changed after capture")
    source = json.loads(source_bytes)
    checks = _source_record_check(score, source)
    if not checks["all_match"]:
        raise ValueError(f"{role} native scorer differs from the official record: {checks}")
    capture["official_record_check"] = {**info, "checks": checks,
        "cohort_fields_excluded": ["cohort", "candidate_passed", "statistical_passed",
                                   "family_id", "family_n", "submission_request_id",
                                   "submission_snapshot_sha256"]}
    capture["post_cohort_metadata"] = checks["post_cohort_metadata"]["values"]


def verify_source(args):
    capture = _read_json(args.capture)
    _refresh_source_check(capture, role=capture.get("role", "capture"))
    _write_json(args.output, capture)
    print(json.dumps({"output": str(args.output), "source_record_sha256": capture["source_record_sha256"],
                      "post_cohort_metadata": capture["post_cohort_metadata"]}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    native = sub.add_parser("capture-screen", help="execute native A9 scorer with isolated evidence output")
    native.add_argument("--project-root", type=Path, required=True,
                        help="baseline git archive or the candidate project checkout")
    native.add_argument("--data-dir", type=Path, required=True,
                        help="existing local M1 cache root; only SHA/size manifests are written")
    native.add_argument("--n-record", type=Path, required=True,
                        help="read-only existing A9 篩選記錄.json supplying rules snapshot and family N")
    native.add_argument("--role", choices=("before", "after", "home"), required=True)
    native.add_argument("--worker", required=True, help="local or explicitly authorized home worker ID")
    native.add_argument("--output", type=Path, required=True, help="temporary audit artifact destination")
    native.set_defaults(func=capture_screen)
    cmp = sub.add_parser("compare", help="compare before/after/home captures")
    cmp.add_argument("--before", required=True)
    cmp.add_argument("--after", required=True)
    cmp.add_argument("--home", required=True)
    cmp.add_argument("--output", type=Path, required=True)
    cmp.set_defaults(func=compare)
    verify = sub.add_parser("verify-source", help="recheck a capture against its read-only official score record")
    verify.add_argument("--capture", type=Path, required=True)
    verify.add_argument("--output", type=Path, required=True,
                        help="write refreshed verification metadata without rerunning the strategy")
    verify.set_defaults(func=verify_source)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
