"""fx-next 原引擎工作端（在獨立 venv 的子程序裡跑；**不得** import 本機 ``fx``）。

PYTHONPATH 只含上游 ``<fx-next>/src``，所以這裡的 ``fx`` 是 fx-next 的套件。
流程照上游 ``fx_rules.cmd_run`` 的單進程路徑（同一組函數：expand_versions、_execute_run、write_trades…），
只是行情不經上游讀檔層，而是讀轉接層切好的 npz，並照上游 ``load_minutes`` 同一口徑過濾分鐘範圍。

用法：python fx_next_backend_worker.py <task.json>
task 欄位：rule_path, version, symbol, tier, start, end, load_start, m1_path, end_policy,
          out_path（結果 JSON），write_dir（可選：另寫上游格式 trades.csv 等），anchor_m1_path（可選）。
輸出 JSON：{"ok": true, "runs": [...], ...}；失敗時 {"ok": false, "error": "...", "code": "..."} 並以非零退出。
所有 Decimal 一律轉字串（保精度）。
"""
import json
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date,)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "item") and callable(value.item):   # numpy 純量
        try:
            return _jsonable(value.item())
        except Exception:
            pass
    if isinstance(value, float) and value != value:
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _load_npz(path, lo, hi):
    import numpy as np

    from fx.core.engine import fx_features

    data = np.load(path)
    t = data["t_minutes"].astype("int64")
    mask = (t >= lo) & (t < hi)
    prices = {name: data[name][mask] for name in fx_features.PRICE_FIELDS}
    return t[mask], prices


