"""數據分段與保留段守衛。區間一律左閉右開、UTC。

守衛在引擎入口（run_backtest）裡：實際回測區間觸及保留段而沒有顯式放行 ⟹ 拋 HoldoutError；
放行（HoldoutPass）時追加一行使用記錄。命令行、截斷測試、策略校驗、抽查都經過 run_backtest，
因此都受同一道守衛保護。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


class HoldoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class HoldoutPass:
    """顯式放行保留段。strategy 寫進使用記錄；log_path 為 None 時寫到 settings.yaml 的 holdout_log。

    log_path 只供測試把記錄寫到臨時目錄（不再接受環境變量覆蓋，見 config.path）。
    """
    strategy: str
    log_path: Path | None = None
    family_id: str | None = None
    version_id: str | None = None
    reservation_id: str | None = None
    ledger_path: Path | None = None
    # 兩輪制第二輪的保留段成本口徑（保留段成本模型的代號與快照）；給了就追加寫進使用記錄，舊記錄沒有這三欄。
    cost_model_id: str | None = None
    profile_sha256: str | None = None
    profile_cutoff_utc: str | None = None


def _ts(x):
    if x is None:
        return None
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def segment_range(segments: dict, name: str) -> tuple[pd.Timestamp, pd.Timestamp | None]:
    if name not in segments:
        raise KeyError(f"未知分段 {name}，可選 {list(segments)}")
    a, b = segments[name]
    return _ts(a), _ts(b)


def overlaps_holdout(segments: dict, start, end) -> bool:
    h0, h1 = segment_range(segments, "holdout")
    start, end = _ts(start), _ts(end)
    after_start = end is None or end > h0
    before_end = h1 is None or start is None or start < h1
    return after_start and before_end


def _write_log(log_path: Path, strategy: str, symbol: str, timeframe: str, start, end,
               extra: tuple[str, ...] = ()) -> None:
    fields = [datetime.now(timezone.utc).isoformat(timespec="seconds"), strategy, symbol,
              timeframe, str(_ts(start)), str(_ts(end)), *extra]
    line = "\t".join(str(f) for f in fields)
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def guard(segments: dict, start, end, *, allow: bool, log_path: Path, strategy: str,
          symbol: str, timeframe: str) -> bool:
    """與保留段重疊且未顯式允許 ⟹ 拋 HoldoutError；允許則追加一行使用記錄。返回是否重疊。"""
    if not overlaps_holdout(segments, start, end):
        return False
    if not allow:
        raise HoldoutError(f"區間 {start} ~ {end} 與保留段重疊；確需使用請加 --holdout")
    _write_log(log_path, strategy, symbol, timeframe, start, end)
    return True


def default_segments() -> dict:
    from ..data import config
    return config.settings()["segments"]


def has_v2_first_round_identity(symbol: str, strategy: str, *, ledger_path: str | Path | None = None) -> bool:
    """Use the lineage ledger as the single source for ordinary holdout pre-read guards."""
    from ..data import config

    raw = ledger_path
    if raw is None:
        raw = (config.settings().get("screen_v2") or {}).get("family_ledger")
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        return False
    path = Path(raw)
    if not path.is_absolute():
        path = config.ROOT / path
    if not path.is_file():
        return False
    from ..screen.v2_lineage import LineageLedger

    # Let database errors propagate: callers must not authorize a read when the
    # authoritative identity ledger exists but cannot be checked.
    return LineageLedger(path).has_first_round_strategy(symbol, strategy)


def has_current_legacy_screen_record(strategy: str, symbol: str) -> bool:
    """Preserve an exact, already-screened legacy version while rejecting stale records."""
    import json
    from ..data.config import ROOT
    from ..stratgen.freeze import current_hashes, read_freeze
    from ..screen.legacy_review import has_qualification

    code_dir = Path(ROOT) / "strategies" / strategy
    if code_dir.is_symlink() or not code_dir.is_dir():
        return False
    try:
        record = json.loads((code_dir / "篩選記錄.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if (not isinstance(record, dict) or record.get("code") != strategy or record.get("symbol") != symbol
            or record.get("ruleset_id") == "two_round_v2"
            or not isinstance(record.get("gates"), dict)
            or not all(isinstance(record["gates"].get(str(n)), dict) for n in range(1, 6))):
        return False
    sheet_hash, code_hash = current_hashes(code_dir)
    if record.get("sheet_sha256") != sheet_hash or record.get("code_sha256") != code_hash:
        return False
    payload = read_freeze(code_dir)
    current = (payload or {}).get("current") if isinstance(payload, dict) else None
    if isinstance(current, dict) and record.get("version") != current.get("version"):
        return False
    if isinstance(current, dict) and ("screen_v2" in current or has_qualification(code_dir, current.get("version"))):
        return False
    return True


def requires_v2_holdout_receipt(symbol: str, strategy: str, *, metadata: dict | None = None,
                                receipt_requested: bool = False, active: bool | None = None,
                                ledger_path: str | Path | None = None) -> bool:
    """Shared pre-read mode decision for CLI and engine holdout entry points."""
    from ..strategies import BUILTIN
    if strategy in BUILTIN:
        return False
    if receipt_requested or has_v2_first_round_identity(symbol, strategy, ledger_path=ledger_path):
        return True
    if active is None:
        from ..screen.v2_rules import snapshot_for_submission
        active = snapshot_for_submission().enabled
    if not active:
        from ..data.config import ROOT
        from ..screen.legacy_review import has_qualification
        from ..stratgen.freeze import read_freeze
        directory = ROOT / "strategies" / strategy
        freeze = read_freeze(directory)
        current = freeze.get("current") if isinstance(freeze, dict) else None
        version = current.get("version") if isinstance(current, dict) else None
        return has_qualification(directory, version)
    if metadata is not None:
        return True
    return not has_current_legacy_screen_record(strategy, symbol)


def check_run(segments: dict | None, start, end, holdout: HoldoutPass | None, *, symbol: str,
              timeframe: str) -> bool:
    """引擎入口的守衛：[start, end) 是實際回測區間。返回是否用了保留段。"""
    segs = default_segments() if segments is None else segments
    if not overlaps_holdout(segs, start, end):
        return False
    h0 = segment_range(segs, "holdout")[0]
    if holdout is None:
        raise HoldoutError(f"回測區間 {_ts(start)} ~ {_ts(end)} 觸及保留段（{h0.date()} 起）。"
                           "保留段只在最後驗收時顯式使用一次；命令行要加 --holdout 才放行。")
    if not isinstance(holdout, HoldoutPass):
        raise TypeError("holdout 只接受 HoldoutPass（顯式放行）")
    # 成本口徑三欄在消耗任何預約之前驗：要嘛全給、要嘛全不給（舊口徑）。
    cost = (holdout.cost_model_id, holdout.profile_sha256, holdout.profile_cutoff_utc)
    if any(v is not None for v in cost) and not all(
            isinstance(v, str) and v and "\t" not in v and "\n" not in v for v in cost):
        raise HoldoutError("保留段成本口徑三欄（cost_model_id、profile_sha256、profile_cutoff_utc）須同時給出")
    v2_meta = _v2_strategy_metadata(holdout.strategy)
    from ..data import config
    ledger_value = (config.settings().get("screen_v2") or {}).get("family_ledger")
    configured_ledger = None
    if isinstance(ledger_value, str) and ledger_value.strip():
        configured_ledger = Path(ledger_value)
        if not configured_ledger.is_absolute():
            configured_ledger = config.ROOT / configured_ledger
    ledger = None
    if configured_ledger is not None and configured_ledger.is_file():
        from ..screen.v2_lineage import LineageLedger
        ledger = LineageLedger(configured_ledger)
    receipt_requested = bool(holdout.family_id or holdout.version_id or holdout.reservation_id or holdout.ledger_path)
    if receipt_requested and v2_meta is None:
        raise HoldoutError("保留段 receipt 缺少可驗證的兩輪制凍結metadata")
    from ..screen.v2_rules import snapshot_for_submission
    active_v2 = snapshot_for_submission().enabled
    # Supplying any receipt field opts into the v2 authorization contract even when
    # metadata is present but the global router is currently inactive. Otherwise a
    # partial/forged receipt could slip through the legacy path.
    needs_v2_receipt = requires_v2_holdout_receipt(symbol, holdout.strategy, metadata=v2_meta,
        receipt_requested=receipt_requested, active=active_v2, ledger_path=configured_ledger)
    if needs_v2_receipt:
        # A v2 lineage entry with missing/corrupt freeze metadata cannot fall back to legacy auth.
        if v2_meta is None:
            raise HoldoutError("兩輪制家族凍結metadata缺失，拒絕普通保留段放行")
        if (not holdout.family_id or not holdout.version_id or not holdout.reservation_id
                or holdout.ledger_path is None or holdout.family_id != v2_meta.get("family_id")):
            raise HoldoutError("兩輪制家族需要有效的第二輪 reservation receipt")
        from ..screen.v2_lineage import LineageError, LineageLedger
        raw = (config.settings().get("screen_v2") or {}).get("family_ledger")
        if not isinstance(raw, str) or not raw.strip():
            raise HoldoutError("缺少 screen_v2.family_ledger，拒絕家族保留段使用")
        expected_path = Path(raw)
        if not expected_path.is_absolute():
            expected_path = config.ROOT / expected_path
        if Path(holdout.ledger_path).resolve() != expected_path.resolve():
            raise HoldoutError("保留段 receipt ledger 與服務端配置不符")
        if holdout.version_id != f"{holdout.strategy}:v{v2_meta.get('freeze_version')}":
            raise HoldoutError("保留段 receipt 凍結版本不符")
        try:
            consumed = (ledger or LineageLedger(expected_path)).consume_holdout(
                holdout.reservation_id, symbol=symbol, family_id=holdout.family_id,
                version_id=holdout.version_id, strategy_code=holdout.strategy)
        except (LineageError, OSError, ValueError) as exc:
            raise HoldoutError(f"兩輪制保留段 reservation 無效：{exc}") from exc
        if _ts(start) != _ts(consumed["start_utc"]) or _ts(end) != _ts(consumed["end_exclusive_utc"]):
            raise HoldoutError("實際保留段區間與預約時凍結的 UTC 區間不符")
    if holdout.log_path is None:
        from ..data import config
        log_path = config.path("holdout_log")
    else:
        log_path = holdout.log_path
    _write_log(log_path, holdout.strategy, symbol, timeframe, start, end,
               cost if cost[0] is not None else ())
    return True


def _v2_strategy_metadata(strategy: str) -> dict | None:
    """Return current v2 freeze metadata; malformed records fail closed as v2 when tagged."""
    if not isinstance(strategy, str) or not strategy:
        return None
    try:
        from ..data.config import ROOT
        from ..screen.legacy_review import has_qualification, screen_metadata
        import json
        path = ROOT / "strategies" / strategy / "凍結.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        current = raw.get("current") if isinstance(raw, dict) else None
        meta = screen_metadata(path.parent, current)
        if isinstance(meta, dict):
            return {**meta, "freeze_version": current.get("version")}
        if isinstance(current, dict) and ("screen_v2" in current or has_qualification(path.parent, current.get("version"))):
            return {"_invalid_screen_v2_metadata": True, "freeze_version": current.get("version")}
        return None
    except (OSError, ValueError, TypeError):
        return None
