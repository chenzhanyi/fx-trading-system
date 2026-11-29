"""Durable, review-only intake for externally generated research packages.

Nothing in this module executes an uploaded rule or grants it trust. Uploaded
files are retained as evidence, and the only generated rule output is a draft.
"""
from __future__ import annotations

import csv
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shutil
import tempfile
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from ..backtest.compare_basis import compare_bases, derive_comparison_basis
from ..backtest.segments import segment_range
from ..stratgen.sheet import SHEET_NAME


class IntakeError(ValueError):
    """Invalid request, with a stable machine-readable ``code``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.status = 400


_TYPES = {"rule", "notes", "fx-research-trades", "fx-research-trades v1", "fx-next-v1", "fx-round-trades-manifest"}
_RESEARCH_TYPES = {"fx-research-trades", "fx-research-trades v1"}
_FX_NEXT_TYPES = {"fx-next-v1"}
_FX_ROUND_MANIFEST_TYPES = {"fx-round-trades-manifest"}
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RECORD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_BLOCK_WORDS = ("stage2", "holdout", "shadow", "account", "留出", "保留段", "影子", "帳戶", "账户",
                "階段二", "第二階段", "第二段", "第2段")
# Every non-ASCII marker from _BLOCK_WORDS (plus simplified-Chinese forms) is matched as a substring
# in row values, so row scanning is never weaker than header/metadata scanning.
_CJK_BLOCK_WORDS = tuple(dict.fromkeys([w for w in _BLOCK_WORDS if not w.isascii()] + ["阶段二", "第二阶段"]))
_WIDTH_TRANSLATION = {0xFF01 + offset: chr(0x21 + offset) for offset in range(94)} | {0x3000: " "}
_DECLARATION_FIELDS = {"stage", "segment", "dataset", "partition", "mode", "artifact", "artifacttype",
                       "type", "kind", "status", "state", "scope", "cohort"}
_SCOPE_COLUMNS = {"stage", "segment", "dataset", "partition", "artifacttype", "scope", "cohort"}
_APPROVAL_FLAGS = {"approved", "isapproved", "frozen", "isfrozen", "verified", "isverified", "status",
                   "state", "已凍結", "已核准", "已批准", "狀態"}
_SUMMARY_FIELDS = ("id", "external_id", "source_system", "received_at", "status", "disposition",
                   "conflicts_with", "package_sha256")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _safe_filename(name: Any) -> str:
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise IntakeError("invalid_filename", "file name must be a plain filename")
    if "/" in name or "\\" in name or "\x00" in name or Path(name).is_absolute() or ":" in name:
        raise IntakeError("invalid_filename", "nested, absolute, or platform-specific paths are not allowed")
    if any(ord(ch) < 32 for ch in name):
        raise IntakeError("invalid_filename", "control characters are not allowed in file names")
    try: encoded_name = name.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc: raise IntakeError("invalid_filename", "filename is not valid Unicode") from exc
    if len(encoded_name) > 255:
        raise IntakeError("invalid_filename", "filename exceeds 255 UTF-8 bytes")
    return name


def _label(value: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def _blocked_word(value: str) -> bool:
    normalized = _label(value)
    return any(word in normalized for word in _BLOCK_WORDS)


def _blocked_row_value(value: str) -> bool:
    # English markers are complete tokens. Fold fullwidth ASCII and ideographic
    # spaces explicitly so compatibility characters like superscript ² do not
    # become a stage-2 marker.
    normalized = str(value).translate(_WIDTH_TRANSLATION).lower()
    tokens = re.findall(r"[^\W_]+", normalized)
    if any(token in {"holdout", "shadow", "account"} for token in tokens):
        return True
    if "stage2" in tokens or any(a == "stage" and b == "2" for a, b in zip(tokens, tokens[1:])):
        return True
    compact = re.sub(r"\s+", "", normalized)
    return any(word in compact for word in _CJK_BLOCK_WORDS)


def _blocked_metadata(key: str, value: Any) -> bool:
    label = _label(key)
    return (_blocked_word(key) or
            label in _DECLARATION_FIELDS and isinstance(value, str) and _blocked_word(value) or
            label == "stage" and (value == "2" or type(value) is int and value == 2))


def _has_blocked_fields(obj: Any) -> bool:
    pending = [obj]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(_blocked_metadata(key, value) for key, value in item.items()):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _approval_flag(key: str) -> bool:
    label = _label(key)
    return label in _APPROVAL_FLAGS or any(word in label for word in ("approval", "freeze", "frozen", "approved"))


def _strip_flags(value: Any, flags: list[dict], path: str) -> Any:
    if isinstance(value, list):
        return [_strip_flags(item, flags, f"{path}[{i}]") for i, item in enumerate(value)]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        field = f"{path}.{key}"
        if _approval_flag(key):
            flag = {"field": field, "effect": "ignored"}
            if item is None or isinstance(item, (str, bool, int, float)):
                flag["value"] = item
            flags.append(flag)
        else:
            result[key] = _strip_flags(item, flags, field)
    return result


def _json_flags(text: str, *, research: bool = False) -> set[str]:
    try:
        # Keep object pairs intact so duplicate keys cannot hide restricted
        # names. Research trade values are checked by the row token matcher;
        # declaration metadata outside the trades array keeps legacy rules.
        root = json.loads(text, object_pairs_hook=tuple)
        def blocked(value, *, in_trade_row=False):
            pending = [value]
            while pending:
                node = pending.pop()
                if isinstance(node, tuple):
                    for key, item in node:
                        if in_trade_row:
                            if _blocked_word(str(key)):
                                return True
                        elif _blocked_metadata(str(key), item):
                            return True
                        pending.append(item)
                elif isinstance(node, list):
                    pending.extend(node)
            return False

        if research and isinstance(root, list):
            restricted = blocked(root, in_trade_row=True)
        elif research and isinstance(root, tuple):
            restricted = False
            for key, value in root:
                if key == "trades" and isinstance(value, list):
                    restricted = blocked(value, in_trade_row=True)
                else:
                    restricted = blocked(((key, value),))
                if restricted:
                    break
        else:
            restricted = blocked(root)
        return {"blocked_field"} if restricted else set()
    except (ValueError, RecursionError):
        return set()


def _yaml_flags(text: str) -> set[str]:
    try:
        if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)) for token in yaml.scan(text)):
            return {"unsafe_yaml_alias"}
        # Use the syntax tree to inspect names and declarations without loading rule values.
        pending = [yaml.compose(text, Loader=yaml.SafeLoader)]
        while pending:
            node = pending.pop()
            if isinstance(node, yaml.nodes.MappingNode):
                for key, value in node.value:
                    if isinstance(key, yaml.nodes.ScalarNode) and _blocked_metadata(
                            key.value, value.value if isinstance(value, yaml.nodes.ScalarNode) else None):
                        return {"blocked_field"}
                    pending.append(value)
            elif isinstance(node, yaml.nodes.SequenceNode):
                pending.extend(node.value)
    except (yaml.YAMLError, RecursionError):
        return set()
    return set()


def _json_safe_document(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        return False
    if isinstance(value, dict):
        return all(isinstance(key, str) and _json_safe_document(key, depth + 1)
                   and _json_safe_document(item, depth + 1) for key, item in value.items())
    if isinstance(value, list):
        return all(_json_safe_document(item, depth + 1) for item in value)
    if isinstance(value, str):
        return not any(0xD800 <= ord(character) <= 0xDFFF for character in value)
    return value is None or isinstance(value, (bool, int)) or isinstance(value, float) and math.isfinite(value)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate mapping key")
        result[key] = value
    return result


class _IntakeYamlLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return _unique_object(self.construct_pairs(node, deep=deep))


_IntakeYamlLoader.add_constructor("tag:yaml.org,2002:timestamp", _IntakeYamlLoader.construct_scalar)


def _csv_flags(text: str) -> set[str]:
    flags: set[str] = set()
    try:
        header = next(csv.reader(io.StringIO(text)), [])
        if any(_blocked_word(str(cell)) for cell in header):
            flags.add("blocked_header")
        if any(_label(cell) in _SCOPE_COLUMNS for cell in header):
            flags.add("unverified_scope_header")
    except (csv.Error, StopIteration):
        pass
    return flags


def _research_scope_rows(name: str, text: str) -> list[int]:
    """Find research rows explicitly labeled as restricted data, before flag stripping."""
    def row_blocked(pairs) -> bool:
        pending = list(pairs)
        while pending:
            key, value = pending.pop()
            if isinstance(value, str) and _blocked_row_value(value):
                return True
            if _label(str(key)) == "stage" and (value == "2" or type(value) is int and value == 2):
                return True
            if isinstance(value, tuple):
                pending.extend(value)
            elif isinstance(value, list):
                pending.extend((key, item) for item in value)
        return False

    try:
        if name.lower().endswith(".json"):
            data = json.loads(text, object_pairs_hook=tuple)
            trade_arrays = []
            if isinstance(data, list):
                trade_arrays.append(data)
            elif isinstance(data, tuple):
                trade_arrays.extend(value for key, value in data if key == "trades" and isinstance(value, list))
            return sorted({i for trades in trade_arrays for i, row in enumerate(trades, 1)
                           if row_blocked([("", row)])})
        reader = csv.reader(io.StringIO(text), strict=True)
        header = [cell.strip() for cell in next(reader, [])]
        previous_line = reader.line_num
        blocked = []
        while True:
            start_line = previous_line + 1
            try:
                values = next(reader)
            except StopIteration:
                break
            except csv.Error:
                previous_line = reader.line_num
                continue
            previous_line = reader.line_num
            # Include overflow cells as values too: zip(header, values) silently
            # drops precisely the cells that have no corresponding header.
            pairs = zip_longest(header, values, fillvalue="")
            if row_blocked(pairs):
                blocked.append(start_line)
        return blocked
    except (ValueError, csv.Error, RecursionError):
        return []


def _parse_manifest(name: str, data: bytes) -> dict:
    try:
        text = data.decode("utf-8-sig")
        if name.casefold().endswith(".json"):
            manifest = json.loads(text, object_pairs_hook=_unique_object)
        else:
            if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)) for token in yaml.scan(text)):
                raise ValueError("YAML aliases are not accepted")
            manifest = yaml.load(text, Loader=_IntakeYamlLoader)
    except (ValueError, TypeError, yaml.YAMLError, RecursionError) as exc:
        raise IntakeError("invalid_manifest", "manifest must be valid UTF-8 JSON or YAML") from exc
    if not isinstance(manifest, dict) or not _json_safe_document(manifest):
        raise IntakeError("invalid_manifest", "manifest must be a JSON-compatible object")
    required = ("external_id", "source_system", "version", "generated_at", "files")
    if any(k not in manifest for k in required):
        raise IntakeError("invalid_manifest", "manifest requires external_id, source_system, version, generated_at, and files")
    if not isinstance(manifest["external_id"], str) or not _SAFE_ID.fullmatch(manifest["external_id"]):
        raise IntakeError("invalid_manifest", "external_id must be a short printable identifier")
    if not isinstance(manifest["source_system"], str) or not manifest["source_system"].strip():
        raise IntakeError("invalid_manifest", "source_system must be non-empty text")
    version = manifest["version"]
    if type(version) not in (str, int, float) or isinstance(version, str) and not version.strip():
        raise IntakeError("invalid_manifest", "version must be a scalar")
    generated_at = manifest["generated_at"]
    try:
        if not isinstance(generated_at, str) or datetime.fromisoformat(generated_at).tzinfo is None:
            raise ValueError
    except ValueError as exc:
        raise IntakeError("invalid_manifest", "generated_at must be an ISO 8601 timestamp with a timezone") from exc
    if not isinstance(manifest["files"], list) or not manifest["files"]:
        raise IntakeError("invalid_manifest", "manifest files must be a non-empty list")
    return manifest


def _round_sidecar(data: bytes) -> dict | None:
    """Parse a native round sidecar, or return None for ordinary/non-JSON files."""
    try:
        value = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(value, dict) or value.get("format") != "fx-round-trades-manifest":
        return None
    if not _json_safe_document(value) or type(value.get("version")) is not int or value["version"] != 1:
        raise IntakeError("invalid_fx_next_manifest", "round manifest must declare format fx-round-trades-manifest and version 1")
    return value


def _bind_round_sidecar(data: bytes, trade_files: dict[str, bytes]) -> tuple[str, dict]:
    sidecar = _round_sidecar(data)
    if sidecar is None:
        raise IntakeError("invalid_fx_next_manifest", "round manifest is not a native sidecar")
    claimed = sidecar.get("trades_sha256")
    if not isinstance(claimed, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", claimed):
        raise IntakeError("invalid_fx_next_manifest", "round manifest trades_sha256 must be a 64-digit hex digest")
    matches = [name for name, content in trade_files.items() if claimed.lower() == _sha(content)]
    if len(matches) != 1:
        raise IntakeError("hash_mismatch", "round manifest trades_sha256 must match exactly one uploaded fx-next trade file")
    return matches[0], sidecar


_FX_NEXT_CANONICAL_HEADER = {
    "strategy_id", "symbol", "direction", "entry_time_utc", "exit_time_utc", "r", "exit_reason",
    "r_double", "mfe_r", "mae_r", "strategy_type", "timeframe", "variant", "source",
}


def _is_native_fx_next_trade(name: str, data: bytes) -> bool:
    """Distinguish exported fx-next files from the older local research JSON schema."""
    try:
        text = data.decode("utf-8-sig")
        if Path(name).suffix.casefold() == ".json":
            value = json.loads(text, object_pairs_hook=_unique_object)
            return (isinstance(value, dict) and value.get("format") == "fx-research-trades"
                    and type(value.get("version")) is int and value["version"] == 1
                    and isinstance(value.get("trades"), list))
        if Path(name).suffix.casefold() == ".csv":
            header = next(csv.reader(io.StringIO(text)), [])
            return {str(cell).strip().lower() for cell in header} == _FX_NEXT_CANONICAL_HEADER
    except (ValueError, UnicodeError, csv.Error, RecursionError):
        return False
    return False


class ExternalIntake:
    def __init__(self, root: Path, *, max_files: int, max_file_bytes: int, segments: dict | None = None):
        if type(max_files) is not int or max_files < 1 or type(max_file_bytes) is not int or max_file_bytes < 1:
            raise ValueError("max_files and max_file_bytes must be positive integers")
        self.root = Path(root).resolve() / "data" / "external_intake"
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        if segments is None:
            from ..data.config import settings
            segments = settings().get("segments")
        self.segments = json.loads(_canonical(segments or {}))

    @contextmanager
    def _locked(self):
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _records_path(self) -> Path:
        records = self.root / "records"
        if any(path.is_symlink() for path in (self.root.parent, self.root, records)):
            raise IntakeError("unsafe_storage_path", "外部收件目錄不可使用符號連結")
        return records

    @staticmethod
    def _read_record_file(path: Path) -> dict | None:
        if path.parent.is_symlink() or path.is_symlink():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def list_records(self) -> list[dict]:
        base = self._records_path()
        if not base.is_dir():
            return []
        records = (self._read_record_file(path / "summary.json") for path in base.iterdir()
                   if _RECORD_ID.fullmatch(path.name) and path.is_dir())
        return sorted((record for record in records if record is not None),
                      key=lambda record: record["received_at"], reverse=True)

    def get_record(self, record_id: str) -> dict | None:
        if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
            return None
        return self._read_record_file(self._records_path() / record_id / "record.json")

    def ingest(self, payload: dict) -> dict:
        explicit_fx_next = isinstance(payload, dict) and payload.get("source_format") == "fx-next-v1"
        if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
            raise IntakeError("invalid_envelope", "request must be an object with a files list")
        entries = payload["files"]
        if not 1 <= len(entries) <= self.max_files:
            raise IntakeError("file_count", f"files count must be between 1 and {self.max_files}")
        files: dict[str, bytes] = {}
        canonical_names = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise IntakeError("invalid_envelope", "each file must be an object")
            name = _safe_filename(entry.get("name"))
            canonical_name = unicodedata.normalize("NFC", name).casefold()
            if canonical_name in canonical_names:
                raise IntakeError("duplicate_filename", f"duplicate filename: {name}")
            canonical_names.add(canonical_name)
            text = entry.get("text", entry.get("content"))
            if not isinstance(text, str):
                raise IntakeError("invalid_envelope", f"{name}: text must be a string")
            try: data = text.encode("utf-8", errors="strict")
            except UnicodeEncodeError as exc: raise IntakeError("invalid_utf8", f"{name}: text is not valid UTF-8") from exc
            if len(data) > self.max_file_bytes:
                raise IntakeError("file_too_large", f"{name}: exceeds max_file_bytes")
            files[name] = data
        source_manifest = None
        source_manifests: dict[str, dict] = {}
        periods = None
        if explicit_fx_next:
            sidecars = [n for n, data in files.items() if Path(n).suffix.casefold() == ".json"
                        and _round_sidecar(data) is not None]
            trade_files = [n for n in files if Path(n).suffix.casefold() in {".csv", ".json"} and n not in sidecars]
            if len(trade_files) != 1 or len(sidecars) > 1 or len(trade_files) + len(sidecars) != len(files):
                raise IntakeError("invalid_fx_next", "fx-next upload requires one CSV/JSON trade file and at most one round manifest JSON")
            trade_name = trade_files[0]
            trade_data = files[trade_name]
            if sidecars:
                _, source_manifest = _bind_round_sidecar(files[sidecars[0]], {trade_name: trade_data})
            # Segment policy is local and trusted. Uploaded manifest period claims are retained
            # below as provenance only.
            periods = self.segments
            digest = _sha(trade_data)
            files = {trade_name: trade_data, **({sidecars[0]: files[sidecars[0]]} if sidecars else {})}
            manifest_name = ".fx-next-intake-manifest.json"
            while manifest_name.casefold() in {name.casefold() for name in files}:
                manifest_name = "_" + manifest_name
            manifest = {"external_id": "fx-next-" + digest[:32], "source_system": "fx-next-v1",
                        "version": "1", "generated_at": None,
                        "files": [{"name": trade_name, "type": "fx-next-v1", "sha256": digest}]}
            if sidecars:
                manifest["files"].append({"name": sidecars[0], "type": "fx-round-trades-manifest",
                                           "sha256": _sha(files[sidecars[0]])})
            files[manifest_name] = _canonical(manifest)
        else:
            manifest_name = None
        manifests = [n for n in files if n.casefold() in {"manifest.json", "manifest.yaml", "manifest.yml"}]
        if not explicit_fx_next and len(manifests) != 1:
            raise IntakeError("manifest_required", "include exactly one manifest.json, manifest.yaml, or manifest.yml")
        if not explicit_fx_next:
            manifest_name = manifests[0]
            manifest = _parse_manifest(manifest_name, files[manifest_name])
        declared: dict[str, dict] = {}
        for spec in manifest["files"]:
            if not isinstance(spec, dict):
                raise IntakeError("invalid_manifest", "each manifest file entry must be an object")
            name = _safe_filename(spec.get("name"))
            typ = spec.get("type")
            digest = spec.get("sha256")
            if name in declared or name == manifest_name:
                raise IntakeError("invalid_manifest", "manifest file entries must be unique package files")
            if not isinstance(typ, str) or not typ.strip():
                raise IntakeError("invalid_manifest", f"{name}: file type must be non-empty text")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                raise IntakeError("invalid_manifest", f"{name}: sha256 must be a 64-digit hex digest")
            declared[name] = {"name": name, "type": typ, "sha256": digest.lower()}
        if set(declared) != (set(files) - {manifest_name}):
            raise IntakeError("manifest_mismatch", "manifest must declare every uploaded package file exactly once")
        for name, spec in declared.items():
            if _sha(files[name]) != spec["sha256"]:
                raise IntakeError("hash_mismatch", f"sha256 mismatch for {name}")

        source_system_next = str(manifest.get("source_system", "")).casefold() in {"fx-next", "fx-next-v1"}
        legacy_fx_next = not explicit_fx_next and source_system_next
        native_sidecars = [name for name, data in files.items() if Path(name).suffix.casefold() == ".json"
                           and _round_sidecar(data) is not None]
        typed_sidecars = [name for name, spec in declared.items() if spec["type"] in _FX_ROUND_MANIFEST_TYPES]
        if set(typed_sidecars) - set(native_sidecars):
            raise IntakeError("invalid_fx_next_manifest", "declared round manifest is not a valid native sidecar")
        if not explicit_fx_next:
            next_trades = [n for n, spec in declared.items() if spec["type"] in _FX_NEXT_TYPES or
                           legacy_fx_next and spec["type"] in _RESEARCH_TYPES and
                           _is_native_fx_next_trade(n, files[n])]
            sidecar_names = sorted(set(native_sidecars) | set(typed_sidecars))
            if sidecar_names and not next_trades:
                raise IntakeError("orphan_fx_next_manifest", "orphan round manifest must accompany an fx-next trade file")
            if next_trades and sidecar_names:
                for sidecar in sidecar_names:
                    matched_name, sidecar_obj = _bind_round_sidecar(
                        files[sidecar], {name: files[name] for name in next_trades})
                    source_manifests[matched_name] = sidecar_obj
                if len(source_manifests) != len(sidecar_names):
                    raise IntakeError("invalid_fx_next_manifest", "round manifests must bind one-to-one with trade files")
            if next_trades:
                periods = self.segments
        if explicit_fx_next and source_manifest is not None:
            source_manifests[trade_name] = source_manifest

        ignored_flags = []
        blocked = []
        for name, spec in declared.items():
            if _blocked_word(spec["type"]):
                blocked.append({"name": name, "reasons": ["blocked_type_declaration"]})
            if _blocked_word(name):
                blocked.append({"name": name, "reasons": ["blocked_filename"]})
        manifest_metadata = {key: value for key, value in manifest.items() if key not in {"external_id", "source_system", "version"}}
        if _has_blocked_fields(manifest_metadata):
            blocked.append({"name": manifest_name, "reasons": ["blocked_manifest_metadata"]})
        if not blocked:
            for name, spec in declared.items():
                if spec["type"] not in _RESEARCH_TYPES | _FX_NEXT_TYPES or Path(name).suffix.casefold() not in {".csv", ".json"}:
                    continue
                text = files[name].decode("utf-8-sig")
                for row_number in _research_scope_rows(name, text):
                    blocked.append({"name": name, "code": "blocked_row_content", "line": row_number,
                                    "reason": "research row declares a restricted segment or purpose"})
        if not blocked:
            for name, spec in declared.items():
                text = files[name].decode("utf-8-sig")
                suffix = Path(name).suffix.casefold()
                if spec["type"] == "rule" and suffix in {".yaml", ".yml"}:
                    flags = _yaml_flags(text)
                elif suffix == ".json":
                    flags = _json_flags(text, research=spec["type"] in _RESEARCH_TYPES | _FX_NEXT_TYPES)
                elif suffix == ".csv":
                    flags = _csv_flags(text)
                else:
                    continue
                if flags:
                    blocked.append({"name": name, "reasons": sorted(flags)})
                    break
        if blocked:
            _strip_flags(manifest, ignored_flags, "manifest")
            for flag in ignored_flags:
                flag.pop("value", None)
            safe_manifest = {key: manifest[key] for key in ("external_id", "source_system", "version", "generated_at")}
            safe_manifest["files"] = list(declared.values())
            return self._record(safe_manifest, files, declared, disposition="rejected", rejections=blocked,
                                ignored_flags=ignored_flags, rules=[], research=[])

        manifest = _strip_flags(manifest, ignored_flags, "manifest")
        source_manifests = {name: _strip_flags(value, ignored_flags, f"{name}.provenance")
                            for name, value in source_manifests.items()}

        for name, spec in declared.items():
            if spec["type"] not in _TYPES:
                raise IntakeError("unsupported_type", f"unsupported file type for {name}")
            suffix = Path(name).suffix.casefold()
            valid = ((spec["type"] == "rule" and suffix in {".yaml", ".yml"})
                     or (spec["type"] == "notes" and suffix in {".md", ".markdown", ".txt"})
                     or (spec["type"].startswith("fx-research-trades") and suffix in {".csv", ".json"})
                     or (spec["type"] in _FX_NEXT_TYPES | _FX_ROUND_MANIFEST_TYPES and suffix == ".json" or spec["type"] in _FX_NEXT_TYPES and suffix == ".csv"))
            if not valid:
                raise IntakeError("type_extension_mismatch", f"{name}: filename extension does not match declared type")

        rules, research, rejections = [], [], []
        for name, spec in declared.items():
            text = files[name].decode("utf-8-sig")
            if spec["type"] == "rule":
                try:
                    rule = yaml.load(text, Loader=_IntakeYamlLoader)
                except (ValueError, TypeError, yaml.YAMLError, RecursionError):
                    rejections.append({"name": name, "code": "RULE_INVALID", "reason": "無效的 YAML 規則"})
                    continue
                if not isinstance(rule, dict) or not _json_safe_document(rule):
                    rejections.append({"name": name, "code": "RULE_INVALID", "reason": "規則須為可轉成 JSON 的物件"})
                    continue
                from .precheck import precheck_rule, render_rule_draft
                rule = _strip_flags(rule, ignored_flags, name)
                report = precheck_rule(rule)
                draft = render_rule_draft(rule, report)
                rules.append({"name": name, "precheck": report, "draft": draft})
            elif spec["type"].startswith("fx-research-trades") or spec["type"] in _FX_NEXT_TYPES:
                if spec["type"] in _FX_NEXT_TYPES or name in next_trades:
                    parsed, errors = self._research(name, text, ignored_flags=ignored_flags, fx_next=True, periods=periods)
                    normalized_sha256 = _sha(_canonical(parsed))
                    parsed.update(adapter="fx-next-v1", input_sha256=_sha(files[name]),
                                  normalized_sha256=normalized_sha256,
                                  assessment_periods=periods)
                    if name in source_manifests:
                        parsed["source_manifest"] = source_manifests[name]
                else:
                    parsed, errors = self._research(name, text, ignored_flags=ignored_flags)
                research.append(parsed)
                rejections.extend(errors)
        for item in research:
            # Trade timestamps describe executions. P0-A start/end describe the run's data window.
            symbols = {trade["symbol"] for trade in item["trades"]}
            basis = derive_comparison_basis({"symbol": next(iter(symbols))} if len(symbols) == 1 else {})
            comparison = compare_bases([basis])
            basis.update(status=comparison["status"], unit="R", comparison=comparison)
            item["comparison_basis"] = basis
            item["status"] = "reference_only"
        return self._record(manifest, files, declared, disposition="draft" if rules else "received",
                            rejections=rejections, ignored_flags=ignored_flags, rules=rules,
                            research=research)

    def _record(self, manifest, files, declared, *, disposition, rejections, ignored_flags, rules, research):
        package_hash = _sha(_canonical({name: _sha(data) for name, data in files.items()}))
        records_dir = self._records_path()
        self.root.mkdir(parents=True, exist_ok=True)
        with self._locked():
            records_dir.mkdir(parents=True, exist_ok=True)
            prior_summaries = [summary for summary in self.list_records()
                               if summary["external_id"] == manifest["external_id"]]
            hash_summaries = [summary for summary in prior_summaries
                              if summary.get("package_sha256") == package_hash]
            same = [record for summary in hash_summaries
                    if (record := self.get_record(summary["id"])) is not None]
            # A pre-adapter receipt may have the same deterministic identity but no normalized
            # research payload. Preserve it as historical evidence and let the adapter retry.
            if any(item.get("adapter") == "fx-next-v1" for item in research):
                current = [item for item in research if item.get("adapter") == "fx-next-v1"]
                def equivalent(record):
                    old = [item for item in record.get("research", []) if item.get("adapter") == "fx-next-v1"]
                    return len(old) == len(current) and all(any(
                        before.get("normalized_sha256") == now.get("normalized_sha256")
                        and before.get("assessment_periods") == now.get("assessment_periods")
                        for before in old) for now in current)
                same = [record for record in same if equivalent(record)]
            if disposition == "rejected":
                # Safety over idempotency: an identical package that an older rule set accepted
                # must not be served back as accepted once current rules reject it.
                same = [record for record in same if record.get("disposition") == "rejected"]
            if same:
                return self.get_record(same[0]["id"])
            rec_id = str(uuid.uuid4())
            stored = disposition != "rejected"
            detail = {"id": rec_id, "external_id": manifest["external_id"], "source_system": manifest["source_system"],
                      "received_at": _utc_now(), "status": "conflict" if prior_summaries else disposition,
                      "disposition": disposition, "manifest": manifest,
                      "files": [{**spec, "stored": stored} for spec in declared.values()], "rejections": rejections,
                      "ignored_flags": ignored_flags, "rules": rules, "research": research,
                      "conflicts_with": [record["id"] for record in prior_summaries], "package_sha256": package_hash}
            record_dir = records_dir / rec_id
            stage = Path(tempfile.mkdtemp(prefix=".intake-", dir=records_dir))
            try:
                if stored:
                    original = stage / "original"
                    original.mkdir()
                    for name, data in files.items():
                        path = original / name
                        path.write_bytes(data)
                        path.chmod(0o400)
                for rule in rules:
                    draft_dir = stage / "drafts" / rule["name"]
                    draft_dir.mkdir(parents=True)
                    (draft_dir / SHEET_NAME).write_text(rule["draft"], encoding="utf-8")
                summary = {key: detail[key] for key in _SUMMARY_FIELDS}
                for name, data in (("record.json", detail), ("summary.json", summary)):
                    with (stage / name).open("w", encoding="utf-8") as out:
                        json.dump(data, out, ensure_ascii=False, allow_nan=False, indent=2)
                        out.flush()
                        os.fsync(out.fileno())
                os.replace(stage, record_dir)
            finally:
                if stage.exists(): shutil.rmtree(stage, ignore_errors=True)
            return detail

    @staticmethod
    def _research(name: str, text: str, *, ignored_flags: list[dict] | None = None,
                  fx_next: bool = False, periods: dict | None = None) -> tuple[dict, list[dict]]:
        if fx_next:
            return ExternalIntake._research_fx_next(name, text, ignored_flags=ignored_flags, periods=periods)
        rows, errors = [], []
        required = {"strategy_id", "symbol", "direction", "entry_time_utc", "exit_time_utc", "r"}
        optional = {"r_double", "mfe_r", "mae_r", "variant", "source"}

        def reject(line: int, code: str, reason: str) -> None:
            errors.append({"name": name, "line": line, "code": code, "reason": reason})

        def validate(row: dict, line: int) -> dict | None:
            if not _json_safe_document(row):
                reject(line, "invalid_row", "trade row must contain JSON-compatible fields")
                return None
            low = {str(k).strip().lower(): v for k, v in row.items()}
            missing = required - low.keys()
            if missing:
                reject(line, "missing_columns", "missing required fields: " + ", ".join(sorted(missing)))
                return None
            trade = {}
            for key in ("strategy_id", "symbol"):
                value = low[key]
                if not isinstance(value, str) or not value.strip():
                    reject(line, f"invalid_{key}", f"{key} must be non-empty text")
                    return None
                trade[key] = value.strip()
            if low["direction"] not in ("long", "short"):
                reject(line, "invalid_direction", "direction must be long or short")
                return None
            trade["direction"] = low["direction"]
            try:
                entry = _utc_time(low["entry_time_utc"])
                exit_ = _utc_time(low["exit_time_utc"])
            except (TypeError, ValueError, OverflowError) as exc:
                reject(line, "invalid_time", str(exc))
                return None
            if exit_ < entry:
                reject(line, "exit_before_entry", "exit_time_utc precedes entry_time_utc")
                return None
            trade.update(entry_time_utc=entry.isoformat().replace("+00:00", "Z"),
                         exit_time_utc=exit_.isoformat().replace("+00:00", "Z"))
            for key in ("r", "r_double", "mfe_r", "mae_r"):
                if key not in low or low[key] is None or low[key] == "":
                    if key == "r":
                        reject(line, "missing_r", "r is required")
                        return None
                    continue
                value = low[key]
                if isinstance(value, bool):
                    reject(line, "invalid_numeric", f"{key} must be finite numeric data")
                    return None
                try:
                    value = float(value)
                except (TypeError, ValueError, OverflowError):
                    reject(line, "invalid_numeric", f"{key} must be finite numeric data")
                    return None
                if not math.isfinite(value):
                    reject(line, "invalid_numeric", f"{key} must be finite numeric data")
                    return None
                trade[key] = value
            for key in ("variant", "source"):
                if key in low and low[key] not in (None, ""):
                    if not isinstance(low[key], str):
                        reject(line, f"invalid_{key}", f"{key} must be text")
                        return None
                    trade[key] = low[key].strip()
            return trade

        try:
            if name.lower().endswith(".json"):
                data = json.loads(text, object_pairs_hook=_unique_object)
                if isinstance(data, dict):
                    schema = data.get("schema")
                    versioned = schema in ("fx-research-trades_v1", "fx-research-trades v1") or (
                        schema == "fx-research-trades" and str(data.get("version")) == "1")
                    if not versioned or not isinstance(data.get("trades"), list):
                        raise ValueError("JSON object must declare schema fx-research-trades_v1 and a trades array")
                    if ignored_flags is not None:
                        metadata = {k: v for k, v in data.items() if k != "trades"}
                        if not _json_safe_document(metadata):
                            raise ValueError("invalid research metadata")
                        _strip_flags(metadata, ignored_flags, name)
                    data = data["trades"]
                if not isinstance(data, list):
                    raise ValueError("expected a JSON array or schema-versioned trades object")
                for line, row in enumerate(data, 1):
                    if not isinstance(row, dict):
                        reject(line, "invalid_row", "trade row must be an object")
                        continue
                    trade = validate(row, line)
                    if trade is not None:
                        rows.append(trade)
                    if ignored_flags is not None and _json_safe_document(row):
                        _strip_flags(row, ignored_flags, f"{name}[{line}]")
            else:
                reader = csv.reader(io.StringIO(text), strict=True)
                header = [cell.strip().lower() for cell in next(reader, [])]
                flags = {key for key in header if _approval_flag(key)}
                if ignored_flags is not None:
                    ignored_flags.extend({"field": f"{name}.{key}", "effect": "ignored"} for key in sorted(flags))
                missing = required - set(header)
                unexpected = set(header) - required - optional - flags
                if len(header) != len(set(header)):
                    reject(1, "duplicate_columns", "CSV header contains duplicate columns")
                    header = []
                elif missing:
                    reject(1, "missing_columns", "CSV header missing required columns: " + ", ".join(sorted(missing)))
                    header = []
                elif unexpected:
                    reject(1, "unsupported_columns", "CSV header has unsupported columns: " + ", ".join(sorted(unexpected)))
                    header = []
                previous_line = reader.line_num
                while header:
                    start_line = previous_line + 1
                    try:
                        values = next(reader)
                    except StopIteration:
                        break
                    except csv.Error as exc:
                        reject(start_line, "invalid_csv", str(exc))
                        previous_line = reader.line_num
                        continue
                    previous_line = reader.line_num
                    if len(values) != len(header):
                        reject(start_line, "invalid_row_width", "CSV row column count does not match header")
                        continue
                    trade = validate(dict(zip(header, values)), start_line)
                    if trade is not None:
                        rows.append(trade)
        except (ValueError, csv.Error, RecursionError) as exc:
            reject(1, "invalid_file", str(exc))
        return {"name": name, "reference_only": True, "unit": "R", "trades": rows,
                "valid_rows": len(rows), "bad_rows": len(errors), "row_count": len(rows) + len(errors)}, errors

    @staticmethod
    def _research_fx_next(name: str, text: str, *, ignored_flags=None, periods=None):
        """Parse fx-next trade evidence without granting it any execution authority."""
        required = ("strategy_id", "symbol", "direction", "entry_time_utc", "exit_time_utc", "r")
        standard = required + ("exit_reason", "r_double", "mfe_r", "mae_r", "strategy_type", "timeframe", "variant", "source")
        cutoff = pd.Timestamp("2021-12-31T00:00:00Z")
        errors, trades, parsed = [], [], []
        safe_metadata = {}
        file_cutoff_violation = False
        file_unassessable = False

        def reject(line, code, reason):
            errors.append({"name": name, "line": line, "code": code, "reason": reason})

        def make_row(raw, line):
            if not isinstance(raw, dict) or not _json_safe_document(raw):
                reject(line, "invalid_row", "trade row must be a JSON-compatible object")
                return
            labels = [str(key).strip().lower() for key in raw]
            if len(labels) != len(set(labels)):
                reject(line, "duplicate_columns", "trade row contains duplicate normalized fields")
                return
            low = {str(key).strip().lower(): value for key, value in raw.items()}
            missing = set(required) - low.keys()
            if missing:
                reject(line, "missing_columns", "missing required fields: " + ", ".join(sorted(missing)))
                return
            for key in ("strategy_id", "symbol", "direction", "exit_reason", "strategy_type", "timeframe", "variant", "source"):
                value = low.get(key)
                if value is not None and not isinstance(value, str):
                    reject(line, "invalid_text", f"{key} must be text")
                    return
            if not low["strategy_id"] or not low["strategy_id"].strip() or not low["symbol"] or not low["symbol"].strip():
                reject(line, "invalid_row", "strategy_id and symbol must be non-empty text")
                return
            if low["direction"] not in ("long", "short"):
                reject(line, "invalid_direction", "direction must be long or short")
                return
            strategy_type = (low.get("strategy_type") or "").strip()
            variants = (low.get("variant") or "").strip()
            if strategy_type not in ("順勢追蹤", "突破", "回調入場", "均值回歸", "形態反轉", "其他", "未標註", ""):
                reject(line, "invalid_strategy_type", "unsupported strategy_type")
                return
            if variants not in ("作者原版", "加組件版", "升級版", ""):
                reject(line, "invalid_variant", "unsupported variant")
                return
            try:
                entry = _utc_time(low["entry_time_utc"])
                exit_ = _utc_time(low["exit_time_utc"])
                if exit_ < entry:
                    raise ValueError("exit_time_utc precedes entry_time_utc")
                numbers = {}
                for key in ("r", "r_double", "mfe_r", "mae_r"):
                    value = low.get(key)
                    if value is None or value == "":
                        if key == "r":
                            raise ValueError("r is required")
                        continue
                    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                        raise ValueError(f"{key} must be finite numeric data")
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError(f"{key} must be finite numeric data")
                    numbers[key] = number
            except (TypeError, ValueError, OverflowError) as exc:
                reject(line, "invalid_row", str(exc))
                return

            extras = {key: value for key, value in raw.items() if str(key).strip().lower() not in standard}
            safe_extras = {}
            if extras:
                safe_extras = _strip_flags(extras, ignored_flags if ignored_flags is not None else [], f"{name}[{line}]")
            trade = {key: low.get(key, "") for key in standard}
            trade.update(numbers)
            trade.update(strategy_id=low["strategy_id"].strip(), symbol=low["symbol"].strip(),
                         strategy_type="" if strategy_type == "未標註" else strategy_type,
                         variant=variants, entry_time_utc=entry.isoformat().replace("+00:00", "Z"),
                         exit_time_utc=exit_.isoformat().replace("+00:00", "Z"),
                         entry_time_original=low["entry_time_utc"], exit_time_original=low["exit_time_utc"],
                         source_line=line)
            if safe_extras:
                trade["source_fields"] = safe_extras
            parsed.append((trade, entry, exit_))

        try:
            is_json = name.lower().endswith(".json")
            if is_json:
                data = json.loads(text, object_pairs_hook=_unique_object)
                if (not isinstance(data, dict) or data.get("format") != "fx-research-trades"
                        or type(data.get("version")) is not int or data["version"] != 1
                        or not isinstance(data.get("trades"), list)):
                    raise ValueError("JSON must declare format=fx-research-trades, version=1, and a trades array")
                metadata = {key: value for key, value in data.items() if key != "trades"}
                if not _json_safe_document(metadata):
                    raise ValueError("JSON wrapper metadata must be JSON-compatible")
                safe_metadata = _strip_flags(metadata, ignored_flags if ignored_flags is not None else [], f"{name}.metadata")
                for row_number, row in enumerate(data["trades"], 1):
                    make_row(row, row_number)
            else:
                reader = csv.reader(io.StringIO(text, newline=""), strict=True)
                header = next(reader, [])
                normalized = [str(cell).strip().lower() for cell in header]
                if len(normalized) != len(set(normalized)):
                    raise ValueError("CSV header contains duplicate normalized columns")
                missing = set(required) - set(normalized)
                if missing:
                    raise ValueError("CSV header missing required columns: " + ", ".join(sorted(missing)))
                flags = [key for key in normalized if _approval_flag(key)]
                if ignored_flags is not None:
                    ignored_flags.extend({"field": f"{name}.{key}", "effect": "ignored"} for key in flags)
                previous_line = reader.line_num
                while True:
                    start_line = previous_line + 1
                    try:
                        values = next(reader)
                    except StopIteration:
                        break
                    except csv.Error as exc:
                        reject(start_line, "invalid_csv", str(exc))
                        file_unassessable = True
                        previous_line = reader.line_num
                        continue
                    previous_line = reader.line_num
                    if not values:
                        continue
                    if len(values) != len(header):
                        reject(start_line, "invalid_row_width", "CSV row column count does not match header")
                        file_unassessable = True
                        continue
                    raw = {normalized[index]: value for index, value in enumerate(values)}
                    make_row(raw, start_line)
            if errors:
                file_unassessable = True
            file_cutoff_violation = any(entry >= cutoff or exit_ >= cutoff for _, entry, exit_ in parsed)
            segments = {}
            if isinstance(periods, dict):
                for key in ("tune", "validate", "holdout"):
                    if key in periods:
                        segments[key] = segment_range(periods, key)
            if not parsed:
                file_unassessable = True
                if not errors:
                    reject(1, "empty_source", "research source contains no trade rows")

            def classify(value):
                for key, (start, end) in segments.items():
                    if value >= start and (end is None or value < end):
                        return {"validate": "validation"}.get(key, key)
                return "outside"

            for trade, entry, exit_ in parsed:
                entry_segment, exit_segment = classify(entry), classify(exit_)
                source_ok = not file_cutoff_violation and not file_unassessable and entry < cutoff and exit_ < cutoff
                purpose = "tune_reference" if entry_segment == exit_segment == "tune" else (
                    "validation_reference" if entry_segment == exit_segment == "validation" else "reference_only")
                usage = {"entry_segment": entry_segment, "exit_segment": exit_segment,
                         "purpose": purpose if source_ok else "reference_only", "source_period_ok": source_ok}
                if entry >= cutoff or exit_ >= cutoff:
                    usage["source_period_reason"] = "outside_fx_next_source_period"
                elif file_cutoff_violation:
                    usage["source_period_reason"] = "file_contains_source_cutoff_violation"
                elif file_unassessable:
                    usage["source_period_reason"] = "file_contains_unassessable_rows"
                trade["usage"] = usage
                trades.append(trade)
        except (ValueError, csv.Error, RecursionError) as exc:
            reject(1, "invalid_file", str(exc))
            file_unassessable = True
        return {"name": name, "reference_only": True, "unit": "R", "source_metadata": safe_metadata,
                "trades": trades, "valid_rows": len(trades), "bad_rows": len(errors),
                "row_count": len(trades) + len(errors),
                "source_period_ok": bool(trades) and not file_cutoff_violation and not file_unassessable}, errors


def _utc_time(value: Any) -> pd.Timestamp:
    if not isinstance(value, str):
        raise ValueError("time must be ISO 8601 text")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("time must be ISO 8601") from exc
    if parsed.tzinfo is None:
        raise ValueError("time must include a UTC offset")
    return pd.Timestamp(value).tz_convert("UTC")
