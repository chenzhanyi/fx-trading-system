"""Manifest validation and compact results for one assigned screening backtest."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import replace
from pathlib import Path

import pandas as pd

from ..backtest.segments import overlaps_holdout, segment_range
from ..data import config
from ..data.cache_files import materialize_year
from ..strategies.loader import CODE_RE
from ..stratgen.freeze import FREEZE_NAME, freeze_status
from .core import ScreenRefused, system_sha256
from .runs import RunSpec


# Persistent worker-local COT cache, separate from its market-cache contents.
# It is derived from the deployed worker root, never from a request field.
WORKER_COT_CACHE_RELATIVE = Path("cache") / "cot"


def configure_worker_cot_cache(root: Path, code_dir: Path) -> Path | None:
    """Resolve the trusted worker COT cache only for a frozen, bound strategy."""
    freeze_path = Path(code_dir) / FREEZE_NAME
    frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
    binding = ((frozen.get("current") or {}).get("cot_binding")
               if isinstance(frozen, dict) else None)
    if binding is None:
        return None
    job_root = Path(root).absolute()
    worker_root = job_root.parent.parent
    cot_cache = worker_root / WORKER_COT_CACHE_RELATIVE
    if any(path.is_symlink() for path in (job_root, worker_root, worker_root / "cache", cot_cache)):
        raise ValueError("worker COT cache path must not be a symbolic link")
    os.environ["FX_COT_DATA_DIR"] = str(cot_cache)
    return cot_cache


def verify_worker_eligibility_authority(root: Path, project: Path, code_dir: Path) -> dict | None:
    """Require the job's eligibility proof to match the deployed worker registry.

    The request bundle contains a minimal copy for the job's isolated config,
    but it cannot choose or replace the worker's trusted registry. The worker
    compares both registry bytes and the exact frozen artifact before source
    authorization is evaluated by ``frozen_identity``/``load_class``.
    """
    freeze_path = Path(code_dir) / FREEZE_NAME
    if freeze_path.is_symlink() or not freeze_path.is_file():
        raise ValueError("remote COT freeze record is missing or unsafe")
    try:
        frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError("remote COT freeze record is unreadable") from exc
    binding = ((frozen.get("current") or {}).get("cot_binding")
               if isinstance(frozen, dict) else None)
    if binding is None:
        return None
    digest = binding.get("eligibility_manifest_sha256") if isinstance(binding, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("remote frozen COT eligibility pin is invalid")

    job_root = Path(root).absolute()
    worker_root = job_root.parent.parent
    if (job_root.parent.name != "jobs" or job_root.is_symlink() or worker_root.is_symlink()
            or job_root.parent.is_symlink() or (worker_root / "config").is_symlink()
            or (Path(project) / "config").is_symlink()):
        raise ValueError("remote worker config root is not trusted")
    trusted_config = worker_root / "config"
    job_config = Path(project) / "config"
    trusted_registry = trusted_config / "cot" / "eligibility-registry.json"
    job_registry = job_config / "cot" / "eligibility-registry.json"
    if any(path.is_symlink() or not path.is_dir()
           for path in (trusted_config / "cot", job_config / "cot")):
        raise ValueError("remote COT registry directory is missing or unsafe")
    if any(path.is_symlink() or not path.is_file() for path in (trusted_registry, job_registry)):
        raise ValueError("remote COT eligibility registry is missing or unsafe")
    trusted_bytes = trusted_registry.read_bytes()
    job_bytes = job_registry.read_bytes()
    if hashlib.sha256(trusted_bytes).digest() != hashlib.sha256(job_bytes).digest():
        raise ValueError("remote bundled COT registry differs from the deployed worker registry")

    from ..inbox import cot_eligibility
    for config_dir in (trusted_config, job_config):
        registry_path = config_dir / "cot" / "eligibility-registry.json"
        if digest not in cot_eligibility.reviewed_eligibility_manifest_sha256s(
                registry_path=registry_path):
            raise ValueError("remote frozen COT eligibility SHA is not reviewed by worker registry")
        artifact = config_dir / "cot" / "eligibility-history" / f"{digest}.json"
        if artifact.is_symlink() or not artifact.is_file():
            raise ValueError("remote frozen COT eligibility artifact is missing or unsafe")
        manifest = cot_eligibility.load_manifest(artifact, registry_path=registry_path)
        if manifest.get("manifest_sha256") != digest:
            raise ValueError("remote frozen COT eligibility artifact SHA mismatch")
    return {"registry_sha256": hashlib.sha256(trusted_bytes).hexdigest(),
            "eligibility_manifest_sha256": digest}


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def a9_required_years(spec):
    first = pd.Timestamp(spec.start)
    last = pd.Timestamp(spec.end) - pd.Timedelta(minutes=1)
    return set(range(first.year, last.year + 1))


def _validate_a9_spec(spec: RunSpec, segments: dict, *, enabled: bool) -> tuple[pd.Timestamp, pd.Timestamp]:
    auth = spec.screen_authorization
    if not enabled or not isinstance(auth, dict) or set(auth) != {
            "protocol", "stage", "classification", "warmup_days", "rules_submission"}:
        raise ValueError("遠端 A9 授權契約無效或尚未啟用")
    if (auth.get("protocol") != "fx-screen-a9-v1" or auth.get("stage") != "first_round"
            or auth.get("classification") != "A"):
        raise ValueError("遠端 A9 僅接受正式 A 類第一輪")
    from .core import validate_submission_snapshot
    try:
        snapshot = validate_submission_snapshot(auth["rules_submission"])
    except (TypeError, ValueError, ScreenRefused) as exc:
        raise ValueError("遠端 A9 規則快照核驗失敗") from exc
    rules = snapshot["rules"]
    if rules.get("mode") != "v2" or rules.get("enabled") is not True:
        raise ValueError("遠端 A9 規則快照未正式啟用")
    from .v2_rules import load_rules
    official_rules = load_rules(config.ROOT / "config" / "screen_v2.yaml").as_dict()
    if (rules.get("config_sha256") != official_rules.get("config_sha256")
            or rules.get("config") != official_rules.get("config")):
        raise ValueError("遠端 A9 快照與隨附正式篩選規則不一致")
    rules_config = rules["config"]
    intervals = rules_config["intervals"]
    from .v2_rules import a_first_batch_window
    # Revision 1 judged A on the nine-year development window; revision 2 on b_tune only.
    first_batch = a_first_batch_window(rules_config)
    if first_batch not in ("development", "b_tune"):
        raise ValueError("遠端 A9 第一批區間無效")
    dev = intervals[first_batch]
    holdout = intervals["holdout"]
    try:
        start = pd.Timestamp(spec.start)
        end = pd.Timestamp(spec.end)
        dev_start, dev_end = pd.Timestamp(dev["start"]), pd.Timestamp(dev["end_exclusive"])
        if any(value.tzinfo is None for value in (start, end, dev_start, dev_end)):
            raise ValueError
        start, end = start.tz_convert("UTC"), end.tz_convert("UTC")
        dev_start, dev_end = dev_start.tz_convert("UTC"), dev_end.tz_convert("UTC")
    except (TypeError, ValueError):
        raise ValueError("遠端 A9 UTC 區間無效") from None
    if (type(spec.cacheable) is not bool or spec.cacheable is not True
            or start != dev_start or end != dev_end
            or type(spec.warmup_days) is not int or spec.warmup_days < 0
            or type(auth["warmup_days"]) is not int or auth["warmup_days"] != spec.warmup_days):
        raise ValueError("遠端 A9 只允許官方 A 類第一批區間且需使用可緩存第一輪模式")
    if first_batch == "development":
        validate_pair = [dev_start.isoformat(), dev_end.isoformat()]
    else:
        b_validate = intervals["b_validate"]
        validate_pair = [pd.Timestamp(b_validate["start"]).tz_convert("UTC").isoformat(),
                         pd.Timestamp(b_validate["end_exclusive"]).tz_convert("UTC").isoformat()]
    expected_segments = {
        "tune": [dev_start.isoformat(), dev_end.isoformat()],
        "validate": validate_pair,
        "holdout": [holdout["start"], holdout["end_exclusive"]],
    }
    if spec.segments != expected_segments:
        raise ValueError("遠端 A9 分段與官方快照不符")
    # The coordinator keeps the workstation's ordinary split; require its holdout
    # fence to match the ratified snapshot even though A9 uses development bounds.
    if segment_range(segments, "holdout") != segment_range(expected_segments, "holdout"):
        raise ValueError("遠端 A9 保留段與工作站設定不符")
    warm = start - pd.Timedelta(days=spec.warmup_days)
    if overlaps_holdout(expected_segments, warm, end):
        raise ValueError("遠端 A9 區間或暖機觸及保留段")
    return warm, end


def validate_spec(spec: RunSpec, segments: dict, symbols: dict, *, a9_enabled: bool = False
                  ) -> tuple[pd.Timestamp, pd.Timestamp]:
    if not CODE_RE.fullmatch(spec.code) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,31}", spec.symbol):
        raise ValueError("遠端篩選策略或品種代號不合法")
    if spec.symbol not in symbols or spec.spec != symbols[spec.symbol]:
        raise ValueError("遠端篩選品種規格與設定不符")
    if spec.screen_authorization is not None:
        return _validate_a9_spec(spec, segments, enabled=a9_enabled)
    if spec.segments != segments or type(spec.cacheable) is not bool:
        raise ValueError("遠端篩選分段或緩存設定不符")
    if type(spec.warmup_days) is not int or spec.warmup_days < 0:
        raise ValueError("遠端篩選暖機天數不合法")
    start, end = pd.Timestamp(spec.start), pd.Timestamp(spec.end)
    name = "tune" if spec.cacheable else "validate"
    permitted_start, permitted_end = segment_range(segments, name)
    if (start.tzinfo is None or end.tzinfo is None or permitted_end is None
            or not permitted_start <= start < end <= permitted_end):
        raise ValueError(f"遠端篩選區間超出 {name} 分段")
    warm = start - pd.Timedelta(days=spec.warmup_days)
    if overlaps_holdout(segments, warm, end):
        raise ValueError("遠端篩選區間或暖機觸及保留段")
    return warm, end


def frozen_snapshot_bytes(spec: RunSpec) -> bytes:
    """Pin the exact freeze declaration sent to and independently checked by the worker."""
    directory = Path(spec.code_dir)
    raw = (directory / FREEZE_NAME).read_bytes()
    if spec.screen_authorization is not None:
        document = json.loads(raw)
        current = document.get("current") if isinstance(document, dict) else None
        if isinstance(current, dict) and "screen_v2" not in current:
            from .legacy_review import qualification_metadata
            metadata = qualification_metadata(directory, current)
            if metadata is not None:
                # Only the wire copy carries the explicit qualification of this frozen version.
                return json_bytes({**document, "current": {**current, "screen_v2": metadata}})
    return raw


def frozen_identity(spec: RunSpec) -> dict:
    frozen = freeze_status(Path(spec.code_dir))
    expected_version = frozen.get("version")
    if (frozen.get("status") != "frozen" or frozen.get("deps_changed")
            or type(expected_version) is not int or expected_version < 1
            or frozen.get("sheet_sha256") != spec.sheet_sha256 or frozen.get("code_sha256") != spec.code_sha256):
        raise ValueError("遠端篩選策略與派發的凍結版本不符")
    system = system_sha256()
    if system["deps_combined"] != spec.deps_combined or system["combined"] != spec.system_combined:
        raise ValueError("遠端篩選計算程式與派發版本不符")
    freeze_bytes = frozen_snapshot_bytes(spec)
    freeze_sha = hashlib.sha256(freeze_bytes).hexdigest()
    frozen_record = json.loads(freeze_bytes)
    cot_binding = ((frozen_record.get("current") or {}).get("cot_binding")
                   if isinstance(frozen_record, dict) else None)
    cot_identity = None
    from ..strategies.loader import load_module
    strategy_cls = load_module(Path(spec.code_dir)).Strategy
    if cot_binding is None and (getattr(strategy_cls, "COT_REQUIREMENTS", None) is not None
                                or "ctx.cot" in (Path(spec.code_dir) / "strategy.py").read_text(encoding="utf-8")):
        raise ValueError("遠端篩選策略使用 COT，但凍結版沒有來源逐鍵授權")
    if cot_binding is not None:
        from ..inbox.cot_eligibility import verify_binding
        if not verify_binding(cot_binding):
            raise ValueError("遠端篩選凍結的 COT 來源逐鍵授權核驗失敗")
        from ..strategies.loader import load_class
        load_class(Path(spec.code_dir))  # verifies declared contract and the worker's pinned CotStore
        cot_identity = {"eligibility_manifest_sha256": cot_binding.get("eligibility_manifest_sha256"),
                        "requirements_sha256": cot_binding.get("requirements_sha256"),
                        "cot_data_manifest_sha256": cot_binding.get("cot_data_manifest_sha256"),
                        "cot_warmup_manifest_sha256": cot_binding.get("cot_warmup_manifest_sha256")}
        if cot_binding.get("release_time_policy") is not None:
            cot_identity["release_time_policy"] = cot_binding["release_time_policy"]
    if spec.screen_authorization is not None:
        metadata = ((frozen_record.get("current") or {}).get("screen_v2")
                    if isinstance(frozen_record, dict) else None)
        source = metadata.get("source_evidence") if isinstance(metadata, dict) else None
        family_source = metadata.get("family_source_evidence") if isinstance(metadata, dict) else None

        def valid_evidence(value):
            refs = value.get("references") if isinstance(value, dict) else None
            return (isinstance(refs, list) and bool(refs) and all(
                isinstance(ref, dict) and isinstance(ref.get("uri"), str) and ref["uri"].strip()
                and isinstance(ref.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])
                for ref in refs))

        if (not isinstance(metadata, dict) or metadata.get("classification") != "A"
                or not isinstance(metadata.get("family_id"), str) or not metadata["family_id"].strip()
                or not valid_evidence(source) or not valid_evidence(family_source)
                or source.get("fixed_parameters") is not True
                or source.get("no_result_driven_edits") is not True):
            raise ValueError("遠端 A9 凍結版本未核驗為受控 A 類")
        from .core import load_target
        target = load_target(Path(spec.code_dir), config.symbols())
        if (target.code != spec.code or target.symbol != spec.symbol or target.timeframe != spec.timeframe
                or target.defaults != spec.params
                or set(target.defaults) != {parameter.name for parameter in target.params}
                or any(not parameter.fixed for parameter in target.params)):
            raise ValueError("遠端 A9 RunSpec 與凍結策略品種/週期/固定預設不符")
    identity = {"version": expected_version, "freeze_sha256": freeze_sha,
            "sheet_sha256": spec.sheet_sha256, "code_sha256": spec.code_sha256,
            "system_sha256": system["combined"]}
    if cot_identity is not None:
        identity["cot_identity"] = cot_identity
    return identity


def pinned_identity_unchanged(spec: RunSpec, pinned: dict, *, attempts: int = 3) -> bool:
    """Post-result recheck against the identity pinned at submission (review 2026-12-06 #7).

    Compares only immutable facts (frozen version, rule-sheet/code fingerprints, dependency
    fingerprint). It never reruns the environment-dependent qualification/source evidence of
    :func:`frozen_identity`; the result itself is already bound to the pinned manifest. Returns
    False only for a genuine change. A file that is momentarily unreadable is retried and, if it
    stays unreadable, does not reject a result whose validation segment is already spent.
    """
    import time
    frozen = None
    for attempt in range(max(1, attempts)):
        try:
            frozen = freeze_status(Path(spec.code_dir))
            break
        except (OSError, ValueError):
            if attempt + 1 < attempts:
                time.sleep(0.2)
    if frozen is None:
        return True
    return (frozen.get("status") == "frozen" and not frozen.get("deps_changed")
            and frozen.get("version") == pinned.get("version")
            and frozen.get("sheet_sha256") == pinned.get("sheet_sha256") == spec.sheet_sha256
            and frozen.get("code_sha256") == pinned.get("code_sha256") == spec.code_sha256)


def compute(root: Path, manifest: dict, manifest_sha256: str) -> dict:
    from .runs import execute

    if manifest.get("protocol") != "screen-v1":
        raise ValueError("遠端篩選清單版本無效")
    project = root / "project"
    request = manifest["request"]
    spec = RunSpec(**request, code_dir="", data_dir="")
    settings = config.settings()
    warm, end = validate_spec(spec, settings["segments"], config.symbols(),
                              a9_enabled=(settings.get("screen_v2") or {}).get("remote_a9_enabled") is True)
    spec = replace(spec, code_dir=str(project / "strategies" / spec.code), data_dir=str(project / "data"))
    configure_worker_cot_cache(root, Path(spec.code_dir))
    verify_worker_eligibility_authority(root, project, Path(spec.code_dir))
    freeze = frozen_identity(spec)
    if freeze != manifest["freeze"]:
        raise ValueError("遠端篩選凍結指紋與清單不符")

    cache = root.parent.parent / "cache"
    data = manifest["data_files"]
    years = set()
    for item in data:
        digest, year = item["sha256"], item["year"]
        if (item.get("symbol", spec.symbol) != spec.symbol or not re.fullmatch("[0-9a-f]{64}", digest)
                or type(year) is not int or year not in spec.data_years() or year in years):
            raise ValueError("遠端篩選行情清單無效")
        years.add(year)
        target = Path(spec.data_dir) / "m1" / spec.symbol / f"{year}.parquet"
        materialize_year(cache, target, digest, year, warm, end)
    if not years:
        raise ValueError("遠端篩選沒有派發行情資料")
    if spec.screen_authorization is not None:
        missing_years = sorted(a9_required_years(spec) - years)
        if missing_years:
            raise ValueError(f"遠端 A9 缺少 A 類第一批區間的正式行情年度：{missing_years}")

    if (root / "cancel.requested").exists():
        raise RuntimeError("篩選工作已取消")
    market_workspace = root / "market"
    market_workspace.mkdir()
    result = execute(spec, market_workspace=market_workspace)
    envelope = json_bytes({"manifest_sha256": manifest_sha256, "result": result})
    (root / "result.json").write_bytes(envelope)
    return {"manifest_sha256": manifest_sha256, "result_sha256": hashlib.sha256(envelope).hexdigest()}
