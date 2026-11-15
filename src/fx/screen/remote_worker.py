"""Manifest validation and compact results for one assigned screening backtest."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path

import pandas as pd

from ..backtest.segments import overlaps_holdout, segment_range
from ..data import config
from ..data.cache_files import link_verified
from ..strategies.loader import CODE_RE
from ..stratgen.freeze import FREEZE_NAME, freeze_status
from .core import system_sha256
from .runs import RunSpec


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def validate_spec(spec: RunSpec, segments: dict, symbols: dict) -> tuple[pd.Timestamp, pd.Timestamp]:
    if not CODE_RE.fullmatch(spec.code) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,31}", spec.symbol):
        raise ValueError("遠端篩選策略或品種代號不合法")
    if spec.symbol not in symbols or spec.spec != symbols[spec.symbol]:
        raise ValueError("遠端篩選品種規格與設定不符")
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
    freeze_sha = hashlib.sha256((Path(spec.code_dir) / FREEZE_NAME).read_bytes()).hexdigest()
    return {"version": expected_version, "freeze_sha256": freeze_sha,
            "sheet_sha256": spec.sheet_sha256, "code_sha256": spec.code_sha256,
            "system_sha256": system["combined"]}


def compute(root: Path, manifest: dict, manifest_sha256: str) -> dict:
    from .runs import execute

    if manifest.get("protocol") != "screen-v1":
        raise ValueError("遠端篩選清單版本無效")
    project = root / "project"
    request = manifest["request"]
    spec = RunSpec(**request, code_dir="", data_dir="")
    validate_spec(spec, config.settings()["segments"], config.symbols())
    spec = replace(spec, code_dir=str(project / "strategies" / spec.code), data_dir=str(project / "data"))
    freeze = frozen_identity(spec)
    if freeze != manifest["freeze"]:
        raise ValueError("遠端篩選凍結指紋與清單不符")

    cache = root.parent.parent / "cache"
    data = manifest["data_files"]
    years = set()
    for item in data:
        digest, year = item["sha256"], item["year"]
        if (not re.fullmatch("[0-9a-f]{64}", digest) or type(year) is not int
                or year not in spec.data_years() or year in years):
            raise ValueError("遠端篩選行情清單無效")
        years.add(year)
        target = Path(spec.data_dir) / "m1" / spec.symbol / f"{year}.parquet"
        link_verified(cache, target, digest)
    if not years:
        raise ValueError("遠端篩選沒有派發行情資料")

    if (root / "cancel.requested").exists():
        raise RuntimeError("篩選工作已取消")
    market_workspace = root / "market"
    market_workspace.mkdir()
    result = execute(spec, market_workspace=market_workspace)
    envelope = json_bytes({"manifest_sha256": manifest_sha256, "result": result})
    (root / "result.json").write_bytes(envelope)
    return {"manifest_sha256": manifest_sha256, "result_sha256": hashlib.sha256(envelope).hexdigest()}
