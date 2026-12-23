"""Version-bound, auditable decisions for freezes predating the two-round declaration."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from ..genflow import state as flow
from ..shadow.transfer import sha256_file
from ..stratgen import freeze as freezing
from ..stratgen.sheet import CODE_NAME, SHEET_NAME, param_default, param_range, parse
from .legacy_history import (IDENTITY, SHA, EvidenceError, document, historical_evidence, locations,
                             safe_child, stamp)
from .v2_lineage import LineageError, default_family_id, frozen_metadata
from .v2_rules import canonical_hash

RECEIPT_NAME = "舊版處置.json"
ORIGINAL = f"{flow.SOURCE_DIR}/{flow.ORIGINAL_NAME}"
STATUSES = {"qualify": "qualified", "defer": "deferred", "review": "review",
            "close_review": "closed", "reopen": "review", "preserve": "preserved"}
PUBLIC_FIELDS = ("code", *IDENTITY, "category", "action", "status", "reason", "at", "note",
                 "classification", "family_id", "source_key", "source_fingerprint", "revision")


class LegacyReviewError(ValueError):
    """The requested disposition cannot be bound to the evidence presented."""


def _directory(code_dir):
    directory = Path(code_dir)
    if directory.is_symlink() or directory.parent.is_symlink() or not directory.is_dir():
        raise LegacyReviewError("策略目錄無法安全讀取")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", directory.name):
        raise LegacyReviewError("策略代號格式無效")
    return directory


def disposition_lock(code_dir):
    """Serialize decisions across web processes and coordinator reconciliation."""
    from .core import _file_lock
    directory = _directory(code_dir)
    lock = safe_child(directory.parent.parent, f".cache/screen/legacy-review/{directory.name}.lock")
    return _file_lock(lock)


@lru_cache(maxsize=512)
def _digest(path, identity):
    return sha256_file(path) if identity else None


def digest(path):
    return _digest(path, stamp(path))


def _utc(value):
    if not isinstance(value, str):
        raise EvidenceError("證據未記錄有效時間")
    stamp_utc = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp_utc.tzinfo is None:
        raise EvidenceError("時間缺少 UTC 偏移")
    return stamp_utc.astimezone(timezone.utc)


@lru_cache(maxsize=128)
def _original_packet(path, identity):
    from ..inbox import extract, packet, scan
    if identity is None or identity[2] > 64 * 1024 * 1024:
        raise EvidenceError("原始交接包缺漏或大小超出讀取限制")
    try:
        blocks = extract.extract_bytes(path.read_bytes(), path.suffix)
    except extract.ExtractError as exc:
        raise EvidenceError("原始交接包無法解析") from exc
    pk = packet.parse(blocks)
    if not pk.get("is_packet"):
        raise EvidenceError("原始交接包格式無效")
    video, _ = scan.file_video_id(path, pk)
    group = video or "doc-" + hashlib.sha256(extract.blocks_to_text(blocks).encode()).hexdigest()[:10]
    result = {}
    for idea in pk["ideas"]:
        key = f"{group}:{idea['id']}"
        if key in result:
            raise EvidenceError("交接包內有重複想法代號")
        result[key] = scan.idea_fingerprint(pk, idea)
    return result


def _origin(directory, state, evidence):
    from ..inbox.lineage import family_id_for_key

    origin = state.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "收件庫":
        raise EvidenceError("缺少可核對的收件來源及家族")
    key, fingerprint = origin.get("key"), origin.get("fingerprint")
    if not isinstance(fingerprint, str) or not SHA.fullmatch(fingerprint):
        raise EvidenceError("收件來源的完整 SHA-256 缺漏")
    family = family_id_for_key(key)
    explicit = [value for value in (state.get("family_id"), origin.get("family_id"), origin.get("parent_family_id"))
                if value is not None]
    if any(value != family for value in explicit):
        raise EvidenceError("流程家族與原始收件想法的家族不符")
    book = document(directory.parent / "_收件庫.json") or {}
    ideas = book.get("ideas") or {}
    row = ideas.get(key)
    if (not isinstance(row, dict) or row.get("code") != directory.name or row.get("fingerprint") != fingerprint
            or not origin.get("plan") or row.get("plan") != origin["plan"]
            or not origin.get("path") or row.get("source_file") != origin["path"]
            or any(other != key and isinstance(v, dict) and v.get("code") == directory.name for other, v in ideas.items())):
        raise EvidenceError("來源代號、計劃、原檔或指紋與收件庫導入紀錄不符")
    packet = safe_child(directory.parent.parent, origin["path"])
    source_hash = digest(packet)
    if _original_packet(packet, stamp(packet)).get(key) != fingerprint:
        raise EvidenceError("原始交接包的想法指紋不符")
    original = evidence["files"].get(ORIGINAL)
    capture = state.get("source_capture")
    if not original or (capture is not None and (not isinstance(capture, dict)
            or capture.get("key") != key or capture.get("fingerprint") != fingerprint
            or capture.get("raw_sha256") != source_hash or capture.get("prepared_sha256") != original)):
        raise EvidenceError("導入時保存的原檔或策略來源文字指紋不符")
    evidence.update(source_key=key, source_fingerprint=fingerprint, family_id=family,
                    source_packet_sha256=source_hash, source_plan=origin["plan"])
    return family


def _git(root, *args):
    try:
        p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=8, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvidenceError("無法核對首次凍結時的版本庫原件") from exc
    return p.stdout


def _at_first_freeze(directory, freeze, state, evidence):
    """The mutable working copy alone cannot establish what was known before results."""
    root = directory.parent.parent
    base = directory.relative_to(root).as_posix()
    target = f"{base}/{freezing.FREEZE_NAME}"
    commit = _git(root, "log", "--diff-filter=A", "-1", "--format=%H", "--", target).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise EvidenceError("找不到首次凍結的原始提交")
    old = json.loads(_git(root, "show", f"{commit}:{target}"))["current"]
    current = freeze["current"]
    if ({k: v for k, v in old.items() if k != "deps_confirmed"} !=
            {k: v for k, v in current.items() if k != "deps_confirmed"}):
        raise EvidenceError("當前凍結證據與首次提交不同")
    then = json.loads(_git(root, "show", f"{commit}:{base}/{flow.STATE_NAME}"))
    if any(then.get(k) != state.get(k) for k in ("code", "symbol", "state", "steps", "origin", "verify",
                                                  "review", "source_capture", "family_id")):
        raise EvidenceError("凍結時的生成、修訂或抽查紀錄與現在不同")
    original_verify = json.loads(_git(root, "show", f"{commit}:{base}/{freezing.VERIFY_NAME}"))
    if (original_verify.get("passed") is not True or original_verify.get("time") != old.get("verify_time")
            or any(original_verify.get(k) != old.get(k) for k in (*IDENTITY, "trades_sha256", "data_range"))
            or original_verify.get("n_trades") != evidence["trade_count"]):
        raise EvidenceError("首次凍結時的原始校驗無法與當前版本相連")
    for name in (ORIGINAL, CODE_NAME, SHEET_NAME, *evidence["review_files"]):
        if hashlib.sha256(_git(root, "show", f"{commit}:{base}/{name}")).hexdigest() != evidence["files"][name]:
            raise EvidenceError(f"{name} 與首次凍結時的原件不同")
    evidence["freeze_commit"] = commit


def _optimizer_proof(directory, state):
    """Unreadable history cannot be interpreted as zero experiments."""
    from ..data import config
    root = config.path("runs_dir") / "_optimization"
    if root.is_symlink() or not root.is_dir():
        raise EvidenceError("調優歷史目錄缺漏，無法證明未做結果驅動的修改")
    for batch in root.iterdir():
        if batch.is_symlink():
            raise EvidenceError("調優歷史含無法核實的連結")
        if not batch.is_dir():
            continue
        data = document(batch / "batch.json")
        if not isinstance(data, dict) or not isinstance(data.get("strategy"), str):
            raise EvidenceError("有調優批次的識別紀錄缺漏或格式無效")
        if (data["strategy"] == directory.name
                or default_family_id(data["strategy"]) == default_family_id(directory.name)):
            raise EvidenceError("本策略或同家族有調優歷史，不能補作固定參數 A 類")
    origin = state["origin"]
    if any(record.get(k) for record in (origin, state) for k in ("optimization_history", "tuning_history")):
        raise EvidenceError("原始流程記載調優歷史")
    tune = safe_child(directory.parent.parent, ".cache/tune-batch")
    if not tune.exists():
        return
    for batch in tune.iterdir():
        if batch.is_symlink():
            raise EvidenceError("調優批次目錄是連結")
        if not batch.is_dir():
            continue
        book = document(batch / "state.json")
        if not isinstance(book, dict) or not isinstance(book.get("strategies"), dict):
            raise EvidenceError("調優批次記錄缺漏或格式無效")
        if directory.name in book["strategies"]:
            raise EvidenceError("已有調優批次記錄，不能補作 A 類")


def _ledger(directory, metadata, current, symbol, authorization):
    """Read only. Registration and all sample reservations belong to ordinary screening."""
    path = locations(directory.parent.parent)[3]
    if path.is_symlink():
        raise EvidenceError("家族帳本指向符號連結")
    if stamp(path) is None:
        return False
    family = metadata["family_id"]
    aliases = (family, default_family_id(directory.name))
    source_sha = metadata["family_source_evidence"]["references"][0]["sha256"]
    expected = {k: current[k] for k in IDENTITY[1:]}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        families = db.execute("SELECT * FROM families WHERE symbol=?", (symbol,)).fetchall()
        for row in families:
            refs = json.loads(row["source_evidence"])["references"]
            if row["family_id"] not in aliases and not any(r.get("sha256") == source_sha for r in refs):
                continue
            if (not authorization or row["family_id"] != family or row["classification"] != "A"
                    or row["source_hash"] != canonical_hash(metadata["family_source_evidence"])):
                raise EvidenceError("原來源或同名家族已登記，須按既有家族處理")
        versions = db.execute("SELECT * FROM versions WHERE strategy_code=? OR (symbol=? AND family_id=?)",
                              (directory.name, symbol, family)).fetchall()
        if not versions:
            return False
        version_id = f"{directory.name}:v{current['version']}"
        bound = next((v for v in versions if (v["symbol"], v["family_id"], v["version_id"]) ==
                      (symbol, family, version_id)), None)
        if (not authorization or bound is None or bound["sequence"] != 1 or bound["upgrade_reason"] is not None
                or json.loads(bound["freeze_fingerprints"]) != expected
                or json.loads(bound["source_evidence"]) != metadata["source_evidence"]
                or any(v["strategy_code"] == directory.name and (v["symbol"], v["family_id"]) !=
                       (symbol, family) for v in versions)):
            raise EvidenceError("既有家族或版本指紋不符，不能補作新的首版")
        reservation = db.execute("""SELECT created_at FROM first_round_reservations
                                   WHERE symbol=? AND family_id=? AND version_id=?""",
                                 (symbol, family, version_id)).fetchone()
        # SQLite timestamps have millisecond precision.
        at = _utc(authorization["at"])
        floor = at.replace(microsecond=(at.microsecond // 1000) * 1000)
        return bool(reservation and _utc(reservation["created_at"]) >= floor)


def _confirmed_anchor_backfill(current, record):
    """Only a confirmed replay of the fixed historical anchor can add M1 rows."""
    original = current.get("data_range")
    replay = record.get("data_range")
    confirmed = current.get("deps_confirmed")
    if not all(isinstance(x, dict) for x in (original, replay, confirmed)):
        return False
    before, after = original.get("m1_rows"), replay.get("m1_rows")
    return (type(before) is int and type(after) is int and 0 < before < after
            and replay == {**original, "m1_rows": after}
            and _utc(original.get("warmup_from")) <= _utc(original["start"])
            and confirmed.get("verify_time") == record["time"]
            and _utc(record["time"]) >= _utc(current["frozen_at"])
            and confirmed.get("trades_sha256") == current["trades_sha256"]
            and isinstance(record.get("deps"), dict) and confirmed.get("deps") == record["deps"]
            and SHA.fullmatch(str(record["deps"].get("simulation_sha256"))) is not None)


def _verify(directory, current, record, sheet, evidence, *, fixed_anchor=False):
    from .v2_rules import load_rules
    if (not isinstance(record, dict) or record.get("code") != directory.name
            or type(record.get("version")) is not int or any(record.get(k) != current[k] for k in IDENTITY)
            or record.get("symbol") != sheet.info_value("品種") or record.get("timeframe") != sheet.info_value("判定週期")
            or record.get("passed") is not True or not isinstance(record.get("checks"), list) or not record["checks"]
            or not all(isinstance(c, dict) and c.get("passed") is True for c in record["checks"])):
        raise EvidenceError("原版校驗的版本、指紋、品種或通過項目無法核實")
    if not SHA.fullmatch(str(current.get("trades_sha256"))) or record.get("trades_sha256") != current["trades_sha256"]:
        raise EvidenceError("校驗成交指紋與此凍結版本不符")
    n = record.get("n_trades")
    if type(n) is not int or n < 0:
        raise EvidenceError("校驗成交數缺漏或無效")
    if "n_long" in record or "n_short" in record:
        counts = [record.get(k) for k in ("n_long", "n_short")]
        if any(type(c) is not int or c < 0 for c in counts) or sum(counts) != n:
            raise EvidenceError("原校驗的多單、空單及總成交數不一致")
    period = record.get("data_range")
    if (_utc(current["verify_time"]) > _utc(current["frozen_at"])
            or _utc(record["time"]) < _utc(current["verify_time"])):
        raise EvidenceError("原校驗與凍結時間的先後無法核實")
    if not isinstance(period, dict) or (period != current.get("data_range")
                                        and not (fixed_anchor and _confirmed_anchor_backfill(current, record))):
        raise EvidenceError("校驗與凍結的原始資料區間不同")
    bounds = load_rules().config["intervals"]["b_tune"]
    if not _utc(bounds["start"]) <= _utc(period["start"]) < _utc(period["end"]) <= _utc(bounds["end_exclusive"]):
        raise EvidenceError("原始校驗的區間不完整或超出調參段")
    evidence.update(verify_passed=True, verify_start=period["start"], verify_end=period["end"],
                    trades_sha256=current["trades_sha256"], trade_count=n, verify_time=record.get("time"))
    return n


def _no_ai_work(step):
    if not freezing._ai_never_ran(step):
        return False
    calls = step.get("calls")
    usage = [c.get("usage") for c in calls] if isinstance(calls, list) and calls else [step.get("usage")]
    return all(isinstance(u, dict) and all(type(u.get(k)) is int and u[k] == 0
               for k in ("input_tokens", "output_tokens")) for u in usage)


def _derive(directory, state, freeze, sheet, record, evidence, family):
    from ..stratgen.retune import RetuneRefused, read_defaults
    from ..stratgen.sizing import verification_sizing_issue
    current = freeze["current"]
    validation_log, holdout_log, _, _ = locations(directory.parent.parent)
    if not stamp(validation_log) or not stamp(holdout_log):
        raise EvidenceError("驗證段或保留段的原始使用帳本缺漏")
    prior_import = document(directory.parent / "_收件庫.json")["ideas"][evidence["source_key"]]
    if prior_import.get("released"):
        raise EvidenceError("同一來源曾以其他代號退回或封存，須先複核原家族及歷史嘗試")
    deps = freezing.effective_deps(current)
    if (not isinstance(deps, dict) or not deps.get("files") or not SHA.fullmatch(str(deps.get("combined")))
            or deps != record.get("deps") or freezing.changed_deps(deps)):
        raise EvidenceError("校驗與凍結的系統依賴指紋尚未確認，須在原校驗區間核對成交")
    for checked in (record, state.get("verify")):
        if issue := verification_sizing_issue(directory, checked):
            raise EvidenceError(issue)
    if current["version"] != 1 or len(freeze["history"]) != 1:
        raise EvidenceError("舊版已有升版歷程，須循既有家族升版紀錄複核")
    if state.get("state") != "frozen" or state.get("code") != directory.name or state.get("symbol") != record["symbol"]:
        raise EvidenceError("生成流程尚未完成或身分不符")
    if (flow.review_freeze_issue(state) or state["verify"].get("n_trades") != evidence["trade_count"]
            or state["verify"].get("passed") is not True):
        raise EvidenceError("原版生成流程缺少相符的校驗及抽查結論")
    steps = state.get("steps")
    if (not isinstance(steps, list) or not steps or not all(isinstance(s, dict) for s in steps)
            or steps[-1].get("step") != "freeze" or not steps[-1].get("finished")):
        raise EvidenceError("生成步驟或最後凍結紀錄缺漏")
    bad = [s["step"] for s in steps if s.get("step") in {"sheet", "ruling", "impl", "verify", "review"}
           and (s.get("outcome") != "ok" or not s.get("finished")) and not _no_ai_work(s)]
    if bad:
        raise EvidenceError("生成過程有未通過的 " + "、".join(dict.fromkeys(bad)) + " 步驟，無從證明沒有依結果修改")
    if any(s.get("step") not in {"sheet", "ruling", "impl", "verify", "review", "freeze"} for s in steps):
        raise EvidenceError("生成步驟包含無法核實的修改歷程")
    intervals = [(_utc(s["started"]), _utc(s["finished"])) for s in steps]
    if any(start > end or (i and start < intervals[i-1][1]) for i, (start, end) in enumerate(intervals)):
        raise EvidenceError("原始生成步驟的起迄時間次序不一致")
    if not sheet.section("參數表") or sheet.bad_param_lines:
        raise EvidenceError("原始規則單的參數表不完整")
    source = (directory / CODE_NAME).read_text(encoding="utf-8")
    try:
        defaults = read_defaults(source)
    except (RetuneRefused, SyntaxError, TypeError, ValueError) as exc:
        raise EvidenceError("無法核實原始程式的預設參數") from exc
    fixed = {p.name: param_default(p) for p in sheet.params}
    if (len(fixed) != len(sheet.params) or canonical_hash(fixed) != canonical_hash(defaults)
            or any(fixed[p.name] is None or param_range(p) != (fixed[p.name], fixed[p.name]) for p in sheet.params)):
        raise EvidenceError("規則單與原始程式的參數未能核實為固定值")
    raw = freezing._build_v2_provenance(directory, sheet, current["sheet_sha256"], current["code_sha256"])
    if not raw or raw.get("classification") != "A":
        raise EvidenceError("按現行分類依據，無法從原件證明固定參數與受控生成歷程")
    _optimizer_proof(directory, state)
    superseded = safe_child(directory, ".versions/superseded")
    if superseded.exists():
        raise EvidenceError("策略另有被取代的生成產物，需人工核對修改歷程")
    if (state.get("source_capture", {}).get("cot_binding") or current.get("cot_binding")
            or re.search(r"\bCOT_REQUIREMENTS\b|\bctx\.cot\b", source)):
        raise EvidenceError("來源另有調優或外部資料綁定，需要專案複核")
    files = []
    for key in ("sample", "report"):
        name = state["review"].get(key)
        if not isinstance(name, str) or Path(name).name != name or not name.endswith(".md"):
            raise EvidenceError("原版抽樣或抽查報告缺漏")
        name = f"抽查/{name}"
        if not (actual := digest(safe_child(directory, name))):
            raise EvidenceError("原版抽樣或抽查報告無法讀取")
        evidence["files"][name] = actual
        files.append(name)
    evidence["review_files"] = files
    _at_first_freeze(directory, freeze, state, evidence)
    raw["family_id"] = family
    raw["family_source_evidence"] = {**raw["family_source_evidence"], "family_id": family}
    frozen_metadata(directory.name, {"screen_v2": raw}, check_sources=True)
    return raw


def _history_reason(history):
    """Sample-usage facts that a new judgement cannot undo.

    Ruling 2026-12-06 (per the 2026-11-23 plan): an archived old-system screening verdict for the
    same version and fingerprint is kept as history only; it no longer preserves the old verdict
    or refuses a new two-round judgement. Validation/holdout usage stays binding.
    """
    if history["fixed_anchor"]:
        return "固定黃金舊制錨點，依現行規則保留原判，永不補作 A/B 或重判"
    if uses := history["validation_uses"]:
        return f"此凍結版本已使用驗證段 {uses[0]['start'][:10]} 至 {uses[0]['end'][:10]}（不含終點），保留原紀錄"
    if history["holdout_uses"]:
        return "此策略有保留段使用紀錄，舊帳未記錄版本指紋，須保留使用痕跡"
    if history["validation_pending"]:
        return "此凍結版本已有未結束的驗證段使用紀錄，需核對原工作"
    return None


def _assess(directory, authorization):
    evidence = {"files": {}, "verify_passed": False, "source_key": None, "source_fingerprint": None,
                "trade_count": None, "family_id": None}
    result = {"code": directory.name, **dict.fromkeys(IDENTITY), "category": "invalid", "classification": None,
              "reason": "", "evidence": evidence}
    metadata = None
    try:
        for name in (freezing.FREEZE_NAME, SHEET_NAME, CODE_NAME, freezing.VERIFY_NAME, flow.STATE_NAME, ORIGINAL):
            evidence["files"][name] = digest(safe_child(directory, name))
        freeze = document(directory / freezing.FREEZE_NAME)
        if not isinstance(freeze, dict) or not isinstance(current := freeze.get("current"), dict):
            raise EvidenceError("沒有可核實的原始凍結版本")
        result.update({k: current.get(k) for k in IDENTITY})
        if "screen_v2" in current:
            frozen_metadata(directory.name, current, check_sources=True)
            result.update(category="native", reason="此凍結版本已有原生兩輪制來源聲明")
            return result, None
        if (freeze.get("code") != directory.name or type(current.get("version")) is not int or current["version"] < 1
                or not all(isinstance(current.get(k), str) and SHA.fullmatch(current[k]) for k in IDENTITY[1:])
                or not isinstance(freeze.get("history"), list) or not freeze["history"] or freeze["history"][-1] != current):
            raise EvidenceError("凍結歷史與當前版本的代號、版本或指紋不一致")
        sheet = parse(directory / SHEET_NAME)
        if (freezing.current_hashes(directory) != tuple(current[k] for k in IDENTITY[1:])
                or sheet.version != current["version"] or sheet.info_value("代號") != directory.name):
            raise EvidenceError("現有規則單、代碼或版本與原始凍結指紋不符")
        record = document(directory / freezing.VERIFY_NAME)
        historical = historical_evidence(directory, current)
        n = _verify(directory, current, record, sheet, evidence, fixed_anchor=historical["fixed_anchor"])
        state = document(directory / flow.STATE_NAME)
        family = None
        source_issue = None
        if state is not None:
            try:
                family = _origin(directory, state, evidence)
            except (EvidenceError, ValueError, OSError, TypeError, KeyError) as exc:
                source_issue = str(exc)
        evidence.update(historical=historical, validation_used=bool(historical["validation_uses"]))
        if historical["issues"]:
            raise EvidenceError("舊篩選或樣本使用證據無法核實：" + "、".join(historical["issues"]))
        historical_reason = _history_reason(historical)
        if historical_reason and (not authorization or historical["fixed_anchor"]):
            version_proven = any(historical[k] for k in ("fixed_anchor", "validation_uses", "validation_pending"))
            result.update(category="historical" if version_proven else "unproven", reason=historical_reason)
        elif state is None:
            if directory.name.startswith(("yt_", "doc_")):
                result.update(category="unproven", reason="收件策略的生成流程紀錄缺漏")
            else:
                result.update(category="manual", reason="手工或示例策略缺少可核實的受控生成來源，需人工複核")
        elif source_issue:
            result.update(category="unproven", reason=source_issue)
        elif not n:
            if (state.get("verify", {}).get("n_trades") != 0 or state.get("verify", {}).get("passed") is not True
                    or record.get("zero_trades_need_review") is not True or flow.review_freeze_issue(state)):
                result.update(category="unproven", reason="校驗記載零成交，但生成流程的零成交與免抽查紀錄不一致")
            else:
                result.update(category="zero_trades",
                              reason=f"原版於校驗區間 {evidence['verify_start'][:10]} 至 {evidence['verify_end'][:10]}（不含終點）零成交，缺少可抽查成交")
        else:
            result["category"] = "unproven"
            if not historical["archive_available"]:
                raise EvidenceError("無法核對舊篩選封存索引，暫不能補辦分類")
            metadata = _derive(directory, state, freeze, sheet, record, evidence, family)
            started = _ledger(directory, metadata, current, record["symbol"], authorization)
            if historical_reason:
                # A properly registered first round later writes its own records. They cannot
                # revoke its provenance during cohort finalization or when checking round two.
                active = historical["current_record"]
                uses = historical["validation_uses"] + historical["holdout_uses"]
                # The append-only validation/holdout logs store their timestamps to seconds.
                floor = _utc(authorization["at"]).replace(microsecond=0)
                valid_score = True
                if active:
                    score = document(directory / "篩選記錄.json")
                    lineage = score.get("lineage") or {}
                    valid_score = (active["ruleset_id"] == "two_round_v2"
                                   and score.get("legacy_qualification_sha256") == canonical_hash(metadata)
                                   and lineage.get("classification") == "A" and lineage.get("family_id") == family
                                   and score.get("family_id", family) == family)
                if not started or not valid_score or any(_utc(row["at"]) < floor for row in uses):
                    result.update(category="historical", reason=historical_reason)
                    return result, None
            result.update(category="qualifiable", reason="首次凍結時的原件證實參數固定、生成與抽查通過，未發現調優紀錄")
            return result, metadata
    except (OSError, ValueError, AttributeError, TypeError, KeyError, sqlite3.Error) as exc:
        result["reason"] = f"證據核對未通過：{exc}"
    return result, None


def _events(directory):
    payload = document(directory / RECEIPT_NAME)
    if payload is None:
        return []
    if (type(payload.get("schema")) is not int or payload["schema"] != 1 or payload.get("code") != directory.name
            or not isinstance(payload.get("history"), list) or not payload["history"]):
        raise EvidenceError("處置紀錄格式或策略代號無效")
    previous = None
    last = None
    for row in payload["history"]:
        if (not isinstance(row, dict) or row.get("code") != directory.name or row.get("action") not in STATUSES
                or row.get("status") != STATUSES[row["action"]] or row.get("previous") != previous
                or not isinstance(row.get("basis"), str) or not SHA.fullmatch(row["basis"])
                or row.get("revision") != _revision(row["basis"], previous)
                or row.get("sha256") != canonical_hash({k: v for k, v in row.items() if k != "sha256"})):
            raise EvidenceError("舊版處置鏈的指紋或動作不一致")
        prior = last["status"] if last and last["basis"] == row["basis"] and _same(last, row) else "pending"
        note = row.get("note")
        if (row["action"] not in _actions(row.get("category"), prior) or not isinstance(note, str) or len(note) > 500
                or (_needs_note(row["action"], row.get("category")) and not note.strip())):
            raise EvidenceError("舊版處置鏈的流程或必要說明不完整")
        _utc(row["at"])
        previous = row["sha256"]
        last = row
    return payload["history"]


def _revision(basis, previous):
    return canonical_hash({"basis": basis, "previous": previous})


def _same(row, current):
    return (isinstance(row, dict) and isinstance(current, dict)
            and type(row.get("version")) is int and type(current.get("version")) is int
            and current["version"] > 0 and all(isinstance(current.get(k), str) and SHA.fullmatch(current[k])
                                               for k in IDENTITY[1:])
            and all(current.get(k) is not None and row.get(k) == current[k] for k in IDENTITY))


def _public(row):
    return {k: row.get(k) for k in PUBLIC_FIELDS}


def _actions(category, status):
    if category not in ("unproven", "manual", "qualifiable", "historical", "zero_trades"):
        return []
    if status == "pending":
        return {"historical": ["preserve", "review"], "qualifiable": ["qualify", "review"],
                "zero_trades": ["defer", "review"]}.get(category, ["review"])
    if status == "review":
        followup = {"historical": ["preserve"], "qualifiable": ["qualify"]}.get(category, [])
        return [*followup, "close_review", "defer"]
    return ["reopen"] if status in ("deferred", "closed", "preserved") else []


def _needs_note(action, category):
    return action in ("close_review", "reopen") or (action == "defer" and category != "zero_trades")


PINNED_FILES = (SHEET_NAME, CODE_NAME, ORIGINAL)


def _pinned_snapshot(directory, events):
    """A qualification pinned at approval time is re-checked only against immutable facts.

    Sibling tuning, re-verification, flow-state rewrites, archive or inbox changes cannot
    retroactively revoke it; a changed freeze identity, rule sheet, code or original source can.
    """
    last = events[-1]
    current = (document(directory / freezing.FREEZE_NAME) or {}).get("current")
    if not _same(last, current) or "screen_v2" in current:
        return None
    metadata = last["metadata"]
    files = (last.get("evidence") or {}).get("files") or {}
    reason = None
    try:
        if freezing.current_hashes(directory) != tuple(current[k] for k in IDENTITY[1:]):
            reason = "現有規則單或代碼與核准時的凍結指紋不符"
        elif any(not files.get(name) or digest(safe_child(directory, name)) != files[name] for name in PINNED_FILES):
            reason = "規則單、代碼或原始來源與核准時釘住的指紋不符"
        elif (last.get("metadata_sha256") != canonical_hash(metadata) or metadata.get("classification") != "A"
              or metadata.get("family_id") != last.get("family_id")):
            reason = "核准時釘住的分類證據不一致"
        else:
            frozen_metadata(directory.name, {"screen_v2": metadata}, check_sources=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        reason = f"核准時釘住的證據無法核對：{exc}"
    evidence = dict(last.get("evidence") or {})
    evidence.setdefault("trade_count", None)
    result = {"code": directory.name, **{k: last[k] for k in IDENTITY}, "category": last["category"],
              "classification": None, "reason": last["reason"], "evidence": evidence}
    if reason:
        result.update(category="invalid", reason=reason, status="pending", actions=[])
        basis = canonical_hash({"code": directory.name, **{k: last[k] for k in IDENTITY},
                                "category": "invalid", "reason": reason, "pinned": last["sha256"]})
        valid = None
    else:
        basis, valid = last["basis"], last
        result.update(status="qualified", actions=_actions(last["category"], "qualified"))
    result.update(trade_count=evidence.get("trade_count"), family_id=last.get("family_id"),
                  classification="A" if valid else None, source_key=last.get("source_key"),
                  source_fingerprint=last.get("source_fingerprint"), revision=_revision(basis, last["sha256"]),
                  history=[_public(x) for x in events], note=valid["note"] if valid else "",
                  at=valid["at"] if valid else None, action=valid["action"] if valid else None,
                  pinned=True)
    return result, basis, metadata if valid else None


def _snapshot(directory, events):
    """Return (view, basis, metadata); metadata is the qualified metadata, or the assessed
    metadata of a still-pending qualifiable version (pinned into a qualify receipt)."""
    last = events[-1] if events else None
    if last and last["action"] == "qualify" and isinstance(last.get("metadata"), dict):
        pinned = _pinned_snapshot(directory, events)
        if pinned is not None:
            return pinned
    authorized = last if last and last["action"] == "qualify" else None
    result, metadata = _assess(directory, authorized)
    evidence = result["evidence"]
    if any(digest(safe_child(directory, k)) != v for k, v in evidence["files"].items()):
        result.update(category="invalid", reason="證據在讀取期間已變更，請重新核對")
        metadata = None
    # Fresh admissions are excluded as historical evidence. Once a qualifying receipt is
    # issued, subsequent native screening is checked against the family ledger in _assess.
    facts = dict(evidence)
    if result["category"] == "qualifiable":
        facts.pop("historical", None)
        facts.pop("validation_used", None)
    basis = canonical_hash({"code": directory.name, **{k: result[k] for k in IDENTITY},
                            "category": result["category"], "evidence": facts, "metadata": metadata})
    valid = last if last and last["basis"] == basis and _same(last, result) else None
    status = valid["status"] if valid else "pending"
    actions = _actions(result["category"], status)
    result.update(status=status, actions=actions, trade_count=evidence["trade_count"], family_id=evidence["family_id"],
                  classification="A" if status == "qualified" else None, source_key=evidence["source_key"],
                  source_fingerprint=evidence["source_fingerprint"], revision=_revision(basis, last["sha256"] if last else None),
                  history=[_public(x) for x in events], note=valid["note"] if valid else "",
                  at=valid["at"] if valid else None, action=valid["action"] if valid else None)
    return result, basis, metadata if status == "qualified" or result["category"] == "qualifiable" else None


def inspect_legacy(code_dir):
    directory = _directory(code_dir)
    try:
        return _snapshot(directory, _events(directory))[0]
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise LegacyReviewError(f"舊版處置資料無法核實：{exc}") from exc


def apply_legacy(code_dir, action, revision, note=""):
    """Persist one explicit operator decision under a cross-process compare-and-swap."""
    from .v2_correlation import _atomic_json
    if not isinstance(action, str) or action not in STATUSES:
        raise LegacyReviewError("未知的舊版處置動作")
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise LegacyReviewError("缺少有效的處置版本，請重新讀取")
    if not isinstance(note, str) or len(note) > 500:
        raise LegacyReviewError("處置說明必須為 500 字以內的文字")
    note = note.strip()
    if action in ("close_review", "reopen") and not note:
        raise LegacyReviewError("複核結案或重開必須填寫處置說明")
    directory = _directory(code_dir)
    try:
        with disposition_lock(directory):
            events = _events(directory)
            view, basis, assessed = _snapshot(directory, events)
            last = events[-1] if events else None
            if (last and last["basis"] == basis and last["revision"] == revision
                    and last["action"] == action and last["note"] == note):
                return view
            if revision != view["revision"]:
                raise LegacyReviewError("證據或處置紀錄已改變，請重新讀取")
            if action not in view["actions"]:
                raise LegacyReviewError("此版本與目前證據不允許這項處置：" + view["reason"])
            if _needs_note(action, view["category"]) and not note:
                raise LegacyReviewError("複核後暫緩此版本必須填寫處置說明")
            row = {k: view[k] for k in ("code", *IDENTITY, "category", "family_id", "source_key", "source_fingerprint",
                                         "revision", "reason", "evidence")}
            row.update(action=action, status=STATUSES[action], note=note,
                       classification="A" if action == "qualify" else None,
                       at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                       basis=basis, previous=last["sha256"] if last else None)
            if action == "qualify":
                if not isinstance(assessed, dict):
                    raise LegacyReviewError("處置所依據的證據已變更，請重新核對")
                # Pin the assessed classification evidence; later checks only compare immutable facts.
                row.update(metadata=assessed, metadata_sha256=canonical_hash(assessed))
            row["sha256"] = canonical_hash(row)
            extended = [*events, row]
            # The decision does not write original artifacts, register a family or reserve market data.
            applied = _snapshot(directory, extended)[0]
            if applied["status"] != row["status"]:
                raise LegacyReviewError("處置所依據的證據已變更，請重新核對")
            _atomic_json(directory / RECEIPT_NAME, {"schema": 1, "code": directory.name, "history": extended})
            return applied
    except LegacyReviewError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise LegacyReviewError(f"處置紀錄無法核實或寫入：{exc}") from exc


def last_disposition(code_dir, current=None):
    """Display-only last decision for this immutable version; no source evidence replay."""
    try:
        directory = Path(code_dir)
        if not stamp(directory / RECEIPT_NAME):
            return None
        events = _events(_directory(directory))
        current = current if current is not None else (document(directory / freezing.FREEZE_NAME) or {}).get("current")
        return _public(events[-1]) if events and _same(events[-1], current) else None
    except (ValueError, OSError, TypeError, KeyError):
        return None


def _validated(code_dir, current=None):
    directory = Path(code_dir)
    if not stamp(directory / RECEIPT_NAME):
        return None, None
    events = _events(_directory(directory))
    if not events or (current is not None and not _same(events[-1], current)):
        return None, None
    result, _, metadata = _snapshot(directory, events)
    if result["status"] == "pending":
        return None, None
    return _public(events[-1]), metadata if result["status"] == "qualified" else None


def validated_disposition(code_dir, current=None):
    """Return only a still-applicable operator disposition to the batch coordinator."""
    try:
        return _validated(code_dir, current)[0]
    except (OSError, ValueError, TypeError, KeyError):
        return None


def qualification_metadata(code_dir, current):
    if not isinstance(current, dict) or "screen_v2" in current:
        return None
    try:
        last = last_disposition(code_dir, current)
        if not last or last["status"] != "qualified":
            return None
        return _validated(code_dir, current)[1]
    except (OSError, ValueError, TypeError, KeyError):
        return None


def screen_metadata(code_dir, current):
    if isinstance(current, dict) and "screen_v2" in current:
        return current["screen_v2"]
    return qualification_metadata(code_dir, current)


def effective_metadata(code_dir, current, *, check_sources=False):
    """Retain native validation and accept only an independently proven, explicit qualification."""
    meta = screen_metadata(code_dir, current)
    return frozen_metadata(Path(code_dir).name, {"screen_v2": meta}, check_sources=check_sources)


def record_qualification_matches(code_dir, record):
    """Bind a score admitted on an audited qualification to its current evidence."""
    if not isinstance(record, dict):
        return False
    if "legacy_qualification_sha256" not in record:
        return True
    try:
        directory = _directory(code_dir)
        current = (document(directory / freezing.FREEZE_NAME) or {}).get("current")
        if directory.name != record.get("code") or not _same(record, current):
            return False
        metadata = qualification_metadata(directory, current)
        lineage = record.get("lineage") or {}
        family = record.get("family_id") or lineage.get("family_id")
        return bool(metadata and canonical_hash(metadata) == record["legacy_qualification_sha256"]
                    and family == metadata["family_id"] and lineage.get("family_id", family) == family
                    and lineage.get("classification") == metadata["classification"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def has_qualification(code_dir, version):
    """Holdout guard for the interval before first-round registration, including damaged receipts."""
    try:
        directory = Path(code_dir)
        if not stamp(directory / RECEIPT_NAME):
            return False
        return any(r["action"] == "qualify" and (version is None or r.get("version") == version)
                   for r in _events(_directory(directory)))
    except (OSError, ValueError, TypeError, KeyError):
        return True


def legacy_formal_screen_blocker(code_dir, current, *, list_only=False):
    """Prevent a second formal legacy verdict for a protected freeze, even if its evidence went stale."""
    from .v2_correlation import LEGACY_ANCHOR
    directory = Path(code_dir)
    try:
        if directory.is_symlink() or directory.parent.is_symlink():
            return "策略目錄為符號連結，無法核對原版處置"
        if isinstance(current, dict) and "screen_v2" in current:
            if not isinstance(current["screen_v2"], dict) and has_qualification(directory, current.get("version")):
                frozen_metadata(directory.name, current, check_sources=True)
            return None
        events = _events(directory)
        if not isinstance(current, dict) or not _same(current, current):
            return "無法核實舊版處置對應的凍結身分" if events or directory.name == LEGACY_ANCHOR else None
        if any(row["version"] == current["version"] for row in events):
            if not list_only:
                on_disk = (document(directory / freezing.FREEZE_NAME) or {}).get("current")
                if not _same(on_disk, current):
                    return "舊版處置所對應的原凍結身分已改變"
            return "此版本已有舊版處置紀錄，請按原處置與兩輪制門檻辦理"
        # Ruling 2026-12-06: a matching archived old-system verdict is history, not a refusal.
        if directory.name == LEGACY_ANCHOR:
            return "固定黃金舊制錨點須保留原判"
        return None
    except (OSError, ValueError, TypeError, KeyError, EOFError, tarfile.TarError):
        return "舊版處置或封存紀錄無法核實，正式重判已暫停"


def successor_metadata(code_dir, previous_freeze, metadata, symbol):
    """A later freeze cannot reset an old screening attempt or rename an audited family."""
    directory = Path(code_dir)
    current = previous_freeze["current"]
    if has_qualification(directory, current.get("version")):
        receipt = last_disposition(directory, current)
        if not receipt or receipt["status"] != "qualified" or not isinstance(metadata, dict):
            raise LineageError("已補辦的原版需保留可核實的家族來源，並依事前申報升版")
        family = receipt["family_id"]
        origin = (flow.read(directory) or {}).get("origin") or {}
        if (metadata.get("classification") != receipt["classification"]
                or metadata.get("family_id") not in (family, default_family_id(directory.name))
                or origin.get("key") != receipt["source_key"]
                or origin.get("fingerprint") != receipt["source_fingerprint"]):
            raise LineageError("已補辦的原版不能透過升版更換來源、家族或分類")
        family_source = {**metadata["family_source_evidence"], "family_id": family}
        path = locations(directory.parent.parent)[3]
        if not stamp(path):
            raise LineageError("補辦後升版必須先登錄原家族並事前申報理由")
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("""SELECT f.source_hash, v.freeze_fingerprints FROM families f JOIN versions v
                                    USING(symbol, family_id) WHERE f.symbol=? AND f.family_id=? AND v.version_id=?
                                    AND v.strategy_code=? AND f.classification=?""",
                                 (symbol, family, f"{directory.name}:v{current['version']}", directory.name,
                                  receipt["classification"])).fetchone()
        except sqlite3.Error as exc:
            raise LineageError("補辦原版的家族帳本無法核實") from exc
        if (not row or row[0] != canonical_hash(family_source)
                or json.loads(row[1]) != {k: current[k] for k in IDENTITY[1:]}):
            raise LineageError("原版尚未登錄、來源或家族指紋不一致，不能另立家族升版")
        return {**metadata, "family_id": family, "family_source_evidence": family_source}
    if metadata is not None:
        for old in previous_freeze.get("history") or [current]:
            if not isinstance(old, dict):
                raise LineageError("原版凍結歷史缺漏")
            history = historical_evidence(directory, old)
            if history["issues"] or (reason := _history_reason(history)):
                raise LineageError("原版不能改列新的兩輪制家族：" + ("、".join(history["issues"]) or reason))
    return metadata
