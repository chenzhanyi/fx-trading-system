"""Read-only chart data for recorded screening runs.

Only baseline development (class A, rules revision 1) or tuning (class A from
revision 2, class B and legacy) intervals are eligible. Replay is refused unless the original submitted snapshot, frozen
strategy, current system fingerprint, and recorded interval all agree.
"""
from __future__ import annotations

import json
import hashlib
import math
import threading
import time
from dataclasses import replace
from pathlib import Path

import pandas as pd

MAX_END = pd.Timestamp("2024-01-01T00:00:00Z")
UNAVAILABLE_WARNING = "無法確認凍結版本與實際計算完全一致，圖表不可用。"
USED_RANGE_WARNING = "僅顯示已使用的開發／調參區間；不含保留段。"
REPLAY_WARNING = "未保存逐筆結果；依相同凍結與設定重新計算。"
_CACHE_INDEX: dict[str, tuple[float, dict[str, tuple[Path, ...]]]] = {}
_CACHE_INDEX_LOCK = threading.Lock()


class ChartUnavailable(Exception):
    pass


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _iso(value) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _unavailable(code: str, reason: str) -> dict:
    return {"code": code, "classification": None, "available": False, "source": None, "period": None,
            "trades": [], "equity": [], "drawdown": [], "monthly": [], "yearly": [],
            "summary": None, "gates": [], "warnings": [UNAVAILABLE_WARNING], "reason": reason}


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None


def _submitted_snapshot(code: str, record: dict) -> dict:
    from ..data import config
    from .core import validate_submission_snapshot

    wanted = record.get("submission_snapshot_sha256")
    if not isinstance(wanted, str) or len(wanted) != 64:
        raise ChartUnavailable("缺少原始派工設定快照")
    root = config.ROOT / ".cache" / "screen-job-snapshots"
    if not root.is_dir():
        raise ChartUnavailable("找不到原始派工設定快照")
    for path in root.glob("*.json"):
        snapshot = _read_json(path)
        if not isinstance(snapshot, dict) or snapshot.get("snapshot_sha256") != wanted:
            continue
        try:
            validate_submission_snapshot(snapshot)
        except (TypeError, ValueError, RuntimeError):
            continue
        return snapshot
    raise ChartUnavailable("原始派工設定快照指紋無法核對")


def _same_range(record, segment, pair) -> bool:
    ranges = record.get("ranges")
    value = ranges.get(segment) if isinstance(ranges, dict) else None
    return (isinstance(value, (list, tuple)) and len(value) == 2 and
            _utc(value[0]) == pair[0] and _utc(value[1]) == pair[1])


def _choose_period(record: dict, snapshot: dict) -> tuple[str, str, tuple[pd.Timestamp, pd.Timestamp], dict]:
    from .v2_rules import canonical_hash

    rules = snapshot["rules"]
    mode = rules["mode"]
    if mode == "v2":
        kind = (record.get("lineage") or {}).get("classification")
        intervals = rules["config"].get("intervals", {})
        from .v2_rules import a_first_batch_window
        a_key = a_first_batch_window(rules["config"]) if kind == "A" else None
        key = a_key if kind == "A" else "b_tune" if kind == "B" else None
        if not key or key not in intervals or key not in ("development", "b_tune"):
            raise ChartUnavailable("A/B 類別或凍結區間無效")
        value = intervals[key]
        start, end = _utc(value.get("start")), _utc(value.get("end_exclusive"))
        period_id, label, record_key = (("development", "開發段", "development") if key == "development"
                                        else ("tune", "調參段", "tune"))
        config = snapshot["legacy"]["config"]
    else:
        period_id, label, record_key = "tune", "調參段", "tune"
        segments = snapshot["legacy"]["segments"]
        pair = segments.get("tune") if isinstance(segments, dict) else None
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ChartUnavailable("缺少凍結調參區間")
        start, end = _utc(pair[0]), _utc(pair[1])
        config = snapshot["legacy"]["config"]
    if not start < end or end > MAX_END or start >= MAX_END:
        raise ChartUnavailable("區間不在可顯示範圍")
    if not _same_range(record, record_key, (start, end)):
        raise ChartUnavailable("篩選記錄區間與派工快照不一致")
    # The submission hash is checked against the full persisted snapshot, while
    # this response intentionally exposes only the selected allowed interval.
    return period_id, label, (start, end), config


