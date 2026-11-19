"""Durable compact trade archives for verified pre-2024 screen records.

The archive stores existing native cache output; it never runs an engine. Each
blob is bound to a sealed chart-compatibility receipt and its cache/record
fingerprints so deleting the disposable screen cache does not destroy the
trade sequence needed for a chart.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from pathlib import Path

from .chart_compat import (
    COMPACT_CANONICALIZATION,
    COMPACT_TRADE_SCHEMA,
    _canonical,
    _sha,
    canonical_compact_trades,
    manifest_sha256 as compatibility_manifest_digest,
)

SCHEMA = "fx-screen-chart-trade-archive-v1"
MAX_END = "2024-01-01T00:00:00Z"
# Sealed against the reviewed 48-entry compact compatibility receipt and the
# durable native-cache archive under <data_dir>/reports/screen-chart-trades/.
PINNED_ARCHIVE_MANIFEST_SHA256 = "e419bc3f0f1c2532a236c4bf1ee97c8b080c7a384e3c7362835150561c5b67c7"
PINNED_COMPATIBILITY_MANIFEST_SHA256 = "a7b0178df267e85cd4dded4b711689e68df18db33829e515c2baaf512d0f930e"
_CODE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
SOURCE_COMPATIBILITY_ARTIFACT = "provenance/source-compatibility-manifest.json"


def pinned_archive_root(data_root: str | Path) -> Path:
    return Path(data_root) / "reports" / "screen-chart-trades" / PINNED_ARCHIVE_MANIFEST_SHA256


def archive_manifest_sha256(manifest: dict) -> str:
    body = dict(manifest)
    body.pop("manifest_sha256", None)
    return _sha(_canonical(body))


def _validate_identity(entry: dict) -> None:
    if entry.get("trade_schema") != COMPACT_TRADE_SCHEMA:
        raise ValueError("only verified compact native trades can be archived")
    if entry.get("trade_canonicalization") != COMPACT_CANONICALIZATION:
        raise ValueError("compatibility receipt uses an unsupported trade canonicalization")
    period = entry.get("period")
    if not isinstance(period, dict) or not period.get("start") or not period.get("end_exclusive"):
        raise ValueError("compatibility receipt has no exact interval")
    import pandas as pd
    start, end = (pd.Timestamp(period[k]) for k in ("start", "end_exclusive"))
    if start.tzinfo is None or end.tzinfo is None or start >= end or end > pd.Timestamp(MAX_END):
        raise ValueError("trade archive accepts only complete intervals ending before 2024")
    for item in entry.get("market_files", []):
        if int(item.get("year", 0)) >= 2024:
            raise ValueError("compatibility receipt includes a 2024-or-later market file")


def make_trade_blob(trades: list[dict], compatibility_entry: dict) -> tuple[bytes, list[dict]]:
    """Canonicalize and verify rows against one already sealed compatibility entry."""
    _validate_identity(compatibility_entry)
    rows = canonical_compact_trades(trades)
    import pandas as pd
    start = pd.Timestamp(compatibility_entry["period"]["start"])
    end = pd.Timestamp(compatibility_entry["period"]["end_exclusive"])
    cap = pd.Timestamp(MAX_END)
    for row in rows:
        entry_time, exit_time = pd.Timestamp(row["entry_time"]), pd.Timestamp(row["exit_time"])
        end_close = exit_time == end and row.get("exit_reason") == "end_of_data"
        if not (start <= entry_time < end and start <= exit_time <= end and
                (exit_time < end or end_close) and entry_time < cap and exit_time <= cap):
            raise ValueError("trade lies outside the verified pre-2024 interval")
    raw = _canonical(rows)
    if len(rows) != compatibility_entry.get("trade_count") or _sha(raw) != compatibility_entry.get("trades_sha256"):
        raise ValueError("native compact trade SHA/count does not match compatibility receipt")
    return raw, rows


def make_archive_entry(compatibility_entry: dict, *, record_sha256: str,
                       source_cache_sha256: str, source_spec_sha256: str,
                       artifact: str, artifact_sha256: str,
                       lots: float, initial_balance: float) -> dict:
    """Copy identity fields verbatim; add only provenance for the durable blob."""
    _validate_identity(compatibility_entry)
    if not _CODE.fullmatch(compatibility_entry.get("code", "")):
        raise ValueError("unsafe strategy code for archive")
    result = dict(compatibility_entry)
    lots, initial_balance = float(lots), float(initial_balance)
    if not math.isfinite(lots) or lots <= 0 or not math.isfinite(initial_balance) or initial_balance <= 0:
        raise ValueError("native cache lots/initial balance are invalid")
    result.update({"record_sha256": record_sha256,
                   "source_cache_sha256": source_cache_sha256,
                   "source_spec_sha256": source_spec_sha256,
                   "lots": lots, "initial_balance": initial_balance,
                   "artifact": artifact,
                   "artifact_sha256": artifact_sha256})
    return result


def make_archive_manifest(source_compatibility_manifest_sha256: str,
                          entries: list[dict], *, source_manifest_raw: bytes) -> dict:
    if not re.fullmatch(r"[0-9a-f]{64}", source_compatibility_manifest_sha256 or ""):
        raise ValueError("source compatibility manifest SHA-256 is invalid")
    codes = [entry.get("code") for entry in entries]
    if not entries or len(codes) != len(set(codes)):
        raise ValueError("archive must contain unique, non-empty entries")
    source_manifest = json.loads(source_manifest_raw.decode("utf-8"))
    if (not isinstance(source_manifest, dict) or source_manifest.get("schema") != "fx-screen-chart-compat-v1" or
            compatibility_manifest_digest(source_manifest) != source_compatibility_manifest_sha256 or
            source_manifest.get("manifest_sha256") != source_compatibility_manifest_sha256):
        raise ValueError("embedded compatibility manifest does not match its sealed SHA")
    body = {"schema": SCHEMA,
            "source_compatibility_manifest_sha256": source_compatibility_manifest_sha256,
            "source_compatibility_artifact": SOURCE_COMPATIBILITY_ARTIFACT,
            "source_compatibility_artifact_sha256": _sha(source_manifest_raw),
            "entries": entries}
    return {**body, "manifest_sha256": archive_manifest_sha256(body)}


def validate_archive_manifest(manifest: dict, *, expected_archive_sha256: str | None = None,
                              expected_compatibility_sha256: str | None = None) -> None:
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise ValueError("unsupported trade archive manifest")
    digest = archive_manifest_sha256(manifest)
    if manifest.get("manifest_sha256") != digest or (expected_archive_sha256 and digest != expected_archive_sha256):
        raise ValueError("trade archive manifest SHA mismatch")
    source_sha = manifest.get("source_compatibility_manifest_sha256")
    if (not re.fullmatch(r"[0-9a-f]{64}", source_sha or "") or
            (expected_compatibility_sha256 and source_sha != expected_compatibility_sha256)):
        raise ValueError("trade archive is bound to another compatibility manifest")
    if (manifest.get("source_compatibility_artifact") != SOURCE_COMPATIBILITY_ARTIFACT or
            not re.fullmatch(r"[0-9a-f]{64}", manifest.get("source_compatibility_artifact_sha256") or "")):
        raise ValueError("trade archive lacks its source manifest copy")
    entries = manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("trade archive has no entries")
    seen = set()
    for entry in entries:
        _validate_identity(entry)
        code = entry.get("code")
        if not _CODE.fullmatch(code or "") or code in seen:
            raise ValueError("invalid or duplicate trade archive code")
        seen.add(code)
        rel = entry.get("artifact")
        if rel != f"trades/{code}.json":
            raise ValueError("trade archive artifact path is not canonical")
        for field in ("artifact_sha256", "record_sha256", "source_cache_sha256", "source_spec_sha256"):
            if not re.fullmatch(r"[0-9a-f]{64}", entry.get(field) or ""):
                raise ValueError(f"invalid archive provenance field: {field}")
        if (not isinstance(entry.get("lots"), (int, float)) or not math.isfinite(entry["lots"]) or entry["lots"] <= 0 or
                not isinstance(entry.get("initial_balance"), (int, float)) or not math.isfinite(entry["initial_balance"]) or
                entry["initial_balance"] <= 0):
            raise ValueError("archive entry has invalid native lots/initial balance")


def load_archived_entry(root: str | Path, *, archive_manifest_sha256: str,
                        compatibility_manifest_sha256: str, code: str,
                        expected_identity: dict | None = None) -> tuple[dict, list[dict]]:
    """Load one entry and its trades after validating immutable pins and bytes."""
    root = Path(root)
    if root.is_symlink():
        raise ValueError("archive root cannot be a symlink")
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("trade archive manifest is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_archive_manifest(manifest, expected_archive_sha256=archive_manifest_sha256,
                              expected_compatibility_sha256=compatibility_manifest_sha256)
    matches = [item for item in manifest["entries"] if item.get("code") == code]
    if len(matches) != 1:
        raise ValueError("trade archive has no unique entry for this code")
    entry = matches[0]
    source_path = root / SOURCE_COMPATIBILITY_ARTIFACT
    if ((root / "provenance").is_symlink() or source_path.is_symlink() or not source_path.is_file() or
            source_path.resolve().parent != (root / "provenance").resolve()):
        raise ValueError("source compatibility manifest copy is missing")
    source_raw = source_path.read_bytes()
    if _sha(source_raw) != manifest["source_compatibility_artifact_sha256"]:
        raise ValueError("source compatibility manifest copy SHA mismatch")
    source_manifest = json.loads(source_raw.decode("utf-8"))
    if (source_manifest.get("manifest_sha256") != compatibility_manifest_sha256 or
            compatibility_manifest_digest(source_manifest) != compatibility_manifest_sha256):
        raise ValueError("source compatibility manifest copy is invalid")
    source_matches = [item for item in source_manifest.get("entries", [])
                      if isinstance(item, dict) and item.get("code") == code]
    if len(source_matches) != 1:
        raise ValueError("source compatibility manifest has no unique code receipt")
    extras = {"record_sha256", "source_cache_sha256", "source_spec_sha256", "lots",
              "initial_balance", "artifact", "artifact_sha256"}
    if {k: v for k, v in entry.items() if k not in extras} != source_matches[0]:
        raise ValueError("archive entry differs from its embedded compatibility receipt")
    if expected_identity:
        for key, value in expected_identity.items():
            if entry.get(key) != value:
                raise ValueError(f"trade archive identity mismatch: {key}")
    path = root / entry["artifact"]
    if ((root / "trades").is_symlink() or path.is_symlink() or not path.is_file() or
            path.resolve().parent != (root / "trades").resolve()):
        raise ValueError("trade archive blob path is invalid")
    raw = path.read_bytes()
    if _sha(raw) != entry["artifact_sha256"]:
        raise ValueError("trade archive blob SHA mismatch")
    rows = json.loads(raw.decode("utf-8"))
    canonical = canonical_compact_trades(rows)
    if rows != canonical or _sha(_canonical(canonical)) != entry.get("trades_sha256") or len(canonical) != entry.get("trade_count"):
        raise ValueError("archived trades do not match pinned compact sequence")
    _validate_identity(entry)
    import pandas as pd
    cap = pd.Timestamp(MAX_END)
    if any(pd.Timestamp(row[k]) >= cap for row in canonical for k in ("entry_time", "exit_time")):
        raise ValueError("archive contains a trade timestamp in 2024 or later")
    return entry, canonical


def load_archived_trades(root: str | Path, *, archive_manifest_sha256: str,
                         compatibility_manifest_sha256: str, code: str,
                         expected_identity: dict | None = None) -> list[dict]:
    """Convenience API for callers that need only the compact trade rows."""
    _, trades = load_archived_entry(root, archive_manifest_sha256=archive_manifest_sha256,
                                    compatibility_manifest_sha256=compatibility_manifest_sha256,
                                    code=code, expected_identity=expected_identity)
    return trades


def publish_archive(root: str | Path, manifest: dict, blobs: dict[str, bytes]) -> Path:
    """Atomically publish a content-addressed archive, refusing conflicting bytes."""
    validate_archive_manifest(manifest)
    expected_blobs = {entry["artifact"]: entry["artifact_sha256"] for entry in manifest["entries"]}
    expected_blobs[manifest["source_compatibility_artifact"]] = manifest["source_compatibility_artifact_sha256"]
    if set(blobs) != set(expected_blobs) or any(_sha(raw) != expected_blobs[rel] for rel, raw in blobs.items()):
        raise ValueError("archive blob set/SHA does not match manifest")
    root = Path(root)
    if root.is_symlink():
        raise ValueError("archive parent cannot be a symlink")
    final = root / manifest["manifest_sha256"]
    root.mkdir(parents=True, exist_ok=True)
    if final.exists():
        existing = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
        validate_archive_manifest(existing, expected_archive_sha256=manifest["manifest_sha256"])
        for rel, raw in blobs.items():
            path = final / rel
            if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
                raise ValueError("existing content-addressed archive differs")
        return final
    stage = Path(tempfile.mkdtemp(prefix=".chart-trades-", dir=root))
    try:
        (stage / "trades").mkdir()
        (stage / "provenance").mkdir()
        for rel, raw in blobs.items():
            if not (rel.startswith("trades/") or rel == SOURCE_COMPATIBILITY_ARTIFACT):
                raise ValueError("invalid archive blob path")
            path = stage / rel
            path.write_bytes(raw)
            with path.open("rb") as fh:
                os.fsync(fh.fileno())
        manifest_path = stage / "manifest.json"
        manifest_path.write_bytes(_canonical(manifest) + b"\n")
        with manifest_path.open("rb") as fh:
            os.fsync(fh.fileno())
        try:
            os.rename(stage, final)
        except FileExistsError:
            shutil.rmtree(stage)
            return publish_archive(root, manifest, blobs)
        return final
    except BaseException:
        if stage.exists():
            shutil.rmtree(stage)
        raise
