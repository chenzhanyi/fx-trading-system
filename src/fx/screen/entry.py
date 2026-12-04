"""Shared request setup for command line and queued screening."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


def encode_rules_snapshot(snapshot: dict[str, Any]) -> tuple[bytes, str]:
    """Encode a submission snapshot and return its wire bytes and SHA-256."""
    from .v2_rules import canonical_json

    body = canonical_json(snapshot).encode("utf-8")
    return body, hashlib.sha256(body).hexdigest()


def _read_rules_snapshot(path: str | Path, expected_digest: str | None) -> Any:
    """Read and verify the queue's immutable snapshot using the CLI contract."""
    from .core import ScreenRefused

    try:
        snapshot_path = Path(path)
        if snapshot_path.is_symlink():
            raise ValueError("symbolic link")
        raw_snapshot = snapshot_path.read_bytes()
        actual_digest = hashlib.sha256(raw_snapshot).hexdigest()
        if (not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
                or actual_digest != expected_digest):
            raise ValueError("hash mismatch")
        rules_submission = json.loads(raw_snapshot)
    except (OSError, TypeError, ValueError):
        raise ScreenRefused("內部篩選規則快照格式錯誤") from None
    return rules_submission


def _a_screen_worker(dirs, rules):
    """The console submits one frozen version per job. Ordinary research keeps its usual cache policy."""
    from ..stratgen.freeze import FREEZE_NAME, read_freeze
    from .legacy_review import screen_metadata

    worker = os.environ.get("FX_SCREEN_WORKER")
    if not worker or worker == "local" or rules["mode"] != "v2" or not dirs:
        return None
    for directory in dirs:
        if directory.is_symlink() or (directory / FREEZE_NAME).is_symlink():
            return None
        try:
            freeze = read_freeze(directory)
        except OSError:
            return None
        current = freeze.get("current") if isinstance(freeze, dict) else None
        metadata = screen_metadata(directory, current)
        if not isinstance(metadata, dict) or metadata.get("classification") != "A":
            return None
    return worker


def run_screen_request(dirs: list[Path], *, workers: int | None, rerun: bool, tune_only: bool,
                       no_pregate: bool, all_strategies: bool, summary_dir: Path,
                       submission_snapshot_file: str | Path | None = None,
                       submission_snapshot_file_sha256: str | None = None,
                       submission_request_id: str | None = None) -> dict[str, Any]:
    """Build the frozen request context and run core.screen for the CLI adapter."""
    from ..data import config
    from ..shadow.hosts import a_screen_market_cache
    from . import core

    if submission_snapshot_file is not None:
        rules_submission = _read_rules_snapshot(
            submission_snapshot_file, submission_snapshot_file_sha256)
    else:
        rules_submission = core.submission_snapshot()
    core.validate_submission_snapshot(rules_submission)
    legacy = rules_submission["legacy"]
    live_screen = config.settings()["screen"]
    if no_pregate:
        from .pregate import config as normalize_pregate
        normalize_pregate(live_screen)  # malformed policy still fails closed
        live_screen = {}
    ctx = core.make_ctx(cfg=legacy["config"], segments=legacy["segments"], workers=workers,
                        pregate_cfg=live_screen)
    expected = os.environ.get("FX_SCREEN_EXPECTED_VERSION")
    try:
        expected_version = int(expected) if expected is not None else None
    except ValueError:
        sys.exit("內部篩選版本限制格式錯誤")
    if expected_version is not None and (expected_version < 1 or all_strategies or rerun or tune_only):
        sys.exit("內部篩選版本限制格式錯誤")
    sheet_hash = os.environ.get("FX_SCREEN_EXPECTED_SHEET_SHA256")
    code_hash = os.environ.get("FX_SCREEN_EXPECTED_CODE_SHA256")
    expected_fingerprint = None
    if sheet_hash is not None or code_hash is not None:
        if expected_version is None or not all(re.fullmatch(r"[0-9a-f]{64}", value or "")
                                                for value in (sheet_hash, code_hash)):
            sys.exit("內部篩選指紋格式錯誤")
        expected_fingerprint = (sheet_hash, code_hash)
    with a_screen_market_cache(_a_screen_worker(dirs, rules_submission["rules"])):
        return core.screen(dirs, ctx=ctx, rerun=rerun, tune_only=tune_only,
                           summary_path=(summary_dir / "_篩選總表.json")
                           if all_strategies and rules_submission["rules"]["mode"] != "v2" else None,
                           expected_version=expected_version, expected_fingerprint=expected_fingerprint,
                           rules_submission=rules_submission,
                           request_id=submission_request_id)
