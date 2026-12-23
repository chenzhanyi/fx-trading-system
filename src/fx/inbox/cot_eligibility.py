"""Trusted, per-source release gate for COT-dependent inbox ideas.

The audited COT classifier detects that an idea needs external data. It does not
grant access to it. Only a fingerprint-matched, fully verified entry in the
tracked eligibility manifest can supply a COT contract to generation/runtime.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from ..data import config
from ..data.cot_context import normalize_requirements


SCHEMA = "fx-cot-eligibility-v1"
REGISTRY_SCHEMA = "fx-cot-eligibility-registry-v1"
RELEASE_TIME_POLICY = "ny_next_session_open_v1"
_COT_TEXT = re.compile(
    r"\bCOT\b|CFTC|commitments?\s+of\s+traders?|non[- ]commercial|noncommercial|"
    r"traders?\s+in\s+financial\s+futures|非商業|非商业|持倉報告|持仓报告|淨持倉|净持仓|淨多|净多|淨空|净空",
    re.I,
)
_REQUIRED_ATTESTATIONS = (
    "contract_market_code", "report_type_category_series", "fields", "official_rows",
    "release_times", "revision_history", "coverage", "as_of", "truncation",
    "source_requirement_review", "shared_feed_worker_cache_truncation", "live_release_feed",
)


class CotEligibilityError(ValueError):
    pass


def _canonical_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _same_binding(left, right) -> bool:
    try:
        return isinstance(left, dict) and isinstance(right, dict) and _canonical_bytes(left) == _canonical_bytes(right)
    except (TypeError, ValueError):
        return False


def _live_feed_id(base_manifest_sha256: str) -> str:
    return hashlib.sha256(_canonical_bytes({"schema": "fx-cot-live-feed-id-v1",
                                            "base_manifest_sha256": base_manifest_sha256})).hexdigest()


def _warmup_requirement_ids(requirements):
    return sorted(item["id"] for item in requirements
                  if item.get("minimum_history_reports", 1) > 1
                  or any(field.startswith("change_") for field in item.get("fields", ())))


def _flatten(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _flatten(child, f"{path}/{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _flatten(child, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def _source_requirement_payload(idea: dict, packet: dict) -> dict:
    own = []
    refs = set()
    for field in ("core", "rules"):
        for path, value in _flatten(idea.get(field), field):
            if _COT_TEXT.search(value):
                own.append({"field_path": path, "text": value})
                refs.update(re.findall(r"E\d{1,4}", value))
    parents = []
    for parent_id in re.findall(r"I\d{1,3}", str(idea.get("parent") or "")):
        parent = next((item for item in packet.get("ideas") or [] if item.get("id") == parent_id), None)
        if not parent:
            continue
        for field in ("core", "rules"):
            for path, value in _flatten(parent.get(field), field):
                if _COT_TEXT.search(value):
                    parents.append({"parent_id": parent_id, "field_path": path, "text": value})
    evidence = []
    for row in packet.get("evidence") or []:
        if str(row.get("id")) in refs:
            evidence.append({"id": row.get("id"), "quote": row.get("quote"), "limit": row.get("limit")})
    return {"own": own, "parents": parents, "author_evidence": evidence}


def source_requirement_sha256(idea: dict, packet: dict) -> str:
    return hashlib.sha256(_canonical_bytes(_source_requirement_payload(idea, packet))).hexdigest()


def _read_registry(path: Path | None = None) -> dict:
    path = Path(path) if path is not None else config.CONFIG_DIR / "cot" / "eligibility-registry.json"
    if path.is_symlink() or not path.is_file():
        raise CotEligibilityError("缺少 tracked COT eligibility registry")
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise CotEligibilityError("COT eligibility registry 無法讀取") from exc
    if not isinstance(registry, dict) or registry.get("schema") != REGISTRY_SCHEMA:
        raise CotEligibilityError("COT eligibility registry schema 無效")
    body = dict(registry)
    expected = body.pop("registry_sha256", None)
    actual = hashlib.sha256(_canonical_bytes(body)).hexdigest()
    current = registry.get("current_manifest_sha256")
    reviewed = registry.get("reviewed_manifest_sha256s")
    if (expected != actual or not isinstance(current, str)
            or not re.fullmatch(r"[0-9a-f]{64}", current)
            or not isinstance(reviewed, list)
            or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in reviewed)
            or len(reviewed) != len(set(reviewed)) or current not in reviewed):
        raise CotEligibilityError("COT eligibility registry SHA 或 digest list 無效")
    return registry


def current_eligibility_manifest_sha256(*, registry_path: Path | None = None) -> str:
    return _read_registry(registry_path)["current_manifest_sha256"]


def reviewed_eligibility_manifest_sha256s(*, registry_path: Path | None = None) -> tuple[str, ...]:
    return tuple(_read_registry(registry_path)["reviewed_manifest_sha256s"])


def _manifest_path() -> Path:
    current = config.cot_data_dir() / "eligibility.json"
    if current.exists() or current.is_symlink():
        return current
    # Fresh checkouts and workers may not have a local intake copy. The code
    # reviewed immutable artifact is a safe fallback for its pinned digest.
    return _archived_manifest_path(current_eligibility_manifest_sha256())


def _archived_manifest_path(digest: str, *, config_dir: Path | None = None) -> Path:
    local = config.cot_data_dir() / "eligibility-history" / f"{digest}.json"
    tracked = Path(config_dir or config.CONFIG_DIR) / "cot" / "eligibility-history" / f"{digest}.json"
    if local.exists() or local.is_symlink():
        return local
    return tracked


def archive_current_manifest() -> Path:
    """Preserve the currently pinned qualification bytes before an additive update.

    A follow-up code review must add the returned digest to the tracked
    ``config/cot/eligibility-registry.json`` before any frozen binding can use it.
    The archive operation itself cannot authorize a manifest or replace old bytes.
    """
    path = _manifest_path()
    if path.is_symlink() or not path.is_file():
        raise CotEligibilityError("目前 COT 資格索引缺少一般檔案，不能保存歷史版本")
    manifest = load_manifest(path)
    raw = path.read_bytes()
    digest = hashlib.sha256(_canonical_bytes({k: v for k, v in manifest.items()
                                               if k != "manifest_sha256"})).hexdigest()
    if digest != manifest.get("manifest_sha256"):
        raise CotEligibilityError("目前 COT 資格索引 SHA-256 核驗失敗")
    root = path.parent
    history = root / "eligibility-history"
    if history.is_symlink():
        raise CotEligibilityError("COT 資格歷史目錄不得是 symbolic link")
    history.mkdir(exist_ok=True)
    destination = history / f"{digest}.json"
    if destination.exists():
        if destination.is_symlink() or destination.read_bytes() != raw:
            raise CotEligibilityError("COT 資格歷史 SHA 路徑已有不同 bytes")
        return destination
    try:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if destination.is_symlink() or destination.read_bytes() != raw:
            raise CotEligibilityError("COT 資格歷史 SHA 路徑已有不同 bytes") from None
        return destination
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return destination


def _reviewed_hashes(*, registry_path: Path | None = None) -> set[str]:
    return set(reviewed_eligibility_manifest_sha256s(registry_path=registry_path))


def load_manifest(path: Path | None = None, *, expected_sha256: str | None = None,
                  registry_path: Path | None = None) -> dict:
    if expected_sha256 is not None:
        if expected_sha256 not in _reviewed_hashes(registry_path=registry_path):
            raise CotEligibilityError("COT 資格歷史 SHA 未由目前程式版本核准")
        tracked_config = (Path(registry_path).parent.parent if registry_path is not None else None)
        path = _archived_manifest_path(expected_sha256, config_dir=tracked_config)
    elif path is None:
        path = _manifest_path()
    else:
        path = Path(path)
    try:
        if path.is_symlink() or not path.is_file():
            raise OSError("eligibility artifact must be a regular file")
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise CotEligibilityError("找不到可驗證的 COT 逐鍵資格索引") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise CotEligibilityError("COT 逐鍵資格索引版本無效")
    expected = manifest.get("manifest_sha256")
    body = dict(manifest)
    body.pop("manifest_sha256", None)
    actual = hashlib.sha256(_canonical_bytes(body)).hexdigest()
    if not isinstance(expected, str) or expected != actual or not isinstance(manifest.get("entries"), dict):
        raise CotEligibilityError("COT 逐鍵資格索引 SHA-256 不符")
    current_sha = current_eligibility_manifest_sha256(registry_path=registry_path)
    allowed = (_reviewed_hashes(registry_path=registry_path)
               if expected_sha256 is not None or path.parent.name == "eligibility-history"
               else {current_sha})
    if actual not in allowed or (expected_sha256 is not None and actual != expected_sha256):
        raise CotEligibilityError("COT 逐鍵資格索引未由目前程式版本核准")
    return manifest


def _validate_manifest_commitment(manifest: dict, *, registry_path: Path | None = None) -> bool:
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        return False
    body = dict(manifest)
    expected = body.pop("manifest_sha256", None)
    actual = hashlib.sha256(_canonical_bytes(body)).hexdigest()
    policy = manifest.get("release_time_policy")
    return (expected == actual and actual in _reviewed_hashes(registry_path=registry_path)
            and (policy is None or policy == RELEASE_TIME_POLICY)
            and isinstance(manifest.get("entries"), dict))


def authorize(key: str, fingerprint: str, idea: dict, packet: dict, *, manifest: dict | None = None,
              allow_legacy_release_time_policy: bool = False) -> dict | None:
    """Return a verified source-bound authorization, otherwise keep the key blocked."""
    manifest = load_manifest() if manifest is None else manifest
    if not _validate_manifest_commitment(manifest):
        return None
    release_policy = manifest.get("release_time_policy")
    if release_policy != RELEASE_TIME_POLICY and not allow_legacy_release_time_policy:
        # Normal ingest/generation is fail-closed until the policy-versioned
        # eligibility artifact is explicitly installed as current.
        return None
    entry = (manifest.get("entries") or {}).get(key)
    if not isinstance(entry, dict) or entry.get("status") != "verified":
        return None
    if entry.get("source_fingerprint") != fingerprint:
        return None
    current_source_sha = source_requirement_sha256(idea, packet)
    if entry.get("source_requirement_sha256") != current_source_sha:
        return None
    try:
        requirements = normalize_requirements(entry.get("requirements"))
    except (TypeError, ValueError, RuntimeError):
        return None
    if not requirements:
        return None
    verification = entry.get("verification")
    if not isinstance(verification, dict):
        return None
    if verification.get("source_requirement_sha256") != current_source_sha:
        return None
    if not isinstance(verification.get("cot_data_manifest_sha256"), str) or not re.fullmatch(
            r"[0-9a-f]{64}", verification["cot_data_manifest_sha256"]):
        return None
    if any(verification.get(name) is not True for name in _REQUIRED_ATTESTATIONS):
        return None
    evidence_sha = verification.get("verification_evidence_sha256")
    evidence_body = {k: v for k, v in verification.items() if k != "verification_evidence_sha256"}
    if not isinstance(evidence_sha, str) or evidence_sha != hashlib.sha256(_canonical_bytes(evidence_body)).hexdigest():
        return None
    normalized = [dict(row) for row in requirements]
    req_sha = hashlib.sha256(_canonical_bytes(normalized)).hexdigest()
    if verification.get("requirements_sha256") != req_sha:
        return None
    warmup_sha = verification.get("cot_warmup_manifest_sha256")
    warmup_ids = verification.get("cot_warmup_requirement_ids")
    required_warmup = _warmup_requirement_ids(normalized)
    if warmup_sha is not None:
        if (not isinstance(warmup_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", warmup_sha)
                or verification.get("historical_warmup_prefix") is not True
                or warmup_ids != required_warmup or not required_warmup):
            return None
    elif warmup_ids is not None or verification.get("historical_warmup_prefix") is True:
        return None
    binding = {
        "source_key": key,
        "source_fingerprint": fingerprint,
        "source_requirement_sha256": current_source_sha,
        "eligibility_manifest_sha256": manifest["manifest_sha256"],
        "cot_data_manifest_sha256": verification["cot_data_manifest_sha256"],
        "cot_live_feed_id": _live_feed_id(verification["cot_data_manifest_sha256"]),
        "requirements": normalized,
        "requirements_sha256": req_sha,
    }
    if release_policy is not None:
        binding["release_time_policy"] = release_policy
    if warmup_sha is not None:
        binding["cot_warmup_manifest_sha256"] = warmup_sha
        binding["cot_warmup_requirement_ids"] = list(warmup_ids)
    return binding


def verify_binding(binding: dict, *, manifest: dict | None = None) -> bool:
    """Verify a frozen COT binding against the code-pinned per-source release index."""
    if manifest is None:
        try:
            manifest = load_manifest(expected_sha256=binding.get("eligibility_manifest_sha256"))
        except CotEligibilityError:
            return False
    if not _validate_manifest_commitment(manifest) or not isinstance(binding, dict):
        return False
    key, fingerprint = binding.get("source_key"), binding.get("source_fingerprint")
    if not isinstance(key, str) or not isinstance(fingerprint, str):
        return False
    entry = (manifest.get("entries") or {}).get(key)
    if not isinstance(entry, dict) or entry.get("status") != "verified":
        return False
    if (entry.get("source_fingerprint") != fingerprint
            or entry.get("source_requirement_sha256") != binding.get("source_requirement_sha256")
            or binding.get("eligibility_manifest_sha256") != manifest.get("manifest_sha256")):
        return False
    verification = entry.get("verification")
    requirements = entry.get("requirements")
    try:
        normalized = [dict(item) for item in normalize_requirements(requirements)]
    except (TypeError, ValueError, RuntimeError):
        return False
    req_sha = hashlib.sha256(_canonical_bytes(normalized)).hexdigest()
    warmup_sha = verification.get("cot_warmup_manifest_sha256") if isinstance(verification, dict) else None
    warmup_ids = verification.get("cot_warmup_requirement_ids") if isinstance(verification, dict) else None
    expected_warmup_ids = _warmup_requirement_ids(normalized)
    if (not isinstance(binding.get("requirements"), list)
            or _canonical_bytes(binding["requirements"]) != _canonical_bytes(normalized)
            or binding.get("requirements_sha256") != req_sha
            or binding.get("cot_live_feed_id") != _live_feed_id(binding.get("cot_data_manifest_sha256", ""))
            or not isinstance(verification, dict)
            or binding.get("cot_data_manifest_sha256") != verification.get("cot_data_manifest_sha256")
            or binding.get("cot_warmup_manifest_sha256") != warmup_sha
            or binding.get("cot_warmup_requirement_ids") != warmup_ids
            or (warmup_sha is not None and (
                not isinstance(warmup_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", warmup_sha)
                or verification.get("historical_warmup_prefix") is not True
                or warmup_ids != expected_warmup_ids or not expected_warmup_ids))
            or (warmup_sha is None and (warmup_ids is not None
                or verification.get("historical_warmup_prefix") is True))
            or verification.get("source_requirement_sha256") != binding.get("source_requirement_sha256")
            or verification.get("requirements_sha256") != req_sha
            or binding.get("release_time_policy") != manifest.get("release_time_policy")
            or any(verification.get(name) is not True for name in _REQUIRED_ATTESTATIONS)):
        return False
    evidence_sha = verification.get("verification_evidence_sha256")
    evidence_body = {k: v for k, v in verification.items() if k != "verification_evidence_sha256"}
    return isinstance(evidence_sha, str) and evidence_sha == hashlib.sha256(_canonical_bytes(evidence_body)).hexdigest()


def verify_source_binding(code_dir: Path, binding: dict) -> bool:
    """Re-open the archived packet and prove its selected idea authorizes this binding."""
    try:
        from ..data import config
        from ..genflow import state as gen_state
        from . import dependencies, extract, packet, scan
        from .ingest import SourceArchive

        state = gen_state.read(Path(code_dir)) or {}
        capture = state.get("source_capture") or {}
        origin = state.get("origin") or {}
        if (capture.get("kind") != "inbox" or not _same_binding(capture.get("cot_binding"), binding)
                or not _same_binding(origin.get("cot_binding"), binding)):
            return False
        raw = SourceArchive(config.data_dir() / "source_archive").verify(capture.get("archive"))
        raw_sha = hashlib.sha256(raw).hexdigest()
        if raw_sha != capture.get("raw_sha256") or raw_sha != capture.get("archive", {}).get("sha256"):
            return False
        suffix = capture.get("archive", {}).get("suffix")
        blocks = extract.extract_bytes(raw, suffix)
        if "repair" in capture["archive"]:
            from .repair_source import replay
            _, parsed = replay(raw, blocks, capture["archive"]["repair"])
        else:
            parsed = packet.parse(blocks)
        key, fingerprint = capture.get("key"), capture.get("fingerprint")
        if key != binding.get("source_key") or fingerprint != binding.get("source_fingerprint"):
            return False
        group, idea_id = str(key).rsplit(":", 1)
        video_id, _ = scan.file_video_id(Path(capture.get("archive", {}).get("filename") or ""), parsed)
        parsed_text = extract.blocks_to_text(blocks)
        normalized_sha = hashlib.sha256(parsed_text.encode("utf-8")).hexdigest()
        if (video_id or f"doc-{normalized_sha[:10]}") != group:
            return False
        matches = [idea for idea in parsed.get("ideas") or [] if idea.get("id") == idea_id]
        if len(matches) != 1 or scan.idea_fingerprint(parsed, matches[0]) != fingerprint:
            return False
        classified = dependencies.classify_idea(matches[0], parsed)
        manifest = load_manifest(expected_sha256=binding.get("eligibility_manifest_sha256"))
        verified = authorize(key, fingerprint, matches[0], parsed, manifest=manifest,
                             allow_legacy_release_time_policy=True)
        return (classified.get("blocked") is True and verified is not None
                and _canonical_bytes(verified) == _canonical_bytes(binding))
    except Exception:
        return False


def apply_dependency(result: dict, *, key: str, fingerprint: str, idea: dict, packet: dict,
                     manifest: dict | None = None) -> dict:
    """Only an exact verified index entry may release a classifier-blocked idea."""
    if result.get("blocked") is not True:
        return result
    try:
        binding = authorize(key, fingerprint, idea, packet, manifest=manifest)
    except CotEligibilityError:
        binding = None
    if binding is None:
        return {**result, "eligibility_status": "blocked_unverified"}
    return {**result, "blocked": False, "label": None,
            "reason": "原作者 COT 條件已由逐鍵資料與無前視驗收核實。",
            "eligibility_status": "verified", "cot_binding": binding,
            "cot_requirements": binding["requirements"]}


def binding_for_source(key: str, fingerprint: str, idea: dict, packet: dict, *, manifest: dict | None = None):
    """Trusted server-side source binding, available only after complete verification."""
    return authorize(key, fingerprint, idea, packet, manifest=manifest)
