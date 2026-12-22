"""核對一筆已保存的回測能否由現有的手動影子入口原樣接手。"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd

from ..backtest.compare_basis import LABELS, derive_comparison_basis
from ..data.resample import DAY_START_HOUR, NY
from ..screen.core import read_record
from ..shadow.runner import check_registrable, journal_for, journal_root, validate_source_digits
from ..strategies.loader import CODE_RE, StrategyLoadError, load_class
from ..stratgen.freeze import deps_sha256
from .api import App, _record_state


def _stored_warmup_days(params):
    days = params.get("warmup_days")
    if "warmup_days" in params and (type(days) is not int or days < 0):
        return None
    if "warmup_from" not in params:
        return days
    try:
        duration = pd.Timestamp(params["start"]) - pd.Timestamp(params["warmup_from"])
        if duration >= pd.Timedelta(0) and duration == pd.Timedelta(days=duration.days):
            return duration.days if days is None or days == duration.days else None
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def _execution_differences(params, cfg, symbol):
    from ..shadow.enroll import default_execution

    options = default_execution(cfg, symbol)
    cost, sizing = options["cost"], options["sizing"]
    target = {"initial_balance": options["initial_balance"], "sizing": sizing.mode,
              "cost_model": cost.mode, "slippage_pips": cost.slippage_pips,
              "commission_usd_per_lot": cost.commission_usd_per_lot, "trade_through_pips": cost.trade_through_pips,
              "spread_source": cost.mode, "spread_floor_enabled": cost.spread_floor_pips is not None,
              "spread_floor_pips": cost.spread_floor_pips, "day_boundary": f"{NY} {DAY_START_HOUR:02d}:00"}
    if sizing.mode == "risk":
        target["risk_pct"] = sizing.risk_pct
    else:
        target["lots"] = sizing.lots
    if cost.mode == "fixed":
        target["spread_pips"] = cost.spread_pips
    basis = derive_comparison_basis(params)

    def display(key, value):
        if value is None:
            return "未記錄"
        if isinstance(value, bool):
            return "啟用" if value else "停用"
        if key in ("sizing", "cost_model", "spread_source"):
            return {"fixed": "固定", "risk": "每筆風險", "data": "行情點差"}.get(value, str(value))
        return str(value)

    differences = []
    fields = basis["fields"]
    if "deps_sha256" in basis["missing"]:
        differences.append("回測缺少當時的成交引擎指紋，無法核對。")
    elif fields["deps_sha256"] != deps_sha256()["combined"]:
        differences.append("這筆回測使用的成交引擎與目前的版本不同。")
    for key, expected in target.items():
        if key in ("lots", "risk_pct") and fields["sizing"] != sizing.mode:
            continue
        if key in basis["missing"] or fields[key] != expected:
            if key == "spread_floor_pips" and not target["spread_floor_enabled"] and key in basis["missing"]:
                differences.append("回測的點差下限記錄不一致，無法核對。")
                continue
            original = None if key in basis["missing"] else fields[key]
            differences.append(f"{LABELS[key]}（回測 {display(key, original)}，影子 {display(key, expected)}）")
    days = _stored_warmup_days(params)
    if days != options["warmup_days"]:
        differences.append(f"暖機天數（回測 {display('warmup_days', days)}，影子 {options['warmup_days']}）")
    return differences


def _screen_note(record, version):
    if record.get("ruleset_id") == "two_round_v2":
        cohort = record.get("cohort") or record.get("correlation") or {}
        status = cohort.get("status")
        a4 = (record.get("gates") or {}).get("A4") or {}
        if status == "batch_cancelled":
            return f"v{version} 批次已取消，首輪統計已保留。"
        if status == "pending_cohort" or a4.get("status") == "pending_cohort":
            return f"v{version} 首輪統計已完成，正在等待同批候選裁定。"
        if status == "redundant":
            return f"v{version} 首輪統計已通過，同批裁定為冗餘。"
        stage = "第一輪篩選"
    else:
        stage = "正式篩選"
    outcome = {True: "已通過", False: "未通過"}.get(record.get("passed"), "尚無結論")
    return f"v{version} {stage}{outcome}。"


def preview(app: App, run_id: str, cfg: dict, *, symbols=None) -> dict:
    symbols = app.symbols if symbols is None else symbols
    params = app.load_json(app.run_dir(run_id) / "params.json")
    result = {"eligible": False, "reason": "", "strategy": None}
    if not isinstance(params, dict):
        return {**result, "reason": "回測參數記錄無法辨識。"}
    code = params.get("strategy_key")
    saved = params.get("strategy_freeze")
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        return {**result, "reason": "回測沒有記錄可核對的策略代號。"}
    result["strategy"] = code
    if (not isinstance(saved, dict) or saved.get("status") != "frozen"
            or type(saved.get("version")) is not int or saved["version"] < 1):
        return {**result, "reason": "這筆回測沒有可核對的凍結版本。"}
    digest = hashlib.sha256(run_id.encode()).hexdigest()[:12]
    name = f"run-{code[:20]}-v{saved['version']}-{digest}"
    journal = journal_for(journal_root(cfg), name)
    if journal.path.is_file():
        registered, _ = journal.info()
        if (registered.get("source_run"), registered.get("strategy"), registered.get("version")) == (
                run_id, code, saved["version"]):
            return {**result, "reason": "這筆回測已建立影子管道。", "existing_pipeline": name,
                    "version": saved["version"], "source": registered["source"]}
        return {**result, "reason": "管道代號已由其他影子管道使用。"}
    if not saved.get("code_sha256") or not saved.get("sheet_sha256"):
        return {**result, "reason": "回測缺少策略程式或規則單的指紋。"}
    from .api import saved_depletion
    directory = app.run_dir(run_id)
    summary = app.load_json(directory / "summary.json") if (directory / "summary.json").is_file() else {}
    if saved_depletion(app, directory, params, summary):
        return {**result, "reason": "這筆回測曾耗盡模擬餘額，無法直接加入影子。"}
    code_dir = Path(app.strategies_dir) / code
    if code_dir.is_symlink() or not code_dir.is_dir():
        return {**result, "reason": "策略庫目前找不到這支策略程式。"}
    try:
        frozen, current, symbol, tf = check_registrable(code_dir, symbols)
        version = current["version"]
        record = read_record(code_dir)
        if isinstance(record, dict) and _record_state(record, frozen) == "current":
            result["screen_note"] = _screen_note(record, version)
        if saved["version"] != version:
            return {**result, "reason": f"這筆回測用 v{saved['version']}，策略庫目前凍結的是 v{version}。"}
        if any(saved[k] != frozen[k] for k in ("code_sha256", "sheet_sha256")):
            return {**result, "reason": "這筆回測的策略程式或規則單指紋與目前凍結版本不同。"}
        if params.get("symbol") != symbol or params.get("timeframe") != tf:
            return {**result, "reason": f"目前凍結版本的品種和週期為 {symbol} {tf}，與這筆回測不同。"}
        actual = params.get("strategy_params")
        if not isinstance(actual, dict):
            return {**result, "reason": "回測沒有記錄完整的策略參數。"}
        factory = load_class(code_dir)
        defaults = dict(getattr(factory(), "params", {}) or {})
        # Boolean switches must not accidentally match numeric parameters such as 1.
        def same_value(key):
            if key not in actual or key not in defaults:
                return False
            return (actual[key] == defaults[key]
                    and isinstance(actual[key], bool) == isinstance(defaults[key], bool))
        changed = sorted(key for key in actual.keys() | defaults.keys() if not same_value(key))
        if changed:
            return {**result, "reason": "回測參數與凍結版預設不同（" + "、".join(changed) + "）。"}
        differences = _execution_differences(params, cfg, symbol)
        if differences:
            return {**result, "reason": "目前無法用原條件加入影子。", "differences": differences}
        default_digits = symbols[symbol].get("digits")
        recorded = "quote_digits" in params
        digits = params.get("quote_digits", default_digits)
        if type(digits) is not int or digits < 0:
            return {**result, "reason": "無法核對回測的報價精度。"}
        overrides = validate_source_digits(symbols, (cfg.get("shadow") or {}).get("source_digits"))
        precision = {"digits": digits, "recorded": recorded, "default_digits": default_digits,
                     "sources": {source: by_symbol[symbol] for source, by_symbol in overrides.items()
                                 if symbol in by_symbol}}
    except (KeyError, OSError, ValueError, NotImplementedError, StrategyLoadError) as exc:
        return {**result, "reason": str(exc)}
    source = (((cfg.get("shadow") or {}).get("auto_enroll") or {}).get("sources") or {}).get(symbol)
    return {**result, "eligible": True, "version": version, "symbol": symbol, "timeframe": tf,
            "name": name, "preferred_source": source, "deps_sha256": params["deps_sha256"], "quote_precision": precision}