def _gate_reason(gate: dict) -> str:
    status = gate.get("status", "unknown")
    return {"pass": "通過", "fail": "未通過", "not_reached": "前一門未通過，未執行",
            "unchecked": "未執行", "pending_cohort": "等待同批隊列判定",
            "not_applicable": "不適用"}.get(status, str(status))


def _gate_projection(record: dict, period: dict, kind: str | None) -> list[dict]:
    rows = record.get("gates")
    if not isinstance(rows, dict):
        return []
    allowed = ("A1", "A2", "A3", "A4") if kind == "A" else ("1", "2", "3", "4")
    out = []
    for gid in allowed:
        g = rows.get(gid)
        if not isinstance(g, dict):
            continue
        _validate_gate_tree(g)
        out.append({"id": gid, "status": g.get("status", "unchecked"), "period": dict(period),
                    "metrics": g, "reason": str(g.get("reason") or _gate_reason(g))})
    return out


RISK_SIM_FRACTION = 0.01   # 示意曲線：每筆按當時權益的 1% 承擔止損風險（與篩選口徑無關）


def _risk_multiple(t: dict, pip_size: float | None) -> float | None:
    """每筆的 R 倍數＝點數盈虧 ÷ 進場到初始止損的點數；缺欄位或止損距離為零 ⟹ None。"""
    try:
        risk = abs(float(t["entry_price"]) - float(t["initial_stop"])) / float(pip_size)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return float(t["pnl_pips"]) / risk if risk > 0 else None


