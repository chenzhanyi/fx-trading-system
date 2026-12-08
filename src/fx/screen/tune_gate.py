"""B 類只放行已由登記的高原參數選定、且兩個指紋相符的凍結版本。"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from collections import defaultdict
from functools import cache, lru_cache
from pathlib import Path

from ..operations import tune_batch
from ..operations.batches import _canonical_sha
from ..stratgen.retune import RetuneRefused, read_defaults
from ..tuning.plateau import select_registered

REASON = "B 類策略要先跑調優批次，由調優選出參數後自動送篩"
EXCLUDED_REASON = "調優沒找到穩定的參數區，第一批不合格，已排除"
# 用戶 2026-12-08 裁定：調參是每個策略必經的一步，篩選不再收參數全固定的版本（不跑 A1–A5）。
CONVERT_LABEL = "待轉調參"
CONVERT_REASON = f"{CONVERT_LABEL}：這個版本的參數全是固定值，系統會先轉成可調參數的新版本，調參後再自動送篩"
_INVALID = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, SyntaxError,
            subprocess.SubprocessError, tune_batch.TuneBatchError, RetuneRefused)


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _signature(path):
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@lru_cache(maxsize=384)
def _state_at(path, signature):
    return _read_json(path)


def _states_by_code(root):
    found = defaultdict(list)
    for path in (root / ".cache" / "tune-batch").glob("*/state.json"):
        if path.is_symlink() or path.parent.is_symlink() or not re.fullmatch("[0-9a-f]{12}", path.parent.name):
            continue
        try:
            signature = _signature(path)
            state = _state_at(path, signature)
            if not isinstance(state, dict) or not isinstance(state.get("strategies"), dict):
                continue
            rel = state.get("manifest_path")
            if (not isinstance(rel, str) or not rel or "\0" in rel or Path(rel).is_absolute()
                    or ".." in Path(rel).parts):
                continue
            for code, stage in state["strategies"].items():
                if isinstance(stage, dict) and stage.get("phase") != "refused":
                    found[code].append((path, signature, rel))
        except _INVALID:
            continue
    return found


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), "--literal-pathspecs", *args],
                          check=True, capture_output=True, timeout=10).stdout


@lru_cache(maxsize=8)
def _tracked_manifests(root, head, paths):
    blobs = {}
    for item in _git(root, "ls-tree", "-rz", head, "--", *paths).split(b"\0"):
        if item:
            meta, rel = item.split(b"\t", 1)
            mode, kind, oid = meta.split()
            if mode.startswith(b"100") and kind == b"blob":
                blobs[rel.decode()] = oid.decode()
    return blobs


@lru_cache(maxsize=384)
def _plan_at(path, signature, oid):
    # The batch runner requires the exact bytes in Git and the canonical manifest digest.
    raw = path.read_bytes()
    blob = b"blob " + str(len(raw)).encode() + b"\0" + raw
    if hashlib.new("sha256" if len(oid) == 64 else "sha1", blob).hexdigest() != oid:
        raise ValueError("登記清單與提交內容不符")
    plan = json.loads(raw)
    tune_batch.validate_manifest(plan)
    return plan, _canonical_sha(plan)


def _fingerprints(document):
    if not any(k in document for k in tune_batch.HASH_FIELDS):
        return None
    values = tuple(document[k] for k in tune_batch.HASH_FIELDS)
    if not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in values):
        raise ValueError("凍結指紋不完整")
    return values


@lru_cache(maxsize=384)
def _registered_commit(root, head, rel):
    return _git(root, "log", "-1", "--format=%H", head, "--", rel).decode().strip()


@lru_cache(maxsize=768)
def _committed_identity(root, commit, code):
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("缺少已提交的歷史凍結")
    current = json.loads(_git(root, "cat-file", "blob", f"{commit}:strategies/{code}/凍結.json"))["current"]
    return current["version"], _fingerprints(current)


def _checked_plateau(stage, entry, original_hashes, digest, rules):
    preflight, grid, plateau = stage["preflight"], stage["grid"], stage["plateau"]
    axes, cases = entry["core"], grid["cases"]
    code = entry["code"]
    if ((any(k in preflight or k in entry for k in tune_batch.HASH_FIELDS) and _fingerprints(preflight) != original_hashes)
            or grid.get("state") != "done" or grid.get("values") != axes or preflight.get("core") != axes
            or grid.get("client_ref") != f"tb-{digest[:12]}-{code}-grid"
            or not isinstance(grid.get("batch_id"), str) or not tune_batch.JOB_ID_RE.fullmatch(grid["batch_id"])
            or not isinstance(cases, list) or not 0 < len(cases) <= tune_batch.MAX_CASES
            or math.prod(len(v) for v in axes.values()) > tune_batch.MAX_CASES):
        raise ValueError("調優網格收據不符")
    defaults = preflight["defaults"]
    if (not tune_batch.matches_registered_grid(axes, cases, defaults)
            or any(c["status"] not in ("done", "failed") for c in cases)
            or (entry.get("sheet_sha256") and any(c["status"] != "done" for c in cases))):
        raise ValueError("候選成績沒有涵蓋登記的網格")
    completed = [c for c in cases if c["status"] == "done"]
    for case in completed:
        count, pips = case["n_trades"], case["expectancy_pips"]
        if (type(count) is not int or count < 0 or
                not ((type(pips) in (int, float) and math.isfinite(pips)) or count == 0 and pips is None)):
            raise ValueError("候選成績缺少有效成交或點數")
    # 核心為空（無可調數值參數）時與執行器同一判準：只看凍結預設值基準是否賺錢。
    selected = select_registered(axes, completed, default=defaults,
                                 **{k: rules[k] for k in ("min_trades", "radius", "min_fraction")})
    if selected["status"] != plateau.get("status") or selected["params"] != plateau.get("params"):
        raise ValueError("高原收據與已登記的候選成績不符")
    return selected


@lru_cache(maxsize=768)
def _evidence(root, path, signature, manifest_path, manifest_signature, oid, head, code):
    state = _state_at(path, signature)
    plan, digest = _plan_at(manifest_path, manifest_signature, oid)
    if (state.get("manifest_sha256") != digest or path.parent.name != digest[:12]
            or state.get("manifest_id") != plan["manifest_id"]):
        raise ValueError("批次來源不符")
    entry = next((e for e in plan["strategies"] if e["code"] == code), None)
    if entry is None:
        raise ValueError("登記清單沒有這個策略")
    original = (entry["version"], _fingerprints(entry))
    if not original[1]:
        # Historical manifests predate pinned hashes. Read the freeze from the registration commit.
        rel = manifest_path.relative_to(root).as_posix()
        original = _committed_identity(root, _registered_commit(root, head, rel), code)
        if original[0] != entry["version"] or not original[1]:
            raise ValueError("無法核對登記時的凍結版本")
    stage = state["strategies"][code]
    phase = stage.get("phase")
    if phase not in ("screen", "done", "first_batch_fail"):
        return original, None, None
    selected = _checked_plateau(stage, entry, original[1], digest, tune_batch.manifest_rules(plan))
    if phase == "first_batch_fail" and selected["status"] == "first_batch_fail":
        return original, original, EXCLUDED_REASON
    if selected["status"] != "selected" or phase not in ("screen", "done"):
        raise ValueError("尚未選定送篩參數")
    screen, retune = stage["screen"], stage["retune"]
    version, hashes = screen["version"], _fingerprints(screen)
    if type(version) is not int or stage.get("to_version") != version:
        raise ValueError("送篩目標版本不符")
    if phase == "screen" and screen.get("state") not in ("new", "submitting"):
        raise ValueError("送篩交接狀態不符")
    if phase == "done" and not (screen.get("state") == "recorded" or
            (screen.get("state") == "submitted" and screen.get("job_state") in tune_batch.SCREEN_STATES
             and isinstance(screen.get("job_id"), str) and tune_batch.JOB_ID_RE.fullmatch(screen["job_id"]))):
        raise ValueError("缺少正式送篩收據")
    if entry.get("sheet_sha256") and not hashes:
        raise ValueError("缺少送篩目標指紋")
    nomination = plan.get("research_candidate")
    if nomination:
        rel = manifest_path.relative_to(root).as_posix()
        commit = _registered_commit(root, head, rel)
        source = _git(root, "cat-file", "blob", f"{commit}:strategies/{code}/strategy.py")
        params = nomination["params"]
        if (version != original[0] or retune.get("skipped") is not True
                or hashlib.sha256(source).hexdigest() != original[1][1]
                or read_defaults(source.decode("utf-8")) != params
                or any(params.get(k) != v for k, v in selected["params"].items())):
            raise ValueError("提名版本或所選參數與正式登記時的凍結及高原中心不同")
    if version == original[0] and retune.get("skipped") is True:
        if (hashes and hashes != original[1]) or any(stage["preflight"]["defaults"][k] != v for k, v in selected["params"].items()):
            raise ValueError("選定的原版與預設不同")
        hashes = original[1]
    elif version == original[0] + 1 and (retune.get("from_version"), retune.get("to_version")) == (original[0], version):
        # A resumed upgrade may already be committed before the runner persisted its commit ID.
        commit = retune.get("artifact_commit") or (head if hashes else None)
        saved_version, saved_hashes = _committed_identity(root, commit, code)
        if saved_version != version or not saved_hashes or (hashes and hashes != saved_hashes):
            raise ValueError("無法從升版提交核對目標指紋")
        hashes = saved_hashes
    else:
        raise ValueError("選參升版收據不符")
    return original, (version, hashes), selected["params"]


def class_a_reason(directory: Path, current: dict) -> str | None:
    """參數全固定（A 類，含舊凍結經補辦資格取得 A 類）的版本一律不送篩，回「待轉調參」原因。

    已存在的 A 類篩選記錄保留原樣作歷史；任何入口都不再對 A 類跑篩選（用戶 2026-12-08 裁定）。
    """
    if "screen_v2" in current:
        return CONVERT_REASON if (current.get("screen_v2") or {}).get("classification") == "A" else None
    from .legacy_review import screen_metadata
    try:
        legacy = screen_metadata(directory, current)
    except Exception:                                               # noqa: BLE001 - 讀不到補辦資格＝沒有分類
        legacy = None
    return CONVERT_REASON if isinstance(legacy, dict) and legacy.get("classification") == "A" else None


def list_tune_reason_reader():
    """One catalog scan shares the batch index and Git HEAD. Each admission starts a fresh scan."""
    all_states = cache(_states_by_code)

    @cache
    def registrations(root):
        head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        paths = {rel for rows in all_states(root).values() for _, _, rel in rows}
        return head, _tracked_manifests(root, head, tuple(sorted(paths))) if paths else {}

    def reason(code_dir, version):
        directory = Path(code_dir)
        try:
            freeze = _read_json(directory / "凍結.json")
            current = freeze["current"]
            classification = (current.get("screen_v2") or {}).get("classification")
            if (why := class_a_reason(directory, current)):
                return why
            if classification != "B":
                return None
        except _INVALID:
            return None
        if type(version) is not int or version != current.get("version"):
            return REASON
        try:
            identity = version, _fingerprints(current)
            if not identity[1]:
                return REASON
            root = directory.parent.parent.resolve()
            matches = []
            for path, signature, rel in all_states(root).get(directory.name, ()):
                try:
                    head, tracked = registrations(root)
                    if rel not in tracked:
                        continue
                    manifest = root / rel
                    if manifest.resolve() != manifest:
                        continue
                    original, target, decision = _evidence(root, path, signature, manifest, _signature(manifest),
                                                           tracked[rel], head, directory.name)
                    if original == identity or target == identity:
                        stage = _state_at(path, signature)["strategies"][directory.name]
                        if target != identity or (stage["phase"] == "screen" and (path.parent / tune_batch.PAUSE_NAME).is_file()):
                            decision = None
                        if stage["phase"] == "done" and stage["screen"]["state"] == "recorded":
                            record = _read_json(directory / "篩選記錄.json")
                            if (record.get("version"), _fingerprints(record)) != identity:
                                decision = None
                        if original != identity and not any((r.get("version"), _fingerprints(r)) == original
                                                            for r in freeze.get("history", ()) if isinstance(r, dict)):
                            decision = None
                        matches.append(decision)
                except _INVALID:
                    continue
            if len(matches) == 1 and matches[0] == EXCLUDED_REASON:
                return EXCLUDED_REASON
            if len(matches) == 1 and isinstance(matches[0], dict):
                defaults = read_defaults((directory / "strategy.py").read_text(encoding="utf-8"))
                if all(type(defaults.get(k)) in (int, float) and defaults[k] == v for k, v in matches[0].items()):
                    return None
        except _INVALID:
            pass
        return REASON
    return reason


def untuned_b_reason(code_dir: Path, version) -> str | None:
    return list_tune_reason_reader()(code_dir, version)
