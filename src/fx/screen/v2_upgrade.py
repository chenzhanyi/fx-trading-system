"""User initiated, auditable v2 family upgrade declarations and freeze binding."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .v2_lineage import LineageError, LineageLedger


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _repo_root() -> Path:
    from ..data.config import ROOT
    return Path(ROOT).resolve()


def _git(root: Path, *args: str, check=True) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False)
    if check and result.returncode:
        raise LineageError("升級理由需提交至 Git；請在專案 Git repository 中操作")
    return result.stdout


def _git_hash(root: Path, commit: str, relative: str) -> str:
    content = _git(root, "show", f"{commit}:{relative}")
    if relative.endswith("規則單.md"):
        from ..stratgen.sheet import normalized_text
        content = normalized_text(content.decode("utf-8")).encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def _validate_committed_reason(intent: dict, frozen_at: str | None = None) -> dict:
    evidence = intent.get("source_evidence") or {}
    declaration = evidence.get("upgrade_declaration")
    if not isinstance(declaration, dict):
        raise LineageError("upgrade intent is missing its immutable reason document reference")
    root = _repo_root()
    reason_path = root / declaration.get("reason_doc", "")
    if reason_path.is_symlink() or not reason_path.is_file():
        raise LineageError("升級理由文件不存在或為symlink")
    raw = reason_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != declaration.get("reason_doc_sha256"):
        raise LineageError("升級理由文件內容已改變，與事前申報不符")
    doc = json.loads(raw)
    if (doc.get("rationale") != intent.get("rationale")
            or doc.get("tested_variant") != intent.get("tested_variant")
            or doc.get("target_version_id") != intent.get("version_id")
            or doc.get("family_id") != intent.get("family_id")
            or doc.get("symbol") != declaration.get("symbol")
            or doc.get("from_version_id") != declaration.get("from_version_id")
            or doc.get("from_sheet_sha256") != declaration.get("from_sheet_sha256")
            or doc.get("from_code_sha256") != declaration.get("from_code_sha256")
            or doc.get("from_frozen_at") != declaration.get("from_frozen_at")
            or doc.get("change_category") != declaration.get("change_category")
            or doc.get("development_only") is not True
            or doc.get("holdout_or_shadow_results_used") is not False):
        raise LineageError("升級理由文件與lineage intent不一致")
    relative = reason_path.resolve().relative_to(root).as_posix()
    commits = _git(root, "log", "-1", "--format=%H", "--", relative).decode().strip()
    if not commits:
        raise LineageError("升級理由文件尚未提交；請先 git commit 理由文件再凍結或送篩")
    committed = _git(root, "show", f"{commits}:{relative}")
    if hashlib.sha256(committed).hexdigest() != digest:
        raise LineageError("Git中的升級理由文件不是申報版本")
    old_code = declaration.get("from_strategy_code")
    old_dir = Path("strategies") / old_code
    expected_sheet = declaration["from_sheet_sha256"]
    expected_code = declaration["from_code_sha256"]
    if (_git_hash(root, commits, (old_dir / "規則單.md").as_posix()) != expected_sheet
            or _git_hash(root, commits, (old_dir / "strategy.py").as_posix()) != expected_code):
        raise LineageError("理由文件提交時舊凍結策略已被改動；必須先提交理由，再編輯策略")
    # Audit every committed source state since the old freeze. A result-driven edit
    # cannot be hidden by reverting the files before committing the reason document.
    freeze_time = declaration.get("from_frozen_at")
    if not freeze_time:
        raise LineageError("upgrade intent is missing the source freeze timestamp")
    source_paths = [(old_dir / "規則單.md").as_posix(), (old_dir / "strategy.py").as_posix()]
    prior_commits = set()
    for path in source_paths:
        prior_commits.update(_git(root, "log", "--format=%H", f"--since={freeze_time}", commits,
                                  "--", path).decode().splitlines())
    for prior_commit in prior_commits:
        if (_git_hash(root, prior_commit, source_paths[0]) != expected_sheet
                or _git_hash(root, prior_commit, source_paths[1]) != expected_code):
            raise LineageError("理由申報前Git歷史曾改動舊凍結規則或策略；不得事後補理由")
    commit_time = _git(root, "show", "-s", "--format=%cI", commits).decode().strip()
    declared = _utc(declaration["declared_at"])
    # Git's default commit timestamp has one-second precision; equality after
    # truncation still represents a commit made later in that wall-clock second.
    if _utc(commit_time) < declared.replace(microsecond=0):
        raise LineageError("理由文件的Git提交時間必須晚於申報，且早於升版凍結")
    if frozen_at is not None and _utc(commit_time) >= _utc(frozen_at):
        raise LineageError("升級理由文件必須先於升版凍結提交")
    return {"path": relative, "sha256": digest, "commit": commits, "committed_at": commit_time,
            "from_strategy_code": old_code, "from_version_id": declaration["from_version_id"]}


def _ledger_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    from ..data import config
    value = (config.settings().get("screen_v2") or {}).get("family_ledger")
    if not isinstance(value, str) or not value.strip():
        raise LineageError("screen_v2.family_ledger is not configured")
    result = Path(value)
    return result if result.is_absolute() else config.ROOT / result


_VALIDATION_GATES = ("5", "A5")


def _version_record(strategies_dir: Path, version: dict) -> dict | None:
    """Screening record of exactly this frozen version, if it is still on disk."""
    code = version.get("strategy_code")
    fingerprints = version.get("freeze_fingerprints") or {}
    path = strategies_dir / str(code) / "篩選記錄.json"
    if not isinstance(code, str) or path.is_symlink() or not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or record.get("code") != code
            or record.get("sheet_sha256") != fingerprints.get("sheet_sha256")
            or record.get("code_sha256") != fingerprints.get("code_sha256")
            or version.get("version_id") != f"{code}:v{record.get('version')}"):
        return None
    return record


def upgrade_block_reason(family: dict, symbol: str, *, strategies_dir: Path,
                         ledger: LineageLedger, validation_log: str | Path | None = None) -> str | None:
    """User ruling 2026-11-23: no new version after validation use or a first-round failure.

    Every existing version of the family is checked against the shared validation usage
    log (and its in-flight markers), its own screening record, and its first-round
    reservation. A reserved version whose outcome cannot be read fails closed. B's
    pre-screen tuning upgrade stays possible because the tuned-from version never entered
    the first round nor used validation.
    """
    from types import SimpleNamespace
    from . import core

    log = core.validation_log_path(validation_log)
    # 2026-12-08 裁定：參數全固定的舊版本轉成可調參數時，轉換前的版本封存為歷史，不再擋之後的升版。
    sealed = ledger.sealed_versions(symbol, family["family_id"])
    for version in family.get("versions") or []:
        version_id = version.get("version_id")
        if version_id in sealed:
            continue
        fingerprints = version.get("freeze_fingerprints") or {}
        ident = SimpleNamespace(code=version.get("strategy_code"),
                                sheet_sha256=fingerprints.get("sheet_sha256"),
                                code_sha256=fingerprints.get("code_sha256"))
        if core.validation_use_count(log, ident.code, ident.sheet_sha256, ident.code_sha256,
                                     read_only=ledger.read_only) or core.validation_pending_path(
                log, ident.code, ident.sheet_sha256, ident.code_sha256).exists():
            return f"{version_id} 已動用驗證段；按 11-23 裁定，此家族不得再升版"
        record = _version_record(strategies_dir, version)
        if record is not None:
            gates = record.get("gates") if isinstance(record.get("gates"), dict) else {}
            used = bool(record.get("validation_use")) or any(
                (gates.get(gid) or {}).get("status") in ("pass", "fail") for gid in _VALIDATION_GATES)
            # Revision 1 class A was judged on the nine-year window, which contains validation.
            lineage = record.get("lineage") or {}
            if (record.get("ruleset_id") == "two_round_v2" and lineage.get("classification") == "A"
                    and "development" in (record.get("ranges") or {})):
                used = True
            if used:
                return f"{version_id} 已動用驗證段；按 11-23 裁定，此家族不得再升版"
            if any(isinstance(g, dict) and g.get("status") == "fail" for g in gates.values()):
                return f"{version_id} 第一輪不合格；按 11-23 裁定，不合格直接否定，不得升版"
        elif ledger.first_round_reservation(symbol, family["family_id"], version_id) is not None:
            return (f"{version_id} 已進入第一輪但讀不到對應的篩選記錄（可能仍在篩選或中斷）；"
                    "結果未明前不得升版")
    return None


def _refuse_if_upgrade_blocked(family: dict, symbol: str, code_dir: Path, ledger: LineageLedger,
                               validation_log: str | Path | None) -> None:
    reason = upgrade_block_reason(family, symbol, strategies_dir=code_dir.parent, ledger=ledger,
                                  validation_log=validation_log)
    if reason is not None:
        raise LineageError(f"拒絕升版：{reason}")


def _regeneration_reason_commit(ledger, family, symbol, parent, prior, target, started_at):
    from ..stratgen.freeze import current_hashes

    intent = ledger.upgrade_intent(symbol, family["family_id"], target)
    if intent is None:
        if family["upgrades"] >= 2:
            raise LineageError(f"{symbol} 家族的兩次升版額度已用完")
        raise LineageError(f"請先用 screen-upgrade 為 {symbol} 的 {parent.name} 申報升版理由和測試變體，"
                           f"指定 --version-id {target}，並將理由文件提交 Git")
    if intent["bound"] and started_at is None:
        raise LineageError(f"目標版本 {target} 已凍結登記，不能重用這個代號")
    declaration = intent["source_evidence"].get("upgrade_declaration") or {}
    parent_id = prior["version_id"]
    fp = prior["freeze_fingerprints"]
    if (declaration.get("from_strategy_code") != parent.name or declaration.get("from_version_id") != parent_id
            or any(declaration.get("from_" + k) != fp.get(k) for k in ("sheet_sha256", "code_sha256"))):
        raise LineageError(f"{target} 的升版申報對應其他原策略或版本，不能沿用")
    if started_at is None and current_hashes(parent) != (fp["sheet_sha256"], fp["code_sha256"]):
        raise LineageError("原策略已改動，與事前申報的凍結版本不同")
    cutoff = _utc(started_at) if started_at is not None else datetime.now(timezone.utc)
    if _utc(intent["created_at"]) >= cutoff:
        raise LineageError("升版理由必須在建立重新生成任務前申報")
    reason = _validate_committed_reason(intent)
    if _utc(reason["committed_at"]) >= cutoff:
        raise LineageError("升版理由的 Git 提交必須早於重新生成任務")
    return reason["commit"]


def regeneration_family_source(parent: Path, family_hint: str | None, parent_version: int | None,
                               *, target: str | None = None, started_at: str | None = None) -> dict | None:
    """Look up the selected parent's immutable source. A new child also needs its own committed intent."""
    from ..genflow import state
    from ..genflow.source_capture import capture_identity, original_idea_reference
    from .v2_holdout_status import configured_paths
    from .v2_lineage import default_family_id

    path, _ = configured_paths()
    if path is None:
        return None
    try:
        path.stat()
    except FileNotFoundError:
        if path.is_symlink():
            raise LineageError("已設定的家族帳本連結無法讀取，請核對帳本位置") from None
        return None
    if not state.CODE_RE.fullmatch(parent.name) or parent.is_symlink():
        raise LineageError("無法核對重新生成的原策略")
    # Consult the registered code as well as the intake hint. An older qualified
    # strategy may have acquired its durable family name after it was imported.
    ledger = LineageLedger(path, read_only=True)
    registered = ledger.families_for_strategy_code(parent.name)
    if len(registered) > 1 or (registered and family_hint and family_hint not in registered):
        raise LineageError("原策略的家族與家族帳本不一致，請核對來源")
    family_id = next(iter(registered), family_hint or default_family_id(parent.name))
    symbols = ledger.symbols_for_family(family_id)
    if not symbols:
        return None
    family_source, classification, capture_verified = None, None, False
    parent_capture = capture_identity((state.read(parent) or {}).get("source_capture"))
    parent_id = f"{parent.name}:v{parent_version}"
    for symbol in symbols:  # freeze() binds every symbol already registered under this family.
        family = ledger.get_family(symbol, family_id)
        if target:
            if ledger.family_has_holdout(symbol, family_id):
                raise LineageError(f"{symbol} 家族已有保留段預約或使用紀錄，不能再升版")
            _refuse_if_upgrade_blocked(family, symbol, parent, ledger, None)
        versions = family["versions"]
        prior = next((v for v in versions if v["version_id"] == parent_id and v["strategy_code"] == parent.name), None)
        if prior is None:
            raise LineageError(f"{symbol} 家族未登記這個原策略的凍結版本，無法從它申報重新生成")
        expected_capture = prior["source_evidence"].get("original_input")
        if target:
            commit = _regeneration_reason_commit(ledger, family, symbol, parent, prior, target, started_at)
            if expected_capture is None:
                # Older freezes only hashed the prepared original. The user's
                # pre-edit Git commit can additionally attest the archived raw input.
                root = _repo_root()
                relative = (parent.resolve().relative_to(root) / state.STATE_NAME).as_posix()
                raw = _git(root, "show", f"{commit}:{relative}", check=False)
                if raw:
                    snapshot = json.loads(raw)
                    if not isinstance(snapshot, dict):
                        raise LineageError("升版理由提交中的原策略生成紀錄無法核實")
                    expected_capture = capture_identity(snapshot.get("source_capture"))
        if expected_capture is not None:
            if parent_capture != expected_capture:
                raise LineageError("原策略的封存身分與凍結或升版申報紀錄不同，請核對原件")
            capture_verified = True
        # Family references stay exactly as registered. Each version also has
        # its own original-idea copy, which may live under a different code.
        member_codes = {v["strategy_code"] for v in versions}
        originals = [original_idea_reference(parent.parent / name) for name in member_codes
                     if isinstance(name, str) and state.CODE_RE.fullmatch(name)]
        copy_ref = original_idea_reference(parent)
        source = family["source_evidence"]
        refs = [r for r in source["references"] if r["uri"].startswith("original-idea:")]
        if (not refs or any(ref not in originals for ref in refs)
                or copy_ref is None or copy_ref not in prior["source_evidence"].get("references", [])
                or (family_source is not None and source != family_source)):
            raise LineageError("原策略或家族原稿與登記的來源指紋不一致，請核對原件")
        if classification and classification != family["classification"]:
            raise LineageError("各品種已登記的家族分類不同，無法核對同一份重新生成版本")
        family_source = source
        classification = family["classification"]
    return {"family_id": family_id, "source_evidence": family_source, "classification": classification,
            "capture_verified": capture_verified}


