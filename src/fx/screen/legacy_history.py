"""Read exact-version screening receipts from the retained ledgers and sealed archive."""
from __future__ import annotations

import hashlib
import json
import re
import stat
import tarfile
from functools import lru_cache
from pathlib import Path

from ..shadow.transfer import sha256_file
from .v2_rules import canonical_hash

IDENTITY = ("version", "sheet_sha256", "code_sha256")
ARCHIVE = "old-screening-20261123"
SHA = re.compile(r"[0-9a-f]{64}")


class EvidenceError(ValueError):
    """Required historical evidence cannot be verified."""


def stamp(path: Path):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(s.st_mode):
        raise EvidenceError(f"{path.name} 不是一般檔案")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def safe_child(root: Path, relative) -> Path:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise EvidenceError("證據檔案的相對路徑無效")
    current = root
    for part in Path(relative).parts:
        if part == "..":
            raise EvidenceError("證據檔案路徑超出來源目錄")
        current = current / part
        if current.is_symlink():
            raise EvidenceError(f"{current.name} 是符號連結")
    return current


@lru_cache(maxsize=256)
def _document(path, identity):
    if identity is None:
        return None
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise EvidenceError(f"{path.name} 格式無效")
    return value


def document(path):
    return _document(path, stamp(path))


def _summary(record, code, source, digest):
    if (not isinstance(record, dict) or record.get("code") != code
            or type(record.get("version")) is not int or record["version"] < 1
            or not all(isinstance(record.get(k), str) and SHA.fullmatch(record[k]) for k in IDENTITY[1:])):
        raise EvidenceError(f"{code} 的舊篩選紀錄身分不完整")
    return {**{k: record.get(k) for k in (*IDENTITY, "code", "symbol", "ruleset_id", "stopped_at", "screened_at")},
            "passed": record.get("passed") if type(record.get("passed")) is bool else None,
            "source": source, "sha256": digest}


@lru_cache(maxsize=4)
def _archived(manifest, manifest_stamp, archive, archive_stamp):
    if manifest_stamp is None and archive_stamp is None:
        return None
    book = document(manifest)
    if not book or not archive_stamp or not isinstance(book.get("files"), list):
        raise EvidenceError("舊篩選封存或其清單缺漏")
    if sha256_file(archive) != book.get("tar_sha256"):
        raise EvidenceError("舊篩選封存檔 SHA-256 與清單不符")
    wanted = {}
    for row in book["files"]:
        name = row["path"]
        if re.fullmatch(r"strategies/[a-zA-Z0-9_-]+/篩選記錄\.json", name):
            if name in wanted:
                raise EvidenceError("封存清單含重複篩選紀錄")
            wanted[name] = row
    result = {}
    if wanted:
        with tarfile.open(archive, "r|gz") as bundle:
            for member in bundle:
                row = wanted.pop(member.name, None)
                if row is None:
                    continue
                if not member.isreg() or member.size != row.get("size") or member.size > 16 * 1024 * 1024:
                    raise EvidenceError("封存篩選紀錄的型別或長度與清單不同")
                raw = bundle.extractfile(member).read()
                digest = hashlib.sha256(raw).hexdigest()
                if digest != row.get("sha256"):
                    raise EvidenceError("封存篩選紀錄的 SHA-256 不符")
                code = member.name.split("/")[1]
                result[code] = _summary(json.loads(raw), code, f"{archive.name}/{member.name}", digest)
                if not wanted:
                    break
    if wanted:
        raise EvidenceError("清單列出的篩選紀錄在封存檔中缺漏")
    return result


