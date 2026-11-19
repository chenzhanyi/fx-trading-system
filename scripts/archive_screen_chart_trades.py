"""Persist verified compact trades from native cache without running strategies.

Future/holdout cache bodies are never opened: the small `spec` header is read
first and any interval ending after 2024-01-01 UTC is skipped.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from fx.data import config as data_config
from fx.screen import chart_history, core
from fx.screen.chart_compat import _canonical, _sha, canonical_compact_trades, manifest_sha256
from fx.screen.chart_trade_archive import (
    SOURCE_COMPATIBILITY_ARTIFACT,
    make_archive_entry,
    make_archive_manifest,
    make_trade_blob,
    publish_archive,
)

MAX_END = pd.Timestamp("2024-01-01T00:00:00Z")


def read_cache_spec_header(path: Path) -> dict | None:
    """Read only the JSON spec prefix; caller decides eligibility before body read."""
    with path.open("rb") as fh:
        marker = b'"spec":'
        matched = 0
        # Read the small envelope prefix one byte at a time so we never fetch
        # any result bytes for a future-dated cache entry.
        while matched < len(marker):
            char = fh.read(1)
            if not char:
                return None
            matched = matched + 1 if char == marker[matched:matched + 1] else (1 if char == marker[:1] else 0)
        first = b""
        while not first or first.isspace():
            first = fh.read(1)
            if not first:
                return None
        if first != b"{":
            return None
        buf = bytearray(first)
        stack = [ord("}")]
        in_string = escaped = False
        while stack:
            char = fh.read(1)
            if not char or len(buf) >= 256 * 1024:
                return None
            buf.extend(char)
            value = char[0]
            if in_string:
                if escaped:
                    escaped = False
                elif value == ord("\\"):
                    escaped = True
                elif value == ord('"'):
                    in_string = False
                continue
            if value == ord('"'):
                in_string = True
            elif value == ord("{"):
                stack.append(ord("}"))
            elif value == ord("["):
                stack.append(ord("]"))
            elif value in (ord("}"), ord("]")):
                if not stack or stack.pop() != value:
                    return None
    try:
        spec = json.loads(bytes(buf).decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    return spec if isinstance(spec, dict) else None


def _spec_years(spec: dict) -> list[int]:
    start = pd.Timestamp(spec["start"]) - pd.Timedelta(days=int(spec.get("warmup_days", 0)))
    end = pd.Timestamp(spec["end"]) - pd.Timedelta(minutes=1)
    if start.tzinfo is None or end.tzinfo is None or start >= MAX_END or end >= MAX_END:
        raise ValueError("cache interval or warmup reaches 2024")
    return list(range(start.year, end.year + 1))


def _market_files(spec: dict) -> list[dict]:
    years = _spec_years(spec)
    base = Path(spec["data_dir"]) / "m1" / spec["symbol"]
    result = []
    for year in years:
        if year >= 2024:
            raise ValueError("cache spec includes a market year at or after 2024")
        path = base / f"{year}.parquet"
        if not path.is_file():
            result.append({"year": year, "status": "missing", "sha256": None})
        else:
            result.append({"year": year, "status": "present", "sha256": _sha(path.read_bytes())})
    return result


def _record_period(record: dict) -> dict:
    period_id, _, (start, end), _ = chart_history._record_period(record)
    return {"id": period_id, "start": start.isoformat().replace("+00:00", "Z"),
            "end_exclusive": end.isoformat().replace("+00:00", "Z")}


def _cache_matches_spec(spec: dict, receipt: dict, record: dict, target, lots: float) -> bool:
    period = receipt["period"]
    try:
        if (spec.get("code") != receipt["code"] or
                spec.get("code_sha256") != receipt["code_sha256"] or
                spec.get("sheet_sha256") != receipt["sheet_sha256"] or
                spec.get("deps_combined") != (record.get("system_sha256") or {}).get("deps_combined") or
                spec.get("symbol") != record.get("symbol") or
                spec.get("timeframe") != record.get("timeframe") or
                spec.get("params") != target.defaults or
                spec.get("cost_mode") != "data" or spec.get("spread_pips") is not None or
                float(spec.get("slippage_pips", -1)) != 0.0 or
                float(spec.get("lots", -1)) != lots or
                pd.Timestamp(spec["start"]) != pd.Timestamp(period["start"]) or
                pd.Timestamp(spec["end"]) != pd.Timestamp(period["end_exclusive"]) or
                pd.Timestamp(spec["end"]) > MAX_END or
                not (pd.Timestamp(spec["start"]) - pd.Timedelta(days=int(spec.get("warmup_days", 0))) < MAX_END)):
            return False
        return _market_files(spec) == receipt["market_files"]
    except (KeyError, TypeError, ValueError, OSError):
        return False


def _verified_source(cache_root: Path, receipt: dict, record: dict, target,
                     symbol_spec: dict, lots: float) -> tuple[list[dict], str, str, str, dict]:
    matches = []
    for path in sorted(cache_root.rglob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        spec = read_cache_spec_header(path)
        if not spec or spec.get("code") != receipt["code"]:
            continue
        # The cache result is intentionally not read until its header has been
        # proven to describe a fully pre-2024 interval and exact pinned inputs.
        if not _cache_matches_spec(spec, receipt, record, target, lots):
            continue
        raw_cache = path.read_bytes()
        try:
            body = json.loads(raw_cache.decode("utf-8"))
        except (ValueError, UnicodeError):
            continue
        if body.get("spec") != spec or not isinstance(body.get("result"), dict):
            continue
        result = body["result"]
        try:
            trades = canonical_compact_trades(result.get("trades"))
            blob, _ = make_trade_blob(trades, receipt)
        except (TypeError, ValueError):
            continue
        if not chart_history._metrics_match(record, result, symbol_spec, lots):
            continue
        matches.append((blob, _sha(raw_cache), _sha(_canonical(spec)), trades, spec))
    if not matches:
        raise ValueError(f"{receipt['code']}: no exact native pre-2024 cache result matches the receipt")
    unique = {(blob, cache_sha, spec_sha) for blob, cache_sha, spec_sha, _, _ in matches}
    if len({blob for blob, _, _ in unique}) != 1:
        raise ValueError(f"{receipt['code']}: multiple exact cache results disagree")
    blob, cache_sha, spec_sha, trades, spec = sorted(matches, key=lambda row: (row[1], row[2]))[0]
    return trades, blob, cache_sha, spec_sha, spec


def build_archive(*, compatibility_path: Path, expected_compatibility_sha256: str,
                  strategies_root: Path, cache_root: Path, output_root: Path,
                  expected_count: int = 35) -> tuple[dict, Path]:
    compatibility_raw = compatibility_path.read_bytes()
    compatibility = json.loads(compatibility_raw.decode("utf-8"))
    if compatibility.get("manifest_sha256") != expected_compatibility_sha256 or manifest_sha256(compatibility) != expected_compatibility_sha256:
        raise ValueError("compatibility manifest SHA does not match the reviewed pin")
    if compatibility.get("schema") != "fx-screen-chart-compat-v1":
        raise ValueError("unexpected compatibility manifest schema")
    symbols = data_config.symbols()
    archive_entries, blobs = [], {}
    for receipt in compatibility["entries"]:
        code = receipt["code"]
        directory = strategies_root / code
        record_path = directory / core.RECORD_NAME
        freeze_path = directory / "凍結.json"
        if record_path.is_symlink() or freeze_path.is_symlink():
            raise ValueError(f"{code}: strategy evidence path is a symlink")
        record_raw, freeze_raw = record_path.read_bytes(), freeze_path.read_bytes()
        record = json.loads(record_raw.decode("utf-8"))
        # This is the requested legacy cohort: the original chart compatibility
        # manifest says which trades were verified, while absence of an original
        # submitted-work snapshot identifies the old records needing persistence.
        if record.get("submission_snapshot_sha256") is not None:
            continue
        if record.get("code") != code or record.get("version") != receipt.get("version"):
            raise ValueError(f"{code}: current record identity differs from sealed receipt")
        if _sha(freeze_raw) != receipt.get("freeze_sha256"):
            raise ValueError(f"{code}: freeze bytes differ from sealed receipt")
        if record.get("code_sha256") != receipt.get("code_sha256") or record.get("sheet_sha256") != receipt.get("sheet_sha256"):
            raise ValueError(f"{code}: code/sheet fingerprint differs from sealed receipt")
        if (record.get("system_sha256") or {}).get("combined") != receipt.get("old_system_sha256"):
            raise ValueError(f"{code}: original system fingerprint differs from sealed receipt")
        if _record_period(record) != receipt.get("period"):
            raise ValueError(f"{code}: recorded period differs from sealed receipt")
        target = core.load_target(directory, symbols, expected_version=record.get("version"),
                                  expected_fingerprint=(record.get("sheet_sha256"), record.get("code_sha256")))
        round1 = record.get("round1") or {}
        symbol_spec = round1.get("symbol_spec") or symbols.get(record.get("symbol"))
        if not isinstance(symbol_spec, dict):
            raise ValueError(f"{code}: no native symbol specification")
        lots = float(round1.get("expectancy_lots") or (record.get("config") or {}).get("lots") or 1.0)
        trades, blob, cache_sha, spec_sha, native_spec = _verified_source(cache_root, receipt, record, target, symbol_spec, lots)
        rel = f"trades/{code}.json"
        artifact_entry = make_archive_entry(receipt, record_sha256=_sha(record_raw),
                                            source_cache_sha256=cache_sha, source_spec_sha256=spec_sha,
                                            artifact=rel, artifact_sha256=_sha(blob),
                                            lots=native_spec["lots"], initial_balance=native_spec["initial_balance"])
        archive_entries.append(artifact_entry)
        blobs[rel] = blob
    if len(archive_entries) != expected_count:
        raise ValueError(f"expected {expected_count} legacy records, found {len(archive_entries)}")
    blobs[SOURCE_COMPATIBILITY_ARTIFACT] = compatibility_raw
    archive = make_archive_manifest(expected_compatibility_sha256, archive_entries,
                                    source_manifest_raw=compatibility_raw)
    final = publish_archive(output_root, archive, blobs)
    return archive, final


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compatibility-manifest", required=True, type=Path)
    parser.add_argument("--compatibility-sha256", required=True)
    parser.add_argument("--strategies", type=Path, default=data_config.ROOT / "strategies")
    parser.add_argument("--screen-cache", type=Path, default=data_config.ROOT / ".cache/screen")
    parser.add_argument("--output-root", type=Path,
                        default=data_config.ROOT / "data/reports/screen-chart-trades")
    parser.add_argument("--expected-count", type=int, default=35)
    args = parser.parse_args(argv)
    manifest, directory = build_archive(compatibility_path=args.compatibility_manifest,
                                        expected_compatibility_sha256=args.compatibility_sha256,
                                        strategies_root=args.strategies, cache_root=args.screen_cache,
                                        output_root=args.output_root, expected_count=args.expected_count)
    print(json.dumps({"archive_manifest_sha256": manifest["manifest_sha256"],
                      "source_compatibility_manifest_sha256": manifest["source_compatibility_manifest_sha256"],
                      "entry_count": len(manifest["entries"]), "archive_path": str(directory)},
                     ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