def ensure_family_registered(code_dir: str | Path, symbol: str, *,
                             ledger_path: str | Path | None = None) -> bool:
    """Register a not-yet-screened frozen version's family before a pre-screen upgrade.

    B-class tuning upgrades the freshly frozen v1 before it ever enters the first round,
    so the family is not in the ledger yet (screening registers it on first submission).
    This registers the CURRENT frozen version exactly as screening would (same
    classification, family/version evidence, ``<code>:v<version>`` and freeze hashes) and
    nothing else: no first-round reservation, no family_n, no validation/holdout state.
    Returns True when it registered, False when the family already existed (left untouched).
    An old freeze needs a still-valid, explicitly audited qualification.
    """
    from ..stratgen.freeze import freeze_status, read_freeze

    code_dir = Path(code_dir)
    payload = read_freeze(code_dir)
    current = (payload or {}).get("current") if isinstance(payload, dict) else None
    from .legacy_review import screen_metadata
    meta = screen_metadata(code_dir, current)
    if not isinstance(meta, dict):
        raise LineageError("current freeze is not registered as v2 provenance")
    family_id, classification = meta.get("family_id"), meta.get("classification")
    if not isinstance(family_id, str) or classification not in ("A", "B"):
        raise LineageError("current v2 freeze has an invalid family or A/B classification")
    ledger = LineageLedger(_ledger_path(ledger_path))
    try:
        ledger.get_family(symbol, family_id)
        return False
    except LineageError:
        pass
    status = freeze_status(code_dir)
    if status.get("status") != "frozen" or status.get("deps_changed"):
        raise LineageError("current frozen artifacts must be unchanged before registering the family")
    ledger.register_family(symbol, family_id, classification, meta.get("family_source_evidence"),
                           version_evidence=meta.get("source_evidence"),
                           strategy_code=code_dir.name,
                           version_id=f"{code_dir.name}:v{int(current['version'])}",
                           freeze_fingerprints={"sheet_sha256": current["sheet_sha256"],
                                                "code_sha256": current["code_sha256"]})
    return True


