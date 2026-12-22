"""Fail-closed family second round: qualify from frozen first-round records, reserve, then read holdout.

2026-12-16 起第二輪在影子之前；影子資格（second_round.shadow 門檻）改為上線前的資格，見 shadow_qualification。
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pandas as pd

from ..data import config as data_config
from ..stratgen.freeze import freeze_status, read_freeze
from .v2_lineage import HoldoutReservation, LineageError, LineageLedger
from .v2_rules import RulesSnapshot, canonical_hash, snapshot_for_submission


REVIEWED_SECOND_ROUND_COT_EXTENSIONS = frozenset({
    "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2",
})


class SecondRoundError(RuntimeError):
    pass


class TransientSecondRoundError(SecondRoundError):
    """Environmental failure (I/O, git/subprocess timeout, cohort publication in progress,
    evidence temporarily unreadable). Before the holdout was read it never closes a family."""


def _is_transient(exc: BaseException) -> bool:
    return isinstance(exc, (TransientSecondRoundError, OSError, subprocess.SubprocessError,
                            sqlite3.OperationalError))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _datetime(value) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _add_months(value: datetime, months: int) -> datetime:
    month0 = value.month - 1 + months
    year, month = value.year + month0 // 12, month0 % 12 + 1
    import calendar
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def minimum_holdout_trades(config: dict, start_utc: str, end_exclusive_utc: str) -> int:
    formula = config["second_round"]["holdout_minimum_trades"]
    start, end = _datetime(start_utc), _datetime(end_exclusive_utc)
    years = (end - start).total_seconds() / 86400.0 / 365.2425
    return max(5, math.ceil(30 * years / 9))


def _append_audit(path: Path, event: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        payload = line.encode("utf-8")
        offset = 0
        while offset < len(payload):
            written = os.write(fd, payload[offset:])
            if written <= 0:
                raise OSError("short audit journal write")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _first_round_floor(record: dict) -> float:
    round1 = record.get("round1")
    if not isinstance(round1, dict):
        raise SecondRoundError("第一輪篩選記錄缺少 bootstrap 下界")
    iid, block, lower = (round1.get("iid_lower_bound"), round1.get("moving_block_lower_bound"),
                         round1.get("lower_bound"))
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (iid, block, lower)):
        raise SecondRoundError("第一輪較嚴信賴下界無效")
    floor = min(float(iid), float(block))
    if float(lower) != floor or floor <= 0:
        raise SecondRoundError("第一輪未以兩種 bootstrap 較嚴的正下界通過")
    return floor


def _reconcile_snapshot(journal, saved: dict, closures) -> dict:
    """Detached replay compare over exactly the snapshot later used for qualification."""
    from ..shadow.runner import _audit_skips, _new_execution
    from ..shadow.journal import encode
    market = saved["market"]
    if market.empty:
        return {"passed": False, "checks": {}, "reason": "empty_shadow_market"}
    execution = _new_execution(journal, saved["config"])
    execution.advance(market)
    actual = execution.ledgers()
    checks = {kind: encode(actual[kind]) == encode(saved[kind]) for kind in ("trades", "orders", "rejects")}
    checks["state"] = encode(execution.snapshot()) == encode(saved["status"].get("execution"))
    bad_skips, _ = _audit_skips(market, saved.get("skips", []), saved["config"], closures)
    checks["skips"] = bad_skips == 0
    return {"passed": all(checks.values()), "checks": checks,
            "n_trades": len(saved["trades"]), "as_of": saved["status"].get("as_of"),
            "snapshot_sha256": canonical_hash({"config": saved["config"], "status": saved["status"],
                "trades": saved["trades"], "orders": saved["orders"], "rejects": saved["rejects"],
                "market_sha256": hashlib.sha256(_market_for_hash(market).to_json(
                    orient="split", date_format="iso").encode()).hexdigest()})}


def _market_for_hash(market):
    """沒有任何斷網根 ⟹ 不含 network_outage 欄（與加欄之前的雜湊相同）。"""
    from ..shadow.execution import OUTAGE, outage_mask
    if OUTAGE in market and not outage_mask(market[OUTAGE]).any():
        return market.drop(columns=[OUTAGE])
    return market


def _shadow_proof(code: str, frozen_version: int, symbol: str, current: dict, first: dict, floor: float, *,
                  settings: dict, rules_config: dict, now: datetime) -> dict | None:
    """影子資格（second_round.shadow 那組門檻）：找一條這個凍結版本的實時影子管道，同時滿足
    加入後滿 N 個月、加入後完整進出的平倉 ≥ M 筆、期望值不低於首輪較嚴下界、逐項重放對帳全過。

    2026-12-16 起這是**第二輪之後、上線（掛載）之前**的資格，不再是第二輪的前置。條件、口徑與先前
    第二輪前置完全相同（start_clock＝實際加入時間、不許歷史重放），只是把最貴的重放對帳排到最後。
    """
    from ..shadow.runner import journal_root, journals, load_closures
    shadow_cfg = rules_config["second_round"]["shadow"]
    min_months = int(shadow_cfg["minimum_calendar_months"])
    min_trades = int(shadow_cfg["minimum_closed_trades"])
    closures = load_closures((settings.get("shadow") or {}).get("closures", []))
    for journal in journals(journal_root(settings)):
        try:
            snap = journal.read_snapshot(limit=-1, replay=True)
            config, status = snap["config"], snap["status"]
            if (config.get("strategy") != code or config.get("version") != frozen_version
                    or config.get("symbol") != symbol or config.get("simulated") is True
                    or config.get("sheet_sha256") != current.get("sheet_sha256")
                    or config.get("code_sha256") != current.get("code_sha256")
                    or config.get("deps_sha256") != (current.get("deps") or {}).get("combined")):
                continue
            enrolled = _datetime(config["start"])
            screened_at = _datetime(first["screened_at"])
            if enrolled < screened_at:
                continue
            ready_at = _add_months(enrolled, min_months)
            if now < ready_at:
                continue
            as_of = status.get("as_of")
            if not as_of or _datetime(as_of) < ready_at:
                continue
            # A trade only qualifies when its entire lifecycle is inside the
            # actual enrollment window; pre-enrollment entries closing later
            # must not manufacture the required shadow sample.
            trades = [t for t in snap.get("trades", []) if t.get("entry_time") and t.get("exit_time")
                      and enrolled <= _datetime(t["entry_time"])
                      and enrolled <= _datetime(t["exit_time"]) <= now]
            if len(trades) < min_trades:
                continue
            screen_lots = float(first.get("round1", {}).get("expectancy_lots", 0))
            if not math.isfinite(screen_lots) or screen_lots <= 0:
                continue
            symbol_spec = first.get("round1", {}).get("symbol_spec") or {}
            denom = (float(symbol_spec.get("pip_size", 0))
                     * float(symbol_spec.get("contract_size", 0)) * screen_lots)
            if not math.isfinite(denom) or denom <= 0:
                continue
            values = [float(t["pnl_usd"]) / denom for t in trades]
            if not values or not all(math.isfinite(x) for x in values):
                continue
            expectancy = sum(values) / len(values)
            if expectancy < floor:
                continue
            checks = _reconcile_snapshot(journal, snap, closures.get((config.get("source"), symbol), ()))
            if checks.get("passed") is not True or not checks.get("checks") or not all(checks["checks"].values()):
                continue
            return {"code": code, "version": frozen_version, "first_round_floor_pips": floor,
                    "shadow_pipeline": journal.directory.name, "shadow_start": config["start"],
                    "shadow_as_of": as_of, "shadow_months_minimum": min_months,
                    "shadow_trades_minimum": min_trades,
                    "shadow_closed_trades": len(trades), "shadow_expectancy_pips": expectancy,
                    "shadow_reconciliation": checks, "shadow_snapshot_sha256": checks["snapshot_sha256"]}
        except Exception:
            # A malformed or concurrently changing pipeline can never qualify.
            continue
    return None


def shadow_qualification(code: str, *, settings: dict | None = None, rules_config: dict | None = None,
                         now: datetime | None = None, strategies_dir: Path | None = None) -> dict:
    """上線前的影子資格（只讀）：``{"passed", "detail", "proof"}``。

    只認兩輪制首輪合格、與當前凍結版本逐項一致的篩選記錄（期望值下界取它的首輪較嚴下界）；門檻讀
    config/screen_v2.yaml 的 second_round.shadow。舊制（五道門）記錄沒有首輪下界 ⟹ 不通過。"""
    from .v2_rules import load_rules
    settings = data_config.settings() if settings is None else settings
    now = (now or _utc_now()).astimezone(timezone.utc)
    code_dir = Path(strategies_dir or data_config.ROOT / "strategies") / code
    try:
        if rules_config is None:
            rules_config = json.loads(load_rules()._config_json)
        fz = read_freeze(code_dir)
        current = (fz or {}).get("current") if isinstance(fz, dict) else None
        status = freeze_status(code_dir)
    except (OSError, ValueError) as exc:
        return {"passed": False, "detail": f"影子資格讀不出來：{type(exc).__name__}", "proof": None}
    if (not isinstance(current, dict) or status.get("status") != "frozen" or status.get("deps_changed")):
        return {"passed": False, "detail": "沒有與凍結版本一致的程式", "proof": None}
    record = _safe_json(code_dir / "篩選記錄.json")
    if (not isinstance(record, dict) or record.get("ruleset_id") != "two_round_v2"
            or record.get("passed") is not True or record.get("first_round_passed") is not True
            or record.get("version") != current.get("version")
            or record.get("sheet_sha256") != current.get("sheet_sha256")
            or record.get("code_sha256") != current.get("code_sha256")):
        return {"passed": False, "detail": "沒有兩輪制首輪合格的當前版本記錄，無法判影子資格", "proof": None}
    try:
        floor = _first_round_floor(record)
    except SecondRoundError as exc:
        return {"passed": False, "detail": str(exc), "proof": None}
    proof = _shadow_proof(code, int(current["version"]), record.get("symbol"), current, record, floor,
                          settings=settings, rules_config=rules_config, now=now)
    if proof is None:
        cfg = rules_config["second_round"]["shadow"]
        return {"passed": False, "proof": None,
                "detail": (f"影子尚未達標（需加入滿 {cfg['minimum_calendar_months']} 個月、"
                           f"{cfg['minimum_closed_trades']} 筆平倉、對帳全過、期望值不低於首輪下界）")}
    return {"passed": True, "proof": proof,
            "detail": f"{proof['shadow_pipeline']}：{proof['shadow_closed_trades']} 筆平倉，影子資格達標"}


def _production_qualification(symbol: str, family_id: str, *, ledger: LineageLedger,
                              settings: dict, rules: RulesSnapshot, now: datetime) -> dict:
    """Read frozen records only; no holdout market source and no shadow ledger is touched.

    2026-12-16 裁定的順序：首輪 → 相關性去重 → **第二輪保留段** → 影子 → 掛載。第二輪不再要求影子資格當前置
    （影子資格改在掛載／打包時判，見 ``shadow_qualification``）。其餘前置照舊：首輪合格且規則指紋一致、
    凍結版本一致、目前 cohort 候選、家族已登記並有首輪預約；保留段成本快照在預約前由 preflight 釘住。
    """
    from .legacy_review import screen_metadata
    from .v2_correlation import is_current_candidate

    family = ledger.get_family(symbol, family_id)
    if family["n"] is None:
        raise SecondRoundError("此家族沒有第一輪 N 預約")
    strategy_root = data_config.ROOT / "strategies"
    candidates = []
    for version in family["versions"]:
        code = version["strategy_code"]
        code_dir = strategy_root / code
        fz = read_freeze(code_dir)
        current = (fz or {}).get("current") if isinstance(fz, dict) else None
        metadata = screen_metadata(code_dir, current)
        if not isinstance(current, dict) or not isinstance(metadata, dict) or metadata.get("family_id") != family_id:
            continue
        frozen_status = freeze_status(code_dir)
        if frozen_status.get("status") != "frozen" or frozen_status.get("deps_changed"):
            continue
        record = _safe_json(code_dir / "篩選記錄.json")
        if (not isinstance(record, dict) or record.get("passed") is not True
                or record.get("first_round_passed") is not True
                or record.get("ruleset_id") != rules.ruleset_id
                or record.get("rules_hash") != rules.config_sha256
                or record.get("version") != current.get("version")
                or record.get("sheet_sha256") != current.get("sheet_sha256")
                or record.get("code_sha256") != current.get("code_sha256")
                or record.get("lineage", {}).get("family_id") != family_id):
            continue
        if record.get("symbol") != symbol:
            continue
        candidate_ok, _ = is_current_candidate(
            code, symbol, family_id, version["version_id"], rules.config_sha256,
            strategies_dir=strategy_root, cohort_dir=_cohort_dir(settings))
        if not candidate_ok:
            continue
        reservation = ledger.first_round_reservation(symbol, family_id, version["version_id"])
        if reservation is None or reservation["rules_hash"] != rules.config_sha256:
            continue
        try:
            floor = _first_round_floor(record)
        except SecondRoundError:
            continue
        candidates.append((int(version["sequence"]), code, int(current["version"]), version["version_id"],
                           record, floor, current))
    if not candidates:
        raise SecondRoundError("找不到此家族與目前規則指紋一致的第一輪合格凍結版本")
    # Choose the earliest registered version deterministically; do not rank versions by results.
    candidates.sort(key=lambda item: item[0])
    seq, code, frozen_version, version_id, first, floor, current = candidates[0]
    return {"symbol": symbol, "family_id": family_id, "classification": family["classification"],
            "version_id": version_id, "strategy_code": code,
            "strategy_version": frozen_version, "first_round_record": first,
            "sheet_sha256": current["sheet_sha256"], "code_sha256": current["code_sha256"],
            "deps_sha256": (current.get("deps") or {}).get("combined"),
            "rules_hash": rules.config_sha256,
            "cohort_id": (first.get("cohort") or {}).get("cohort_id"),
            "first_round_floor_pips": floor, "shadow": None,
            "order": "holdout_before_shadow",
            "cot_binding": current.get("cot_binding")}


def _production_holdout_provider(qualification: dict, reservation: HoldoutReservation, *,
                                 settings: dict, ledger_path: Path, cot_store=None) -> dict:
    """The only production data path: reserve first, then load configured OANDA M1 and run."""
    import numpy as np
    from ..backtest import CostModel, HoldoutPass, Sizing, run_backtest
    from ..backtest.ledger import summarize
    from ..data import store
    from ..strategies.loader import load_class, load_module

    symbol, code = qualification["symbol"], qualification["strategy_code"]
    # 成本口徑必須在預約前由 preflight 釘住；缺了就在讀任何行情之前退出（預約釋放、家族不封閉）。
    cost_pin = _pinned_holdout_cost(qualification)
    code_dir = data_config.ROOT / "strategies" / code
    _assert_frozen_version(code_dir, qualification)
    _assert_current_candidate(qualification, settings)
    binding = qualification.get("cot_binding")
    module = load_module(code_dir)
    if binding is not None:
        from ..data.cot_extension import CotExtensionStore
        expected_extension = ((qualification.get("cot_coverage") or {}).get("extension_manifest_sha256"))
        if (not isinstance(cot_store, CotExtensionStore)
                or cot_store.base_manifest_sha256 != binding.get("cot_data_manifest_sha256")
                or cot_store.extension_manifest_sha256 != expected_extension
                or not isinstance(cot_store.live_manifest_sha256, str)):
            raise SecondRoundError("COT 保留段缺少預約前釘住的 base/extension/live 三 SHA")
        strategy_class = load_class(code_dir, cot_binding=binding, cot_store=cot_store)
    else:
        strategy_class = module.Strategy
    strategy = strategy_class(**dict(module.DEFAULTS))
    start, end = _datetime(reservation.start), _datetime(reservation.end_exclusive)
    from ..stratgen.warmup import resolve
    warmup = resolve(code_dir, start, int(settings["backtest"]["warmup_days"]),
                     data_dir=data_config.data_dir(), symbol=symbol, variants=[module.DEFAULTS]).days
    warm = pd.Timestamp(start) - pd.Timedelta(days=warmup)
    years = range(warm.year, (pd.Timestamp(end) - pd.Timedelta(minutes=1)).year + 1)
    m1 = store.read_m1(data_config.data_dir(), symbol, years=years)
    _assert_frozen_version(code_dir, qualification)
    _assert_current_candidate(qualification, settings)
    if m1.empty:
        raise SecondRoundError("保留段區間沒有 M1 數據")
    m1 = m1[(m1["time"] >= warm) & (m1["time"] + pd.Timedelta(minutes=1) <= pd.Timestamp(end))].reset_index(drop=True)
    _assert_frozen_version(code_dir, qualification)
    _assert_current_candidate(qualification, settings)
    segments = dict(settings["segments"])
    segments["holdout"] = [reservation.start, reservation.end_exclusive]
    round1 = qualification["first_round_record"].get("round1") or {}
    screen_lots = float(round1.get("expectancy_lots", 0))
    if not math.isfinite(screen_lots) or screen_lots <= 0:
        raise SecondRoundError("第一輪凍結記錄缺少有效的固定手數")
    frozen_spec = round1.get("symbol_spec")
    required_spec = ("pip_size", "contract_size", "lot_step", "min_lot")
    if (not isinstance(frozen_spec, dict) or not all(
            isinstance(frozen_spec.get(key), (int, float)) and not isinstance(frozen_spec.get(key), bool)
            and math.isfinite(float(frozen_spec[key])) and float(frozen_spec[key]) > 0
            for key in required_spec) or frozen_spec.get("quote_currency") != "USD"):
        raise SecondRoundError("第一輪凍結記錄缺少完整有效的 symbol 單位快照")
    from . import holdout_cost
    try:
        # 保留段成本模型：OANDA 中價 ± Real03 UTC 星期×小時點差之半；引擎仍以 CostModel("data") 讀。
        m1 = holdout_cost.apply(m1, symbol, cost_pin["profile"], start=start, segments=segments,
                                spec=frozen_spec)
    except holdout_cost.HoldoutCostError as exc:
        # 回測守衛尚未消耗預約、沒有任何成績 ⟹ 整次拒絕並釋放預約（不靜默略過缺桶）。
        raise TransientSecondRoundError(f"保留段成本改寫拒絕：{exc}") from exc
    holdout = HoldoutPass(code, family_id=reservation.family_id, version_id=reservation.version_id,
                          reservation_id=reservation.reservation_id, ledger_path=ledger_path,
                          cost_model_id=cost_pin["cost_model_id"], profile_sha256=cost_pin["profile_sha256"],
                          profile_cutoff_utc=cost_pin["profile_cutoff_utc"])
    result = run_backtest(m1, strategy, symbol=symbol, spec=dict(frozen_spec),
                          timeframe=qualification["first_round_record"]["timeframe"], start=start, end=end,
                          cost=CostModel("data", slippage_pips=0.0), sizing=Sizing("fixed", lots=screen_lots),
                          initial_balance=float(settings["backtest"]["initial_balance"]),
                          segments=segments, holdout=holdout)
    _assert_frozen_version(code_dir, qualification)
    cot_evidence = None
    if binding is not None:
        from ..data.cot_context import validate_cot_evidence
        evidence_fn = getattr(strategy, "cot_evidence", None)
        cot_evidence = evidence_fn(include_actions=True) if callable(evidence_fn) else None
        if not validate_cot_evidence(cot_evidence, binding, require_actions=True, require_live=True,
                expected_live_manifest_sha256=cot_store.live_manifest_sha256,
                expected_extension_manifest_sha256=cot_store.extension_manifest_sha256,
                expected_composite_manifest_sha256=cot_store.composite_manifest_sha256):
            raise SecondRoundError("COT 保留段缺少與預約前 pin 相同的逐決策使用證據")
    trades = result.trades
    spec = frozen_spec
    denom = float(spec["pip_size"]) * float(spec["contract_size"]) * screen_lots
    values = np.asarray([float(t["pnl_usd"]) / denom for t in trades], dtype=float)
    costs = np.asarray([float(t["cost_usd"]) / denom for t in trades], dtype=float)
    summary = summarize(trades, float(settings["backtest"]["initial_balance"]))
    # 成本另列：成交筆數、毛點數（未扣成本）、成本點數；淨點數＝毛－成本。
    evidence = {"balance_depletion": summary["balance_depletion"]} if summary.get("balance_depletion") else {}
    return {**evidence, "n_trades": len(trades), "expectancy_pips": float(values.mean()) if len(values) else None,
            "net_pips": float(values.sum()), "cost_pips": float(costs.sum()),
            "gross_pips": float(values.sum() + costs.sum()),
            "cost_usd": summary.get("cost_usd", {}), "net_pnl_usd": summary.get("net_pnl_usd"),
            "cot_evidence": cot_evidence, "bootstrap": holdout_bootstrap(trades, values)}


HOLDOUT_BOOTSTRAP_CONFIDENCE = 0.95      # 用戶 12-16：第二輪下界證據（單側 95%，兩法各 10,000 次、種子 20261118）


def holdout_bootstrap(trades: list, values) -> dict:
    """第二輪下界證據（只加嚴將來的自動准入；不改第二輪通過標準）。用同一次、唯一獲准讀取的保留段成交，
    與首輪同一套 bootstrap（IID 與移動區塊取較低）。算不出來只記原因，絕不讓第二輪因此失敗或重讀保留段。"""
    from .v2_bootstrap import bootstrap_summary
    try:
        boot = bootstrap_summary(list(trades), values, confidence=HOLDOUT_BOOTSTRAP_CONFIDENCE,
                                 replicates=10_000, seed=20261118)
    except Exception as exc:                          # noqa: BLE001 — 證據缺失不影響第二輪結論
        return {"lower_bound": None, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    values_list = [round(float(v), 10) for v in values]
    boot["sample_sha256"] = hashlib.sha256(json.dumps(values_list).encode("utf-8")).hexdigest()
    return boot


def _pinned_holdout_cost(qualification: dict) -> dict:
    pin = qualification.get("holdout_cost")
    if (not isinstance(pin, dict) or not isinstance(pin.get("profile"), dict)
            or not all(isinstance(pin.get(k), str) and pin.get(k)
                       for k in ("cost_model_id", "profile_sha256", "profile_cutoff_utc"))):
        raise TransientSecondRoundError("缺少預約前釘住的保留段成本快照；保留段未讀取")
    return pin


def _pin_holdout_cost(qualification: dict, store: Path | None = None) -> dict:
    """預約前：載入唯一一份凍結的保留段成本快照並核對品種；任何不合格 ⟹ 拒絕預約。"""
    from . import holdout_cost
    symbol = qualification["symbol"]
    try:
        sha, profile = holdout_cost.active_profile(store)
        holdout_cost.check_symbol(profile, symbol, data_config.symbol(symbol))
    except OSError as exc:
        raise TransientSecondRoundError(f"保留段成本快照暫時無法讀取：{exc}") from exc
    except (holdout_cost.HoldoutCostError, KeyError, ValueError, TypeError) as exc:
        raise SecondRoundError(f"保留段成本模型未就緒，拒絕保留段預約：{exc}") from None
    pin = {"cost_model_id": profile["model_id"], "profile_sha256": sha,
           "profile_cutoff_utc": profile["cutoff_utc"], "profile": profile}
    qualification["holdout_cost"] = pin
    return pin


def _assert_frozen_version(code_dir: Path, qualification: dict) -> None:
    """Genuine identity changes raise SecondRoundError; unreadable evidence is transient."""
    from .legacy_review import screen_metadata
    try:
        status = freeze_status(code_dir)
        payload = read_freeze(code_dir)
    except (OSError, ValueError) as exc:
        raise TransientSecondRoundError(f"凍結記錄暫時無法讀取：{exc}") from exc
    current = (payload or {}).get("current") if isinstance(payload, dict) else None
    if (status.get("status") != "frozen" or status.get("deps_changed") or not isinstance(current, dict)
            or current.get("version") != qualification["strategy_version"]
            or current.get("sheet_sha256") != qualification["sheet_sha256"]
            or current.get("code_sha256") != qualification["code_sha256"]
            or (current.get("deps") or {}).get("combined") != qualification["deps_sha256"]):
        raise SecondRoundError("策略凍結或依賴指紋在第二輪期間改變，家族已封閉")
    if current.get("cot_binding") != qualification.get("cot_binding"):
        raise SecondRoundError("COT 來源授權在第二輪期間改變，家族已封閉")
    try:
        metadata = screen_metadata(code_dir, current)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise TransientSecondRoundError(f"凍結版本的家族證據暫時無法核對：{exc}") from exc
    # Legacy qualification is pinned at approval, so a missing one is a genuine fact, not noise.
    if not isinstance(metadata, dict) or metadata.get("family_id") != qualification.get("family_id"):
        raise SecondRoundError("策略凍結或依賴指紋在第二輪期間改變（家族證據不符），家族已封閉")


def _cohort_dir(settings: dict) -> Path:
    raw = (settings.get("screen_v2") or {}).get("cohort_dir", "data/screen_v2/cohorts")
    path = Path(raw)
    return (data_config.ROOT / path if not path.is_absolute() else path).resolve()


def _assert_current_candidate(qualification: dict, settings: dict) -> None:
    from .v2_correlation import is_current_candidate
    try:
        ok, reason = is_current_candidate(
            qualification["strategy_code"], qualification["symbol"], qualification["family_id"],
            qualification["version_id"], qualification["rules_hash"],
            strategies_dir=data_config.ROOT / "strategies", cohort_dir=_cohort_dir(settings))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise TransientSecondRoundError(f"候選名單暫時無法核對：{exc}") from exc
    if not ok:
        # Candidate state can be mid-publication; before the holdout is read this never closes a family.
        raise TransientSecondRoundError(f"策略已不在目前v2 cohort候選中：{reason}")


def _production_preflight(qualification: dict, settings: dict) -> None:
    """Identity and environment checks that must pass before the sole holdout is reserved."""
    code_dir = data_config.ROOT / "strategies" / qualification["strategy_code"]
    _assert_frozen_version(code_dir, qualification)
    _assert_current_candidate(qualification, settings)
    _pin_holdout_cost(qualification)


def _execute_family(family_id: str, symbol: str, *, settings: dict, rules: RulesSnapshot,
                    ledger: LineageLedger, ledger_path: Path, audit_path: Path,
                    qualification_provider: Callable, holdout_provider: Callable,
                    now: datetime | None = None, cot_pin: dict | None = None,
                    preflight: Callable | None = None) -> dict:
    if not rules.enabled or rules.mode != "v2":
        raise SecondRoundError("screen_v2.enabled is false; second round is inactive")
    now = (now or _utc_now()).astimezone(timezone.utc)
    qualification = qualification_provider(symbol, family_id, ledger=ledger, settings=settings,
                                           rules=rules, now=now)
    start = rules.config["intervals"]["holdout"]["start"]
    end = _iso(now)
    cot_store = None
    cot_coverage = None
    cot_binding = qualification.get("cot_binding")
    if cot_binding is not None:
        from ..data.cot_context import interval_coverage
        from ..data.cot_index import (capture_current_index, capture_current_reports,
            verify_current_index_proof, verify_current_reports_proof)
        from ..strategies.loader import open_second_round_cot_store
        from ..inbox.cot_eligibility import verify_binding, verify_source_binding
        code_dir = data_config.ROOT / "strategies" / qualification["strategy_code"]
        if not verify_binding(cot_binding) or not verify_source_binding(code_dir, cot_binding):
            raise SecondRoundError("COT 第二輪來源原件或資格 manifest 無法核實；拒絕保留段預約")
        screen_cfg = settings.get("screen_v2") or {}
        extension_sha = screen_cfg.get("second_round_cot_extension_manifest_sha256")
        extension_history = screen_cfg.get("second_round_cot_extension_history") or []
        approved_extensions = REVIEWED_SECOND_ROUND_COT_EXTENSIONS
        if (not isinstance(extension_sha, str) or extension_sha not in approved_extensions
                or not isinstance(extension_history, list)
                or any(item not in approved_extensions for item in extension_history)):
            raise SecondRoundError("第二輪 COT 缺少 code-reviewed extension manifest pin")
        pin = cot_pin or {}
        base_sha = cot_binding.get("cot_data_manifest_sha256")
        if cot_pin is not None:
            if (pin.get("base_manifest_sha256") != base_sha
                    or pin.get("extension_manifest_sha256") not in approved_extensions
                    or not isinstance(pin.get("live_manifest_sha256"), str)
                    or len(pin["live_manifest_sha256"]) != 64):
                raise SecondRoundError("第二輪 COT replay pin 不在核准的三 SHA 收條中")
            extension_sha = pin["extension_manifest_sha256"]
        preflight_started = _utc_now()
        cot_store = open_second_round_cot_store(cot_binding, extension_sha,
            live_index_sha256=pin.get("live_manifest_sha256") if cot_pin is not None else None)
        if cot_pin is not None and (cot_store.base_manifest_sha256 != base_sha
                or cot_store.extension_manifest_sha256 != extension_sha
                or cot_store.live_manifest_sha256 != pin["live_manifest_sha256"]):
            raise SecondRoundError("第二輪 COT replay store 與預約收條三 SHA 不一致")
        from ..strategies.loader import load_class
        load_class(code_dir, cot_binding=cot_binding, cot_store=cot_store)
        from .core import system_sha256
        screen_system_sha = system_sha256()["combined"]
        if (not isinstance(screen_system_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", screen_system_sha)
                or (cot_pin is not None and pin.get("screen_system_sha256") != screen_system_sha)):
            raise SecondRoundError("第二輪 COT replay 的篩選/來源程式指紋與收條不同")
        try:
            preflight_root = data_config.cot_data_dir() / "preflight-index"
            if cot_pin is None:
                capture = capture_current_index(preflight_root, not_before_utc=preflight_started)
                html_bytes = Path(capture["html_path"]).read_bytes()
                receipt_bytes = Path(capture["receipt_path"]).read_bytes()
                moving_reports = capture_current_reports(preflight_root, not_before_utc=preflight_started)
                # 上限＝目錄與 8 份 moving reports 都抓完之後的檢查時刻；先取時刻再抓
                # 會讓新回執必然晚於上限（2026-11-22 審計 A1）。窗口兩端都不放寬。
                checked_at = _utc_now()
                proof = verify_current_index_proof(html_bytes, receipt_bytes,
                    not_before_utc=preflight_started, not_after_utc=checked_at)
                proof.update(preflight_started_utc=_iso(preflight_started), checked_at_utc=_iso(checked_at))
                moving_reports = verify_current_reports_proof(moving_reports, preflight_root,
                    not_before_utc=preflight_started, not_after_utc=checked_at)
            else:
                proof = pin.get("coverage_index")
                if not isinstance(proof, dict):
                    raise ValueError("replay receipt lacks its pinned official index proof")
                index_sha = proof.get("index_sha256")
                receipt_sha = proof.get("receipt_sha256")
                if (not isinstance(index_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", index_sha)
                        or not isinstance(receipt_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", receipt_sha)):
                    raise ValueError("replay receipt has invalid official index SHAs")
                directory = data_config.cot_data_dir() / "preflight-index" / "indexes" / f"{index_sha}-{receipt_sha[:16]}"
                html_bytes, receipt_bytes = (directory / "index.htm").read_bytes(), (directory / "receipt.json").read_bytes()
                checked_at = _datetime(proof["checked_at_utc"])
                verified = verify_current_index_proof(html_bytes, receipt_bytes,
                    not_before_utc=proof["preflight_started_utc"], not_after_utc=checked_at)
                if any(verified.get(key) != proof.get(key) for key in
                       ("index_sha256", "receipt_sha256", "retrieved_at_utc", "report_dates")):
                    raise ValueError("replay official index proof differs from its archived bytes")
                proof = {**verified, "preflight_started_utc": proof["preflight_started_utc"],
                         "checked_at_utc": proof["checked_at_utc"]}
                moving_reports = pin.get("moving_reports_proof")
                moving_reports = verify_current_reports_proof(moving_reports, preflight_root,
                    not_before_utc=proof["preflight_started_utc"], not_after_utc=checked_at)
        except Exception as exc:
            raise SecondRoundError(f"COT 官方報期新鮮度預檢失敗；拒絕保留段預約：{exc}") from None
        proof["capture_ref"] = f"indexes/{proof['index_sha256']}-{proof['receipt_sha256'][:16]}"
        # Every dated report visible in the fresh official index must exist in the
        # pinned base+extension+live timeline; no calendar schedule is inferred.
        end = _iso(checked_at)
        cot_coverage = interval_coverage(cot_store, cot_binding["requirements"], start, end,
                                         coverage_index=proof, moving_reports=moving_reports)
        if cot_pin is not None and cot_coverage.get("live_manifest_sha256") != pin["live_manifest_sha256"]:
            raise SecondRoundError("COT 官方目錄證據與固定 live HEAD SHA 不一致")
        qualification["cot_coverage"] = cot_coverage
        qualification["cot_pin"] = {"base_manifest_sha256": cot_store.base_manifest_sha256,
            "extension_manifest_sha256": cot_store.extension_manifest_sha256,
            "live_manifest_sha256": cot_store.live_manifest_sha256,
            "composite_manifest_sha256": cot_store.composite_manifest_sha256,
            "screen_system_sha256": screen_system_sha,
            "coverage_index": cot_coverage.get("coverage_index"),
            "moving_reports_proof": cot_coverage.get("moving_reports_proof")}
    if preflight is not None:
        # Verify candidate identity and every environment-dependent check before reserving;
        # a failure here leaves the family's sole holdout untouched.
        preflight(qualification, settings)
    request_id = uuid.uuid4().hex
    reservation = ledger.reserve_holdout(symbol, family_id, qualification["version_id"], request_id,
                                         start, end, rules.as_dict())
    base_audit = {"reservation_id": reservation.reservation_id, "request_id": request_id,
                  "symbol": symbol, "family_id": family_id, "version_id": reservation.version_id,
                  "ruleset_id": reservation.ruleset_id, "rules_hash": reservation.rules_hash,
                  "start": reservation.start, "end_exclusive": reservation.end_exclusive,
                  "reserved_at": reservation.created_at, "qualification": qualification.get("shadow"),
                  "cohort_id": qualification.get("cohort_id"),
                  "first_round_floor_pips": qualification["first_round_floor_pips"]}
    cost_pin = qualification.get("holdout_cost")
    if isinstance(cost_pin, dict):
        # 新口徑只記在之後的第二輪事件上；之前的審計行沒有這三欄，讀作舊口徑（holdout_cost.LEGACY_MODEL_ID）。
        base_audit.update({k: cost_pin.get(k) for k in ("cost_model_id", "profile_sha256", "profile_cutoff_utc")})
    if cot_binding is not None:
        base_audit.update(cot_binding=cot_binding, cot_coverage=cot_coverage,
                          cot_pin=qualification.get("cot_pin"))
    try:
        _append_audit(audit_path, {"event": "reserved", **base_audit})
        provider_kwargs = {"settings": settings, "ledger_path": ledger_path}
        if cot_binding is not None:
            if holdout_provider is not _production_holdout_provider:
                raise SecondRoundError("COT 保留段不允許使用非正式 provider")
            provider_kwargs["cot_store"] = cot_store
        result = holdout_provider(qualification, reservation, **provider_kwargs)
        required = minimum_holdout_trades(rules.config, reservation.start, reservation.end_exclusive)
        n_trades = result.get("n_trades")
        expectancy = result.get("expectancy_pips")
        if result.get("balance_depletion"):
            raise SecondRoundError("保留段模擬餘額已耗盡")
        if isinstance(n_trades, bool) or not isinstance(n_trades, int) or n_trades < required:
            raise SecondRoundError(f"保留段成交不足：{n_trades!r} / {required}")
        if isinstance(expectancy, bool) or not isinstance(expectancy, (int, float)) or not math.isfinite(expectancy) or expectancy <= 0:
            raise SecondRoundError("保留段每筆期望必須為正")
        cot_evidence = result.get("cot_evidence")
        if cot_binding is not None:
            from ..data.cot_context import validate_cot_evidence
            if not validate_cot_evidence(cot_evidence, cot_binding, require_actions=True, require_live=True,
                    expected_live_manifest_sha256=cot_store.live_manifest_sha256,
                    expected_extension_manifest_sha256=cot_store.extension_manifest_sha256,
                    expected_composite_manifest_sha256=cot_store.composite_manifest_sha256):
                raise SecondRoundError("保留段結果沒有與預約前 COT pin 一致的驗證證據")
        durable = ledger.holdout_reservation(reservation.reservation_id)
        if durable is None or durable.get("status") != "consumed":
            raise SecondRoundError("回測守衛沒有消耗此次保留段收據")
        holdout_result = {"n_trades": n_trades, "minimum_trades": required,
                          "expectancy_pips": float(expectancy), "passed": True,
                          "cost_usd": result.get("cost_usd", {}), "net_pnl_usd": result.get("net_pnl_usd")}
        for key in ("gross_pips", "cost_pips", "net_pips"):
            if key in result:
                holdout_result[key] = result[key]
        if isinstance(result.get("bootstrap"), dict):
            # 第二輪下界證據（用戶 12-16）：只記錄，不參與上面的通過判定
            holdout_result["bootstrap"] = result["bootstrap"]
        if cot_store is not None:
            holdout_result.update(cot_evidence_sha256=cot_evidence["evidence_sha256"],
                cot_base_manifest_sha256=cot_store.base_manifest_sha256,
                cot_extension_manifest_sha256=cot_store.extension_manifest_sha256,
                cot_live_manifest_sha256=cot_store.live_manifest_sha256,
                cot_composite_manifest_sha256=cot_store.composite_manifest_sha256)
        report = {"event": "complete", **base_audit, "completed_at": _iso(_utc_now()),
                  "holdout": holdout_result}
        _append_audit(audit_path, report)
        return report
    except Exception as exc:
        released = False
        if _is_transient(exc):
            try:
                # Not yet consumed by the backtest guard ⟹ no holdout result exists; release it.
                released = ledger.release_holdout(reservation.reservation_id, f"{type(exc).__name__}: {exc}")
            except Exception:
                released = False
        if released:
            try:
                _append_audit(audit_path, {"event": "released_transient", **base_audit,
                                           "released_at": _iso(_utc_now()), "reason": str(exc)[:2000]})
            except Exception:
                pass  # the release itself is durable in the family ledger
            raise TransientSecondRoundError(
                f"第二輪暫時失敗，保留段未被讀取，預約已釋放並記入家族帳本，可重試：{exc}") from exc
        try:
            ledger.fail_holdout(reservation.reservation_id, str(exc))
            _append_audit(audit_path, {"event": "failed_closed", **base_audit,
                                       "failed_at": _iso(_utc_now()), "reason": str(exc)[:2000]})
        except Exception:
            # The reservation itself remains durable and unusable even if the secondary audit
            # append fails; never attempt another provider call as a recovery path.
            pass
        if isinstance(exc, SecondRoundError):
            raise
        raise SecondRoundError(f"第二輪失敗並已封閉家族：{exc}") from exc


def run_family(family_id: str, *, symbol: str) -> dict:
    """Production entry. It exposes no provider, metric, token, or holdout path arguments."""
    settings = data_config.settings()
    raw = settings.get("screen_v2") or {}
    if not isinstance(raw, dict):
        raise SecondRoundError("config/settings.yaml screen_v2 設定無效")
    rules = snapshot_for_submission()
    if not rules.enabled:
        raise SecondRoundError("screen_v2.enabled is false; second round is inactive")
    ledger_value, audit_value = raw.get("family_ledger"), raw.get("second_round_audit")
    if not isinstance(ledger_value, str) or not ledger_value.strip() or not isinstance(audit_value, str) or not audit_value.strip():
        raise SecondRoundError("screen_v2.family_ledger 與 second_round_audit 必須配置")
    ledger_path, audit_path = Path(ledger_value), Path(audit_value)
    if not ledger_path.is_absolute():
        ledger_path = data_config.ROOT / ledger_path
    if not audit_path.is_absolute():
        audit_path = data_config.ROOT / audit_path
    ledger_path, audit_path = ledger_path.resolve(), audit_path.resolve()
    ledger = LineageLedger(ledger_path)
    family = ledger.get_family(symbol, family_id)
    from .v2_correlation import cohort_lock
    with cohort_lock(symbol, family["classification"], cohort_dir=_cohort_dir(settings)):
        return _execute_family(family_id, symbol, settings=settings, rules=rules, ledger=ledger,
                               ledger_path=ledger_path, audit_path=audit_path,
                               qualification_provider=_production_qualification,
                               holdout_provider=_production_holdout_provider,
                               preflight=_production_preflight)