def _day_min(day):
    import pandas as pd

    return int(pd.Timestamp(day, tz="UTC").value // 60_000_000_000)


def _trade_dict(trade, row):
    from fx.core.engine.fx_features import min_to_iso

    exits = [{"time": min_to_iso(e.time_min), "price": e.price, "fraction": e.fraction, "reason": e.reason,
              "detail": getattr(e, "detail", ""), "topup_pips": e.topup_pips, "slip_pips": e.slip_pips}
             for e in trade.exits]
    regime = getattr(trade, "regime", None)
    return _jsonable({
        "family": trade.family, "version": trade.version, "symbol": trade.symbol,
        "trading_day": trade.trading_day, "side": trade.side, "entry_time": min_to_iso(trade.entry_min),
        "entry_price": trade.entry_price, "initial_stop": trade.initial_stop, "one_r": trade.one_r,
        "exits": exits, "spread_pips": trade.spread_pips, "slippage_pips": trade.slippage_pips,
        "swap_usd": trade.swap_usd, "swap_pips": trade.swap_pips, "r": trade.r, "tier": trade.tier,
        "regime": None if regime is None else {k: getattr(regime, k, "") for k in ("trend", "volatility", "bias")},
        "path": getattr(trade, "path", None), "seq": getattr(trade, "seq", 1),
        "concurrency": getattr(trade, "concurrency", 1),
        "pyramid_legs": getattr(trade, "pyramid_legs", None),
        "row": [str(x) for x in row],
    })


def run(task):
    import numpy as np  # noqa: F401  （確認 venv 套件）

    from fx.core.engine import _paths, component_gate, fx_engine, fx_rules, fx_spec
    from fx.core.engine.fx_features import DATA_START, MinuteBars, ny_rollover_ts, ts_to_min

    try:
        from fx.core.engine import fx_regime
        fx_engine.set_default_regime(fx_regime.load_config())
    except Exception:
        pass
    end_policy = task.get("end_policy") or "legacy"
    fx_engine.set_end_policy(end_policy)
    start, end = date.fromisoformat(task["start"]), date.fromisoformat(task["end"])
    warm_start = date.fromisoformat(task["load_start"])
    if warm_start < DATA_START:
        warm_start = DATA_START
    rules_path = Path(task["rule_path"]).resolve()
    rule = fx_spec.load_rules_file(rules_path)
    rules_sha = fx_spec.rules_sha256(rules_path)
    if rule["status"] != fx_spec.STATUS_FROZEN:
        raise fx_spec.RuleError(f"規則檔 status 為 {rule['status']!r}；只有 frozen 可以正式運行")
    has_concept = any(isinstance(s, dict) and s.get("type") == "concept"
                      for s in (rule.get("features") or {}).values())
    catalog = fx_spec.concept_catalog(None) if has_concept else None
    expanded = fx_spec.expand_versions(rule, report={}, catalog=catalog)
    selected = fx_rules._select_versions(expanded, task.get("version") or "all")
    symbol = task["symbol"]
    tiers = fx_engine.parse_tiers(task.get("tier") or "normal")
    instruments = _paths.instruments_file()
    supplement = str(_paths.supplement_file())
    profiles = fx_rules.load_profiles(instruments)
    if symbol not in profiles:
        raise fx_engine.BacktestError(f"fx-next 品種檔沒有 {symbol}")
    broker_stops = fx_rules.load_broker_stops(instruments)

    from fx.core.regime import component_ref
    needs_anchor = any(component_ref.rule_refs(vr) for _n, vr in selected) and warm_start > component_gate.ANCHOR_DATE
    if needs_anchor and not task.get("anchor_m1_path"):
        return {"ok": False, "code": "NEEDS_ANCHOR", "error": "NEEDS_ANCHOR：規則引用組件，需由 2015-01-01 起的錨點行情"}

    # 與上游 load_minutes 同一口徑的分鐘範圍
    lo = _day_min(warm_start)
    if end_policy == "strict":
        hi = ts_to_min(ny_rollover_ts(end))
    else:
        hi = _day_min(end + timedelta(days=1)) + 1440
    t, prices = _load_npz(task["m1_path"], lo, hi)
    if t.size == 0:
        raise fx_engine.DataQualityError(f"{symbol} 在所請範圍沒有可用資料")
    bars = MinuteBars.from_arrays(t, prices)
    if fx_engine.load_conversions(supplement).get(symbol.upper()) is not None:
        raise fx_engine.BacktestError(f"{symbol} 需要換算腿行情（交叉盤），第二後端暫未支援")

    old_anchor = None
    if task.get("anchor_m1_path"):
        def _anchor_read(sym, chunk_start, chunk_end):
            if sym != symbol:
                return None
            a_lo, a_hi = _day_min(chunk_start), ts_to_min(ny_rollover_ts(chunk_end))
            at, ap = _load_npz(task["anchor_m1_path"], a_lo, a_hi)
            return MinuteBars.from_arrays(at, ap) if at.size else None
        old_anchor = component_gate.set_anchor_source(_anchor_read)

    write_dir = Path(task["write_dir"]) if task.get("write_dir") else None
    runs = []
    try:
        for tier in tiers:
            for version, version_rule in selected:
                result = fx_rules._execute_run(
                    symbol=symbol, tier=tier, version=version, version_rule=version_rule, bars=bars,
                    profiles=profiles, start=start, end=end, load_start=warm_start,
                    concepts_path=None, broker_stops=broker_stops.get(symbol), conversion_bars=None,
                    supplement_path=supplement)
                components = bool(component_ref.rule_refs(version_rule))
                trades = result["trades"]
                rows = [fx_rules.trade_row(tr) for tr in trades]
                columns = list(fx_engine.TRADE_COLUMNS) + (["組件狀態"] if components else [])
                if write_dir is not None:
                    run_dir = write_dir / symbol / tier / _paths.version_dir(version)
                    run_dir.mkdir(parents=True, exist_ok=True)
                    fx_rules.write_trades(run_dir / "trades.csv", trades, components=components)
                    fx_rules.write_skipped(run_dir / "skipped_entries.csv", result["skipped_entries"])
                    if version_rule["entry"]["type"] == "bar_stop_order":
                        fx_rules.write_orders(run_dir / "orders.csv", result["orders"])
                    if (version_rule.get("position") or {}).get("pyramid") is not None:
                        fx_rules.write_pyramid_legs(run_dir / "pyramid_legs.csv", trades)
                runs.append(_jsonable({
                    "symbol": symbol, "tier": tier, "version": version, "family": version_rule.get("family"),
                    "columns": columns,
                    "trades": [_trade_dict(tr, row) for tr, row in zip(trades, rows)],
                    "orders": result["orders"], "skipped_entries": result["skipped_entries"],
                    "diagnostics": result["diagnostics"], "stats": result["stats"],
                    "minutes_scanned": result["minutes_scanned"], "engine_gap": result.get("engine_gap"),
                    "expr_errors": result.get("expr_errors"), "duration_s": round(result["duration"], 3),
                }))
    finally:
        if task.get("anchor_m1_path"):
            component_gate.set_anchor_source(old_anchor)
    code_sha, _modules = fx_rules.module_sha256()
    try:
        from importlib import metadata
        packages = {name: metadata.version(name) for name in ("numpy", "pandas", "pyarrow", "PyYAML")}
    except Exception:
        packages = {}
    return {"ok": True, "family": rule.get("family"), "rules_sha256": rules_sha,
            "versions": [name for name, _ in selected], "tiers": tiers, "end_policy": end_policy,
            "minutes_loaded": int(t.size), "engine_code_sha256": code_sha,
            "python": sys.version.split()[0], "packages": packages, "runs": runs}


def main(argv):
    if len(argv) != 2:
        print("用法：fx_next_backend_worker.py <task.json>", file=sys.stderr)
        return 2
    task = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    out = Path(task["out_path"])
    try:
        import fx  # noqa: F401
        if not Path(fx.__file__).resolve().parent.joinpath("core", "engine", "fx_engine.py").is_file():
            raise RuntimeError("PYTHONPATH 上的 fx 不是 fx-next 套件")
        payload = run(task)
    except Exception as exc:  # 清楚回報：錯誤類別＋訊息寫進結果檔，traceback 寫 stderr
        traceback.print_exc()
        payload = {"ok": False, "code": type(exc).__name__, "error": f"{type(exc).__name__}: {exc}"}
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0 if payload.get("ok") else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