@lru_cache(maxsize=16)
def _log_rows(path, identity):
    return [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")] if identity else []


@lru_cache(maxsize=4)
def _locations(root, settings_file, settings_stamp):
    from ..data import config
    settings = config.settings()
    screen = settings.get("screen_v2") or {}
    return tuple(root / settings.get(k, default) for k, default in
                 (("validation_log", "validation_usage.log"), ("holdout_log", "holdout_usage.log"))) + (
                     root / screen.get("cohort_dir", "data/screen_v2/cohorts"),
                     root / screen["family_ledger"])


def locations(root):
    from ..data import config
    path = config.CONFIG_DIR / "settings.yaml"
    return _locations(root, path, stamp(path))


def _archived_match(directory, current):
    base = safe_child(directory.parent.parent, ".cache/archive")
    manifest, archive = base / f"{ARCHIVE}.manifest.json", base / f"{ARCHIVE}.tar.gz"
    records = _archived(manifest, stamp(manifest), archive, stamp(archive))
    record = (records or {}).get(directory.name)
    match = record and all(record[k] == current.get(k) for k in IDENTITY)
    return dict(record) if match else None, records is not None


def archived_record(code_dir, current):
    """Lightweight catalog lookup. A corrupt or absent archive never supplies a result."""
    if not isinstance(current, dict):
        return None
    try:
        row = _archived_match(Path(code_dir), current)[0]
        return row if row and type(row["passed"]) is bool else None
    except (OSError, ValueError, TypeError, KeyError, EOFError, tarfile.TarError):
        return None


def historical_evidence(code_dir: Path, current) -> dict:
    """A missing or different version never inherits another version's verdict."""
    from .core import validation_pending_path
    from .v2_correlation import LEGACY_ANCHOR

    directory = Path(code_dir)
    root, code = directory.parent.parent, directory.name
    proof = {"fixed_anchor": False, "anchor_reference": None, "archived_record": None,
             "current_record": None, "validation_uses": [], "holdout_uses": [], "validation_pending": False,
             "archive_available": False, "issues": []}
    if not isinstance(current, dict):
        return proof
    try:
        proof["archived_record"], proof["archive_available"] = _archived_match(directory, current)
        active_path = directory / "篩選記錄.json"
        active = document(active_path)
        if active is not None:
            record = _summary(active, code, active_path.name, canonical_hash(active))
            if all(record[k] == current.get(k) for k in IDENTITY):
                proof["current_record"] = record
        validation, holdout, cohorts, _ = locations(root)
        for row in _log_rows(validation, stamp(validation)):
            if len(row) > 1 and row[1] == code:
                if len(row) < 10:
                    raise EvidenceError("驗證段使用紀錄缺漏")
                if (row[2], row[3], row[4]) == (f"v{current['version']}", current["sheet_sha256"], current["code_sha256"]):
                    proof["validation_uses"].append({"at": row[0], "start": row[7], "end": row[8],
                                                     "result": row[9], "source": validation.name})
        proof["validation_pending"] = validation_pending_path(
            validation, code, current["sheet_sha256"], current["code_sha256"]).exists()
        for row in _log_rows(holdout, stamp(holdout)):
            if len(row) > 1 and row[1] == code:
                if len(row) < 6:
                    raise EvidenceError("保留段使用紀錄缺漏")
                proof["holdout_uses"].append({"at": row[0], "start": row[4], "end": row[5],
                                              "source": holdout.name, "version_bound": False})
        if code == LEGACY_ANCHOR:
            for suffix in ("B6", "A9"):
                ref = cohorts / f"fixed-legacy-anchor-XAUUSD-{suffix}.json"
                row = document(ref)
                if (row and row.get("code") == code and row.get("symbol") == "XAUUSD"
                        and all(row.get(k) == current.get(k) for k in IDENTITY)
                        and row.get("freeze_trades_sha256") == current.get("trades_sha256")
                        and canonical_hash({k: v for k, v in row.items() if k != "payload_sha256"})
                        == row.get("payload_sha256")):
                    proof.update(fixed_anchor=True, anchor_reference={"source": ref.name,
                                 "sha256": row["payload_sha256"], **{k: row[k] for k in IDENTITY}})
                    break
            if not proof["fixed_anchor"]:
                raise EvidenceError("此代號為核定固定舊制錨點，其版本指紋與錨點原件尚未核實")
    except (OSError, ValueError, TypeError, KeyError, EOFError, tarfile.TarError) as exc:
        proof["issues"].append(str(exc))
    return proof