MIGRATION_CATEGORY = "tunable_range_migration"


def declare_upgrade(code_dir: str | Path, *, symbol: str, rationale: str,
                    tested_variant: str, ledger_path: str | Path | None = None,
                    version_id: str | None = None,
                    change_category: str = "implementation_fidelity",
                    validation_log: str | Path | None = None,
                    migration: dict | None = None) -> dict:
    """Declare the reason while the current frozen artifacts are still unchanged.

    `version_id` is the intended next immutable ID, normally ``<code>:v<sheet version>``.
    The old frozen identity is copied into the intent and checked again during binding.

    migration（2026-12-08 裁定）：參數全固定的版本轉成可調參數的流程遷移。家族分類 A→B、
    轉換前版本封存為歷史、不計升版次數、不受「第一輪不合格／已動用驗證段不得升版」限制；
    migration 的內容（含驗證段是否已被看過）寫進理由文件與家族帳本。
    """
    from ..stratgen.freeze import freeze_status, read_freeze

    code_dir = Path(code_dir)
    payload = read_freeze(code_dir)
    current = (payload or {}).get("current") if isinstance(payload, dict) else None
    from .legacy_review import screen_metadata
    meta = screen_metadata(code_dir, current)
    if not isinstance(current, dict) or not isinstance(meta, dict):
        raise LineageError("current freeze is not registered as v2 provenance")
    status = freeze_status(code_dir)
    if status.get("status") != "frozen" or status.get("deps_changed"):
        raise LineageError("declare the upgrade before editing: current frozen artifacts must be unchanged")
    family_id, classification = meta.get("family_id"), meta.get("classification")
    source = copy.deepcopy(meta.get("source_evidence"))
    if not isinstance(family_id, str) or not isinstance(source, dict):
        raise LineageError("current v2 freeze is missing family identity/evidence")
    ledger = LineageLedger(_ledger_path(ledger_path))
    family = ledger.get_family(symbol, family_id)
    if migration is not None:
        if classification != "A" or family["classification"] not in ("A", "B"):
            raise LineageError("只有參數全固定的版本可以轉成可調參數")
        change_category = MIGRATION_CATEGORY
    else:
        if family["classification"] != classification:
            raise LineageError("current freeze classification differs from the immutable family")
        if not any(v["strategy_code"] == code_dir.name and v["version_id"] == f"{code_dir.name}:v{current['version']}"
                   for v in family["versions"]):
            raise LineageError("current frozen version is not registered in the v2 family ledger")
        _refuse_if_upgrade_blocked(family, symbol, code_dir, ledger, validation_log)
    intended = version_id or f"{code_dir.name}:v{int(current['version']) + 1}"
    if intended == f"{code_dir.name}:v{current['version']}":
        raise LineageError("upgrade target must be a new frozen version")
    categories = {"implementation_fidelity", "cost_or_lot_risk_control", "engine_capability",
                  "rule_parameter_adjustment", *((MIGRATION_CATEGORY,) if migration is not None else ())}
    if change_category not in categories:
        raise LineageError(f"change_category must be one of {sorted(categories)}")
    declared_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    document = {"schema": "screen_v2_upgrade_reason_v1", "symbol": symbol,
        "family_id": family_id, "target_version_id": intended,
        "from_strategy_code": code_dir.name,
        "from_version_id": f"{code_dir.name}:v{current['version']}",
        "from_version": int(current["version"]),
        "from_frozen_at": current.get("frozen_at"),
        "from_sheet_sha256": current["sheet_sha256"], "from_code_sha256": current["code_sha256"],
        "rationale": rationale.strip(), "tested_variant": tested_variant.strip(),
        "change_category": change_category, "declared_at": declared_at,
        "development_only": True, "holdout_or_shadow_results_used": False,
        "sheet_reference_note": "此理由以獨立文件保存；規則單引用本文件路徑，不在凍結記錄段內改寫凍結規則。"}
    if migration is not None:
        document["migration"] = migration
    from ..data.config import ROOT
    root = Path(ROOT).resolve()
    try:
        rel_code_dir = code_dir.resolve().relative_to(root).as_posix()
    except ValueError:
        raise LineageError("升級理由文件必須位於專案策略目錄內") from None
    if not rel_code_dir.startswith("strategies/"):
        raise LineageError("升級理由文件必須位於專案策略目錄內")
    suffix = re.sub(r"[^A-Za-z0-9_-]", "_", intended)
    document_path = root / rel_code_dir / f"screen_v2_upgrade_{suffix}.json"
    if document_path.exists() or document_path.is_symlink():
        try:
            old_doc = json.loads(document_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old_doc = None
        comparable = dict(document)
        if isinstance(old_doc, dict):
            comparable["declared_at"] = old_doc.get("declared_at")
        if old_doc is None or any(old_doc.get(key) != value for key, value in comparable.items()):
            raise LineageError("此版本已存在不同升級理由文件，理由不可覆寫")
        raw_doc = document_path.read_bytes()
        document = old_doc
    else:
        raw_doc = (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
        document_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{document_path.name}.", dir=document_path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw_doc)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, document_path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    source["upgrade_declaration"] = {
        "symbol": symbol,
        "from_version_id": f"{code_dir.name}:v{current['version']}",
        "from_strategy_code": code_dir.name,
        "from_version": int(current["version"]),
        "from_frozen_at": current.get("frozen_at"),
        "from_sheet_sha256": current["sheet_sha256"],
        "from_code_sha256": current["code_sha256"],
        "change_category": change_category,
        "reason_doc": (Path(rel_code_dir) / document_path.name).as_posix(),
        "reason_doc_sha256": hashlib.sha256(raw_doc).hexdigest(),
        "declared_at": document["declared_at"],
    }
    if migration is not None:
        return ledger.migrate_to_tunable(
            symbol, family_id, from_version_id=f"{code_dir.name}:v{current['version']}", to_version_id=intended,
            strategy_code=code_dir.name,
            freeze_fingerprints={"sheet_sha256": current["sheet_sha256"], "code_sha256": current["code_sha256"]},
            version_evidence=meta.get("source_evidence"), rationale=rationale, tested_variant=tested_variant,
            source_evidence=source, validation_seen=bool(migration.get("validation_seen")), detail=migration)
    ledger.declare_upgrade(symbol, family_id, intended, rationale, tested_variant, source)
    # The ledger returns the raw row (source_evidence as JSON text); callers such as
    # retune read upgrade_declaration from it, so hand back the parsed intent.
    return ledger.upgrade_intent(symbol, family_id, intended)


def bind_frozen_version(code_dir: str | Path, symbol: str, frozen_record: dict | None = None,
                        *, ledger_path: str | Path | None = None,
                        validation_log: str | Path | None = None) -> dict | None:
    """Bind actual freeze hashes to the matching pre-edit intent; no intent means refuse."""
    from ..stratgen.freeze import read_freeze

    code_dir = Path(code_dir)
    if frozen_record is None:
        payload = read_freeze(code_dir)
        frozen_record = (payload or {}).get("current") if isinstance(payload, dict) else None
    from .legacy_review import screen_metadata
    meta = screen_metadata(code_dir, frozen_record)
    if not isinstance(frozen_record, dict) or not isinstance(meta, dict):
        return None
    family_id = meta.get("family_id")
    version_id = f"{code_dir.name}:v{int(frozen_record['version'])}"
    ledger = LineageLedger(_ledger_path(ledger_path))
    family = ledger.get_family(symbol, family_id)
    current = next((v for v in family["versions"]
                    if v["strategy_code"] == code_dir.name and v["version_id"] == version_id), None)
    if current is not None:
        # Idempotent re-binding verifies the same artifacts via ledger's immutable checks.
        return ledger.register_family(symbol, family_id, family["classification"],
            family["source_evidence"], version_evidence=meta["source_evidence"],
            strategy_code=code_dir.name, version_id=version_id,
            freeze_fingerprints={"sheet_sha256": frozen_record["sheet_sha256"],
                                 "code_sha256": frozen_record["code_sha256"]})
    intent = ledger.upgrade_intent(symbol, family_id, version_id)
    if intent is None:
        raise LineageError("此 v2 家族升版必須在編輯前申報理由，請先執行 screen-upgrade")
    declaration = (intent.get("source_evidence") or {}).get("upgrade_declaration")
    if (not isinstance(declaration, dict)
            or declaration.get("from_version_id") not in {v["version_id"] for v in family["versions"]}
            or declaration.get("from_sheet_sha256") is None
            or declaration.get("from_code_sha256") is None
            or not frozen_record.get("frozen_at")
            or _utc(intent["created_at"]) >= _utc(frozen_record["frozen_at"])):
        raise LineageError("upgrade declaration does not precede this frozen artifact")
    _validate_committed_reason(intent, frozen_record["frozen_at"])
    prior = next(v for v in family["versions"] if v["version_id"] == declaration["from_version_id"])
    prior_fp = prior["freeze_fingerprints"]
    same_strategy = prior["strategy_code"] == code_dir.name
    if (prior_fp.get("sheet_sha256") != declaration["from_sheet_sha256"]
            or prior_fp.get("code_sha256") != declaration["from_code_sha256"]
            or (same_strategy and int(frozen_record["version"]) <= int(declaration["from_version"]))):
        raise LineageError("upgrade target is not based on the declared current family version")
    if family["source_evidence"] != meta.get("family_source_evidence"):
        raise LineageError("upgrade changed the immutable family source identity")
    # Re-check at binding: a first round may have failed or used validation after the declaration.
    _refuse_if_upgrade_blocked(family, symbol, code_dir, ledger, validation_log)
    return ledger.bind_upgrade(symbol, family_id, version_id, code_dir.name,
        {"sheet_sha256": frozen_record["sheet_sha256"], "code_sha256": frozen_record["code_sha256"]},
        meta["source_evidence"])


def validate_registered_upgrade(code_dir: str | Path, symbol: str, *,
                                ledger_path: str | Path | None = None) -> dict | None:
    """Revalidate a registered upgrade's committed rationale immediately before screening."""
    from ..stratgen.freeze import read_freeze

    code_dir = Path(code_dir)
    payload = read_freeze(code_dir)
    current = (payload or {}).get("current") if isinstance(payload, dict) else None
    from .legacy_review import screen_metadata
    meta = screen_metadata(code_dir, current)
    if not isinstance(meta, dict):
        return None
    version_id = f"{code_dir.name}:v{int(current['version'])}"
    family = LineageLedger(_ledger_path(ledger_path)).get_family(symbol, meta["family_id"])
    version = next((row for row in family["versions"] if row["version_id"] == version_id), None)
    if version is None:
        raise LineageError("凍結版本尚未登錄在兩輪制家族資料庫")
    if version.get("upgrade_reason") is None:
        return None
    intent = LineageLedger(_ledger_path(ledger_path)).upgrade_intent(symbol, meta["family_id"], version_id)
    if intent is None or intent.get("bound") != 1:
        raise LineageError("升級版本缺少已綁定的事前申報")
    return _validate_committed_reason(intent, current.get("frozen_at"))