def _aggregate(trades: list[dict], initial: float, period: dict, pip_size: float | None = None) -> dict:
    start, end = _utc(period["start"]), _utc(period["end_exclusive"])
    rows = sorted(trades, key=lambda t: (_utc(t["exit_time"]), _utc(t["entry_time"])))
    equity = peak = float(initial)
    max_dd = max_dd_pct = 0.0
    # 主圖口徑：累計點數（與篩選評分一致，控制台計劃 P0-1）
    cum_pips = peak_pips = max_dd_pips = 0.0
    multiples = [_risk_multiple(t, pip_size) for t in rows]
    risk_ok = bool(rows) and all(m is not None for m in multiples)
    sim = float(initial)
    by_month, by_year, grouped = {}, {}, {}
    clean_trades = []
    for t, multiple in zip(rows, multiples):
        pnl = float(t["pnl_usd"])
        pips = float(t["pnl_pips"])
        cum_pips += pips
        peak_pips = max(peak_pips, cum_pips)
        max_dd_pips = max(max_dd_pips, peak_pips - cum_pips)
        if risk_ok:
            sim *= 1.0 + RISK_SIM_FRACTION * multiple
        equity += pnl
        peak = max(peak, equity)
        dd = peak - equity
        dd_pct = dd / peak if peak else 0.0
        max_dd, max_dd_pct = max(max_dd, dd), max(max_dd_pct, dd_pct)
        exit_at = _utc(t["exit_time"])
        display_exit = end - pd.Timedelta(nanoseconds=1) if exit_at == end and t.get("exit_reason") == "end_of_data" else exit_at
        if not start <= display_exit < end:
            raise ChartUnavailable("成交時間不在核准區間內")
        second = int(display_exit.value // 10**9)
        slot = grouped.setdefault(second, {"equity_usd": equity, "drawdown_usd": 0.0, "drawdown_pct": 0.0,
                                           "cum_pips": cum_pips, "drawdown_pips": 0.0, "sim_equity": sim})
        slot["equity_usd"] = equity
        slot["cum_pips"] = cum_pips
        slot["sim_equity"] = sim
        slot["drawdown_pips"] = max(slot["drawdown_pips"], peak_pips - cum_pips)
        slot["drawdown_usd"] = max(slot["drawdown_usd"], dd)
        slot["drawdown_pct"] = max(slot["drawdown_pct"], dd_pct)
        for key, table in ((display_exit.strftime("%Y-%m"), by_month), (display_exit.strftime("%Y"), by_year)):
            acc = table.setdefault(key, {"period": key, "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0})
            acc["pnl_usd"] += pnl
            acc["pnl_pips"] += pips
            acc["trades"] += 1
        clean_trades.append({"entry_time": _iso(t["entry_time"]), "exit_time": _iso(display_exit),
                             "direction": t["direction"], "lots": float(t["lots"]),
                             "pnl_pips": float(t["pnl_pips"]), "pnl_usd": pnl,
                             "n_partials": int(t.get("n_partials", 0)),
                             "exit_reason": str(t.get("exit_reason", ""))})
    # Emit every calendar bucket touched by the authorized half-open period,
    # including zero-trade buckets, so the tables show complete coverage.
    month_cursor = start.tz_localize(None).to_period("M").start_time
    last_included = (end - pd.Timedelta(nanoseconds=1)).tz_localize(None)
    last_month = last_included.to_period("M")
    while month_cursor.to_period("M") <= last_month:
        key = month_cursor.strftime("%Y-%m")
        by_month.setdefault(key, {"period": key, "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0})
        month_cursor = (month_cursor.to_period("M") + 1).start_time
    year_cursor = int(start.year)
    last_year = int(last_included.year)
    for year in range(year_cursor, last_year + 1):
        key = str(year)
        by_year.setdefault(key, {"period": key, "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0})
    start_second = int(start.value // 10**9)
    start_stamp = pd.Timestamp(start_second, unit="s", tz="UTC").isoformat().replace("+00:00", "Z")
    points = [{"time": start_stamp, "equity_usd": float(initial)}]
    ddpoints = [{"time": start_stamp, "drawdown_usd": 0.0, "drawdown_pct": 0.0}]
    pip_points = [{"time": start_stamp, "cum_pips": 0.0, "drawdown_pips": 0.0}]
    sim_points = [{"time": start_stamp, "equity": float(initial)}]
    for second, slot in sorted(grouped.items()):
        if second <= start_second:
            # A close at the opening second shares the opening anchor timestamp.
            points[0]["equity_usd"] = slot["equity_usd"]
            ddpoints[0] = {"time": start_stamp, "drawdown_usd": slot["drawdown_usd"],
                           "drawdown_pct": slot["drawdown_pct"]}
            pip_points[0] = {"time": start_stamp, "cum_pips": slot["cum_pips"], "drawdown_pips": slot["drawdown_pips"]}
            sim_points[0] = {"time": start_stamp, "equity": slot["sim_equity"]}
            continue
        stamp = pd.Timestamp(second, unit="s", tz="UTC").isoformat().replace("+00:00", "Z")
        points.append({"time": stamp, "equity_usd": slot["equity_usd"]})
        ddpoints.append({"time": stamp, "drawdown_usd": slot["drawdown_usd"],
                         "drawdown_pct": slot["drawdown_pct"]})
        pip_points.append({"time": stamp, "cum_pips": slot["cum_pips"], "drawdown_pips": slot["drawdown_pips"]})
        sim_points.append({"time": stamp, "equity": slot["sim_equity"]})
    sim_peak, sim_dd = float(initial), 0.0
    for point in sim_points:
        sim_peak = max(sim_peak, point["equity"])
        sim_dd = max(sim_dd, (sim_peak - point["equity"]) / sim_peak if sim_peak else 0.0)
    return {"trades": clean_trades, "equity": points, "drawdown": ddpoints, "pips": pip_points,
            "risk_sim": ({"fraction": RISK_SIM_FRACTION, "points": sim_points, "final": sim,
                          "max_drawdown_pct": sim_dd} if risk_ok else
                         {"fraction": RISK_SIM_FRACTION, "points": [], "unavailable_reason":
                          "篩選結果只保存精簡逐筆（不含進場價與初始止損），暫時無法換算每筆風險" if rows else "沒有成交"}),
            "monthly": [by_month[k] for k in sorted(by_month)],
            "yearly": [by_year[k] for k in sorted(by_year)],
            "summary": {"initial_balance": float(initial), "final_balance": equity,
                        "total_pnl_usd": equity - float(initial), "max_drawdown_usd": max_dd,
                        "max_drawdown_pct": max_dd_pct, "n_trades": len(clean_trades),
                        "total_pips": cum_pips, "max_drawdown_pips": max_dd_pips,
                        "expectancy_pips": (cum_pips / len(clean_trades)) if clean_trades else None}}


def _record_period(record: dict) -> tuple[str, str, tuple[pd.Timestamp, pd.Timestamp], str]:
    lineage = record.get("lineage") or {}
    kind = lineage.get("classification")
    ruleset = record.get("ruleset_id")
    if ruleset == "two_round_v2":
        ranges = record.get("ranges")
        if kind == "A" and isinstance(ranges, dict) and "development" in ranges:
            key, period_id, label = "development", "development", "開發段"
        elif kind == "A":
            # Revision 2: A1-A4 were judged on the tuning segment only.
            key, period_id, label = "tune", "tune", "調參段"
        elif kind == "B":
            key, period_id, label = "tune", "tune", "調參段"
        else:
            raise ChartUnavailable("A/B 類別無效")
    else:
        key, period_id, label = "tune", "tune", "調參段"
    ranges = record.get("ranges")
    pair = ranges.get(key) if isinstance(ranges, dict) else None
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise ChartUnavailable("缺少已記錄的開發／調參區間")
    start, end = _utc(pair[0]), _utc(pair[1])
    if not start < end or start >= MAX_END or end > MAX_END:
        raise ChartUnavailable("區間不在可顯示範圍")
    return period_id, label, (start, end), kind if kind in ("A", "B") else "legacy"




def _check_trade_interval(trades: list[dict], start: pd.Timestamp, end: pd.Timestamp) -> None:
    """Validate every compact trade before any statistics or plot aggregation."""
    if not isinstance(trades, list):
        raise ChartUnavailable("逐筆結果不是清單")
    for trade in trades:
        try:
            entry, exit_at = _utc(trade["entry_time"]), _utc(trade["exit_time"])
        except (KeyError, TypeError, ValueError):
            raise ChartUnavailable("逐筆結果時間格式錯誤") from None
        end_close = exit_at == end and trade.get("exit_reason") == "end_of_data"
        if entry < start or entry >= end or exit_at > end or (exit_at == end and not end_close) or exit_at > MAX_END:
            raise ChartUnavailable("逐筆結果超出核准區間，拒絕計算")


def _metrics_match(record: dict, result: dict, symbol_spec: dict, lots: float) -> bool:
    from ..screen import core

    lineage = record.get("lineage") or {}
    gate_id = "A1" if lineage.get("classification") == "A" else "1"
    gate = (record.get("gates") or {}).get(gate_id) or {}
    round1 = record.get("round1") or {}
    expected = dict(gate)
    if "sample_size" in round1:
        expected.setdefault("n_trades", round1["sample_size"])
    if "expectancy_pips" in round1:
        expected.setdefault("expectancy_pips", round1["expectancy_pips"])
    actual = core.metrics(result, symbol_spec, lots)
    for key in ("n_trades", "expectancy_pips", "total_pips", "expectancy_pips_unweighted",
                "win_rate", "n_scaled", "n_partial"):
        if key not in expected or expected[key] is None:
            continue
        left, right = expected[key], actual.get(key)
        if isinstance(left, (int, float)) and not isinstance(left, bool):
            if right is None or not math.isclose(float(left), float(right), rel_tol=1e-10, abs_tol=1e-8):
                return False
        elif left != right:
            return False
    series = record.get("correlation_series")
    daily = series.get("daily") if isinstance(series, dict) else None
    if isinstance(daily, dict):
        per_pip = float(symbol_spec["pip_size"]) * float(symbol_spec["contract_size"]) * float(lots)
        a, b = _utc(series["start"]), _utc(series["end_exclusive"])
        computed: dict[str, float] = {}
        for trade in result["trades"]:
            exit_at = _utc(trade["exit_time"])
            if exit_at == b and trade.get("exit_reason") == "end_of_data":
                exit_at -= pd.Timedelta(nanoseconds=1)
            if a <= exit_at < b and exit_at.day_of_week < 5:
                day = exit_at.normalize().isoformat()
                computed[day] = computed.get(day, 0.0) + float(trade["pnl_usd"]) / per_pip
        # Normalize the stored series once. It includes every weekday, including
        # net-zero days where multiple fills offset; only nonzero days decide the
        # compact comparison. This avoids scanning the full series once per trade.
        recorded: dict[str, float] = {}
        try:
            for raw_day, value in daily.items():
                day_time = _utc(raw_day).normalize()
                amount = float(value)
                if not math.isfinite(amount):
                    return False
                if day_time.day_of_week < 5:
                    day = day_time.isoformat()
                    if day in recorded and not math.isclose(recorded[day], amount,
                                                            rel_tol=1e-10, abs_tol=1e-8):
                        return False
                    recorded[day] = amount
        except (TypeError, ValueError, OverflowError):
            return False
        recorded_nonzero = {day: value for day, value in recorded.items() if abs(value) > 1e-10}
        computed_nonzero = {day: value for day, value in computed.items() if abs(value) > 1e-10}
        if set(computed_nonzero) != set(recorded_nonzero):
            return False
        for day, value in computed_nonzero.items():
            if not math.isclose(value, recorded_nonzero[day], rel_tol=1e-10, abs_tol=1e-8):
                return False
    return True



def _cache_header(path: Path) -> dict | None:
    """Read only the leading RunSpec header; never deserialize candidate trades yet."""
    try:
        with path.open("rb") as stream:
            data = b""
            decoder = json.JSONDecoder()
            while len(data) <= 65536:
                chunk = stream.read(2048)
                data += chunk
                prefix = data.decode("utf-8", errors="ignore")
                marker = prefix.find('"spec"')
                colon = prefix.find(":", marker + 6) if marker >= 0 else -1
                if colon >= 0:
                    value_start = colon + 1
                    while value_start < len(prefix) and prefix[value_start].isspace():
                        value_start += 1
                    try:
                        obj, _ = decoder.raw_decode(prefix, value_start)
                        return {"spec": obj} if isinstance(obj, dict) else None
                    except json.JSONDecodeError:
                        if not chunk:
                            return None
                if not chunk:
                    return None
        return None
    except (OSError, ValueError, UnicodeError):
        return None


def _cache_paths_by_code(root: Path, code: str, *, force_refresh: bool = False) -> tuple[Path, ...]:
    """Index compact RunSpec headers once per minute; results are loaded only for this code."""
    key = str(root.resolve())
    now = time.monotonic()
    with _CACHE_INDEX_LOCK:
        cached = _CACHE_INDEX.get(key)
        if cached and now - cached[0] < 60.0 and not force_refresh:
            return cached[1].get(code, ())
        index: dict[str, list[Path]] = {}
        if root.is_dir():
            for path in root.rglob("*.json"):
                if "locks" in path.parts:
                    continue
                header = _cache_header(path)
                spec = header.get("spec") if isinstance(header, dict) else None
                if not isinstance(spec, dict):
                    continue
                item_code = spec.get("code")
                code_dir = Path(str(spec.get("code_dir") or "")).name
                try:
                    start, end = _utc(spec["start"]), _utc(spec["end"])
                    warmup = int(spec.get("warmup_days", 0))
                    in_allowed_window = (start < end <= MAX_END and start < MAX_END and warmup >= 0 and
                                         (start - pd.Timedelta(days=warmup)).year < 2024)
                except (KeyError, TypeError, ValueError):
                    in_allowed_window = False
                if isinstance(item_code, str) and code_dir == item_code and in_allowed_window:
                    index.setdefault(item_code, []).append(path)
        frozen = {key: tuple(paths) for key, paths in index.items()}
        _CACHE_INDEX[key] = (now, frozen)
        return frozen.get(code, ())


def _validate_gate_tree(value, path="gate") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            lowered = str(key).lower()
            if any(token in lowered for token in ("holdout", "validate", "validation")):
                raise ChartUnavailable("門檻資料含非顯示區間欄位")
            if lowered == "year" and isinstance(child, (int, float)) and child >= 2024:
                raise ChartUnavailable("門檻統計含 2024 年起資料")
            _validate_gate_tree(child, f"{path}.{key}")
    elif isinstance(value, list):
        for child in value:
            _validate_gate_tree(child, path)


def _find_cached_trades(app, code: str, record: dict, target, period, *, _refreshed: bool = False) -> tuple[dict, float] | None:
    """Find an exact baseline RunSpec cache entry and validate its stored metrics."""
    from ..data import config as data_config
    from ..screen import core

    root = Path(getattr(app, "screen_cache_dir", data_config.ROOT / ".cache" / "screen"))
    if not root.is_dir():
        return None
    start, end = period
    expected = (record.get("system_sha256") or {}).get("combined")
    round1 = record.get("round1") or {}
    gate_id = "A1" if (record.get("lineage") or {}).get("classification") == "A" else "1"
    baseline = (record.get("gates") or {}).get(gate_id) or {}
    expected_n = baseline.get("n_trades", round1.get("sample_size"))
    expected_exp = baseline.get("expectancy_pips", round1.get("expectancy_pips"))
    sym_spec = round1.get("symbol_spec") or app.symbols.get(record.get("symbol"))
    if not isinstance(sym_spec, dict) or expected_n is None:
        return None
    for path in _cache_paths_by_code(root, code):
        body = _read_json(path)
        if not isinstance(body, dict):
            continue
        spec, result = body.get("spec"), body.get("result")
        if not isinstance(spec, dict) or not isinstance(result, dict) or not isinstance(result.get("trades"), list):
            continue
        try:
            warm_days = int(spec.get("warmup_days", 0))
            if warm_days < 0 or (_utc(spec.get("start")) - pd.Timedelta(days=warm_days)).year >= 2024:
                continue
        except (TypeError, ValueError):
            continue
        if (spec.get("code") != code or spec.get("sheet_sha256") != record.get("sheet_sha256") or
                spec.get("code_sha256") != record.get("code_sha256") or spec.get("symbol") != target.symbol or
                spec.get("timeframe") != target.timeframe or spec.get("params") != target.defaults or
                spec.get("cost_mode") != "data" or spec.get("spread_pips") is not None or
                float(spec.get("slippage_pips", -1)) != 0.0 or _utc(spec.get("start")) != start or
                _utc(spec.get("end")) != end):
            continue
        if expected and spec.get("system_combined") and spec["system_combined"] != expected:
            continue
        _check_trade_interval(result["trades"], start, end)
        try:
            if Path(spec.get("data_dir", "")).resolve() != Path(app.data_dir).resolve():
                continue
            lots = float(spec["lots"])
            initial = float(spec["initial_balance"])
            recorded_lots = (record.get("round1") or {}).get("expectancy_lots")
            if recorded_lots is None:
                recorded_lots = (record.get("config") or {}).get("lots")
            if recorded_lots is not None and not math.isclose(lots, float(recorded_lots), rel_tol=0, abs_tol=1e-12):
                continue
            result_metrics = core.metrics(result, sym_spec, lots)
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if int(result_metrics["n_trades"]) != int(expected_n):
            continue
        if not _metrics_match(record, result, sym_spec, lots):
            continue
        if result_metrics["n_trades"] != len(result["trades"]):
            continue
        return result, initial
    if not _refreshed:
        # A newly written cache can appear while this process retains a recent
        # negative index (or an older list for the same code). Refresh headers
        # once on an exact-match miss before considering an expensive replay.
        _cache_paths_by_code(root, code, force_refresh=True)
        return _find_cached_trades(app, code, record, target, period, _refreshed=True)
    return None


def _find_archived_trades(app, code: str, record: dict, target, period: dict,
                          freeze_path: Path, record_path: Path,
                          current_system_sha256: str) -> tuple[dict, list[dict], float, float] | None:
    """Load a compact archive only when both pins and every original M1 SHA match."""
    from ..data import config as data_config
    from .chart_compat import PINNED_MANIFEST_SHA256, SCHEMA as COMPAT_SCHEMA, manifest_sha256
    from .chart_trade_archive import (
        PINNED_ARCHIVE_MANIFEST_SHA256, PINNED_COMPATIBILITY_MANIFEST_SHA256,
        load_archived_entry, pinned_archive_root,
    )

    if (PINNED_MANIFEST_SHA256 != PINNED_COMPATIBILITY_MANIFEST_SHA256
            or not isinstance(PINNED_ARCHIVE_MANIFEST_SHA256, str)
            or len(PINNED_ARCHIVE_MANIFEST_SHA256) != 64):
        return None
    compatibility_path = Path(getattr(
        app, "chart_compat_path", data_config.CONFIG_DIR / "screen-chart-compatibility.json"))
    if compatibility_path.is_symlink() or not compatibility_path.is_file():
        return None
    manifest = _read_json(compatibility_path)
    if (not isinstance(manifest, dict) or manifest.get("schema") != COMPAT_SCHEMA
            or manifest.get("manifest_sha256") != manifest_sha256(manifest)
            or manifest.get("manifest_sha256") != PINNED_MANIFEST_SHA256
            or not isinstance(manifest.get("entries"), list)):
        return None

    try:
        freeze_sha = hashlib.sha256(Path(freeze_path).read_bytes()).hexdigest()
        record_sha = hashlib.sha256(Path(record_path).read_bytes()).hexdigest()
        old_system = (record.get("system_sha256") or {}).get("combined")
        expected_period = {"id": period["id"], "start": period["start"],
                           "end_exclusive": period["end_exclusive"]}
        start, end = _utc(period["start"]), _utc(period["end_exclusive"])
        if not start < end <= MAX_END or start >= MAX_END:
            return None
    except (OSError, KeyError, TypeError, ValueError):
        return None

    candidates = [entry for entry in manifest["entries"] if isinstance(entry, dict)
                  and entry.get("code") == code
                  and entry.get("version") == record.get("version")
                  and entry.get("code_sha256") == record.get("code_sha256")
                  and entry.get("sheet_sha256") == record.get("sheet_sha256")
                  and entry.get("freeze_sha256") == freeze_sha
                  and entry.get("old_system_sha256") == old_system
                  and entry.get("new_system_sha256") == current_system_sha256
                  and entry.get("period") == expected_period]
    if len(candidates) != 1:
        return None
    receipt = candidates[0]

    # Fail before any file read if a receipt names a modern year. Every year in
    # the displayed period must also be represented by a present SHA-bound file.
    files = receipt.get("market_files")
    if not isinstance(files, list) or not files:
        return None
    years = []
    for item in files:
        if (not isinstance(item, dict) or type(item.get("year")) is not int
                or item["year"] >= 2024 or item["year"] in years
                or item.get("status") not in ("present", "missing")):
            return None
        years.append(item["year"])
    required_years = set(range(start.year, (end - pd.Timedelta(nanoseconds=1)).year + 1))
    if not required_years.issubset(set(years)):
        return None

    market_root = Path(app.data_dir) / "m1" / target.symbol
    for item in files:
        market_path = market_root / f"{item['year']}.parquet"
        if market_path.is_symlink():
            return None
        if item["status"] == "missing":
            if market_path.exists():
                return None
            continue
        if not market_path.is_file() or hashlib.sha256(market_path.read_bytes()).hexdigest() != item.get("sha256"):
            return None

    recorded_lots = (record.get("round1") or {}).get("expectancy_lots")
    if recorded_lots is None:
        recorded_lots = (record.get("config") or {}).get("lots")
    if recorded_lots is None:
        return None
    archive_root = pinned_archive_root(Path(data_config.data_dir()))
    identity = {**receipt, "record_sha256": record_sha}
    try:
        archived, trades = load_archived_entry(
            archive_root, archive_manifest_sha256=PINNED_ARCHIVE_MANIFEST_SHA256,
            compatibility_manifest_sha256=PINNED_COMPATIBILITY_MANIFEST_SHA256,
            code=code, expected_identity=identity)
        if not math.isclose(float(archived["lots"]), float(recorded_lots), rel_tol=0, abs_tol=1e-12):
            return None
        initial = float(archived["initial_balance"])
        lots = float(archived["lots"])
        if not math.isfinite(initial) or initial <= 0 or not math.isfinite(lots) or lots <= 0:
            return None
        return archived, trades, initial, lots
    except (OSError, TypeError, ValueError, KeyError):
        return None


def build_chart(app, code: str) -> dict:
    """Build read-only history chart data. Market replay is strictly pre-2024."""
    try:
        return _build_chart(app, code)
    except ChartUnavailable as exc:
        return _unavailable(code, str(exc))
    except Exception as exc:
        # The chart is auxiliary and must fail closed without leaking paths or details.
        return _unavailable(code, f"圖表重算失敗：{type(exc).__name__}")


def _build_chart(app, code: str) -> dict:
    from ..stratgen.freeze import freeze_status
    from ..data import config as data_config
    from . import core, runs

    directory = (Path(app.strategies_dir) / code).resolve()
    if directory.parent != Path(app.strategies_dir).resolve() or not directory.is_dir():
        raise ChartUnavailable("找不到策略")
    record = _read_json(directory / core.RECORD_NAME)
    if not isinstance(record, dict) or record.get("code") != code:
        raise ChartUnavailable("沒有可用篩選記錄")
    freeze = freeze_status(directory)
    if freeze.get("status") not in ("frozen", "current") or freeze.get("deps_changed"):
        raise ChartUnavailable("策略凍結版本已變更或無法確認")
    fingerprint = (record.get("sheet_sha256"), record.get("code_sha256"))
    target = core.load_target(directory, app.symbols, expected_version=record.get("version"),
                              expected_fingerprint=fingerprint)
    period_id, label, (start, end), classification = _record_period(record)
    if target.symbol not in app.symbols or record.get("symbol") != target.symbol:
        raise ChartUnavailable("品種指紋不一致")
    if record.get("timeframe") != target.timeframe:
        raise ChartUnavailable("週期指紋不一致")
    period = {"id": period_id, "label": label, "start": _iso(start), "end_exclusive": _iso(end)}
    if classification == "A" and period_id == "development":
        intervals = ((record.get("config") or {}).get("intervals") or {})
        validation = intervals.get("b_validate") if isinstance(intervals, dict) else None
        boundary = _utc(validation.get("start")) if isinstance(validation, dict) and validation.get("start") else None
        if boundary is None or not start < boundary < end:
            raise ChartUnavailable("缺少有效的全系統調參／驗證分界")
        boundary_payload = {"time": _iso(boundary), "label": "全系統調參／驗證分界（A 仍以九年整段計）"}
    else:
        boundary_payload = {"time": _iso(end), "label": "調參／驗證分界" if classification in ("A", "B") else "調參段末"}
    cached = _find_cached_trades(app, code, record, target, (start, end))
    current_system = None
    archived = None
    if cached is None and archived is None:
        current_system = core.system_sha256()
        archived = _find_archived_trades(app, code, record, target, period,
            directory / "凍結.json", directory / core.RECORD_NAME, current_system.get("combined"))
    compatibility = None
    if cached is not None:
        result, initial = cached
        trades = result["trades"]
        lots = float((record.get("round1") or {}).get("expectancy_lots") or
                     (record.get("config") or {}).get("lots") or 1.0)
        source = "stored"
    elif archived is not None:
        archive_entry, trades, initial, lots = archived
        result = {"trades": trades}
        source = "stored"
    else:
        stored_system = (record.get("system_sha256") or {}).get("combined")
        snapshot = _submitted_snapshot(code, record)
        snap_id, snap_label, (snap_start, snap_end), legacy_cfg = _choose_period(record, snapshot)
        if (snap_id != period_id or snap_start != start or snap_end != end):
            raise ChartUnavailable("派工快照與記錄區間不一致")
        segments = snapshot["legacy"]["segments"]
        cfg = dict(legacy_cfg)
        cfg["cache_dir"] = None
        ctx = core.make_ctx(cfg=cfg, segments=segments, symbols=app.symbols, data_dir=app.data_dir,
                            cache_dir=None, workers=1, progress=lambda *_: None)
        ctx.cache_dir = None
        ctx.ranges[period_id] = (start, end)
        if period_id == "development":
            ctx.segments = {"tune": [start.isoformat(), end.isoformat()],
                             "validate": [start.isoformat(), end.isoformat()],
                             "holdout": segments.get("holdout", ["2024-01-01", None])}
        # No access to market files is possible until this hard bound has passed.
        spec = core._spec(ctx, target, period_id, target.defaults, "data", None, 0.0,
                          "read-only history chart", cacheable=False)
        if not stored_system or stored_system != current_system.get("combined"):
            from .chart_compat import replay_receipt
            compatibility = replay_receipt(app, code, record, target, period,
                                           directory / "凍結.json", spec, current_system.get("combined"))
            if compatibility is None:
                raise ChartUnavailable("沒有匹配逐筆快取或精確的版本相容證據，且目前篩選引擎指紋與記錄不同")
            if compatibility.get("trade_schema") == "fx-screen-trades-v1":
                spec = replace(spec, audit_full_trades=True)
    if cached is None and archived is None:
        if _utc(spec.start) >= MAX_END or _utc(spec.end) > MAX_END:
            raise ChartUnavailable("拒絕讀取 2024 年起的區間")
        if any(year >= 2024 for year in spec.data_years()):
            raise ChartUnavailable("暖機區間觸及 2024 年，拒絕重算")
        result = runs.execute(spec)
        if compatibility is not None:
            from .chart_compat import verify_replay
            if not verify_replay(result, compatibility):
                raise ChartUnavailable("新版本逐筆結果未與核准的舊版逐筆 SHA 完全相同")
        trades = result.get("trades")
        initial = float(ctx.initial_balance)
        lots = float(ctx.cfg["lots"])
        source = "replayed"
    _check_trade_interval(trades, start, end)
    sym_spec = (record.get("round1") or {}).get("symbol_spec") or app.symbols.get(target.symbol)
    if not isinstance(sym_spec, dict) or not _metrics_match(record, result, sym_spec, lots):
        raise ChartUnavailable("逐筆結果統計與正式記錄不一致")
    data = _aggregate(trades, initial, period, pip_size=sym_spec.get("pip_size"))
    gates = _gate_projection(record, period, classification if classification in ("A", "B") else None)
    warnings = [USED_RANGE_WARNING]
    if source == "replayed":
        warnings.append(REPLAY_WARNING)
    return {"code": code, "classification": classification, "available": True, "source": source,
            "period": period, "boundary": boundary_payload, **data, "gates": gates, "warnings": warnings}
