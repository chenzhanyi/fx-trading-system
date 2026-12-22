"""Read the saved results for one strategy. This view never submits or replays a run."""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from ..backtest.compare_basis import derive_comparison_basis
from ..backtest.costs import backtest_overrides_mismatch
from ..backtest.segments import overlaps_holdout, segment_range
from ..operations import tune_batch
from ..screen import diagnose_sources, tune_gate
from ..screen.chart_history import ChartUnavailable, _record_period
from ..stratgen.freeze import current_hashes
from ..stratgen.retune import RetuneRefused, read_defaults
from . import api
from .optimize_balance import case_depletion
from .optimize import MANUAL_DEEP_MAX_CASES

# Run directories written by the CLI carry the strategy key, even for remote workers.
_RUN_NAME = re.compile(r"\d{8}-\d{6}_([a-z][a-z0-9_]*?)_[A-Z0-9]+_(?:M\d+|H\d+|D1|W1)(?:_|$)")
_OPT_TAG = re.compile(r"opt-([0-9a-f]{12})-\d+")
_READ_ERRORS = (*diagnose_sources.READ_ERRORS, ChartUnavailable, OverflowError, RuntimeError, RetuneRefused)
_PIPS = {"key": "expectancy_pips", "label": "每筆期望", "unit": "pips"}
_USD = {"key": "net_pnl_usd", "label": "淨損益", "unit": "USD"}
_STATS = {
    "expectancy_pips": _PIPS, "net_pnl_usd": _USD,
    "total_pips": {"key": "total_pips", "label": "總點數", "unit": "pips"},
    "max_drawdown_pct": {"key": "max_drawdown_pct", "label": "最大回撤", "unit": "%"},
    "win_rate": {"key": "win_rate", "label": "勝率", "unit": "%"},
    "n_trades": {"key": "n_trades", "label": "成交筆數", "unit": "筆"},
}


def _read(app, path):
    # Reject linked files and ancestors. Reuse the run-list metadata already in memory.
    try:
        if path.resolve() != path or not path.is_file():
            return {}
        if path.name in ("params.json", "summary.json"):
            doc = app._run_metadata.read(path, api._load_clean_json)
        else:
            doc = app.load_json(path)
    except (OSError, ValueError, RuntimeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _window(app, start, end, *, tune=False):
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        a, b = api._ts(start), api._ts(end)
        if not a < b or overlaps_holdout(app.segments, a, b):
            return None
        if tune:
            lo, hi = segment_range(app.segments, "tune")
            if hi is None or not lo <= a < b <= hi:
                return None
        return a.isoformat(), b.isoformat()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def strategy_runs(app, code):
    """Preserve history, opening only this strategy's named runs and unkeyed legacy names."""
    rows = []
    if not app.runs_dir.is_dir():
        return rows
    for directory in sorted(app.runs_dir.iterdir(), reverse=True):
        name = directory.name
        if not api.RUN_ID_RE.fullmatch(name) or ".." in name:
            continue
        match = _RUN_NAME.match(name)
        if match and match[1] != code:
            continue
        params = _read(app, directory / "params.json")
        recorded = params.get("strategy_key")
        if not params or (recorded is not None and not isinstance(recorded, str)):
            continue
        if (recorded or app.strategy_key(params, name)) != code:
            continue
        if params.get("holdout") or params.get("segment") == "holdout" or not _window(app, params.get("start"), params.get("end")):
            # Keep the historic link without opening or returning any performance fields.
            rows.append({"run_id": name, "recorded_strategy_key": recorded, "strategy_key": code,
                         "symbol": params.get("symbol"), "timeframe": params.get("timeframe"),
                         "holdout": bool(params.get("holdout") or params.get("segment") == "holdout"),
                         "freeze": api._freeze_row(params.get("strategy_freeze"))})
            continue
        if (directory / "summary.json").is_symlink():
            continue
        try:
            row = api._run_row(app, directory)
        except (TypeError, ValueError, OverflowError, OSError, AttributeError):
            continue
        if row is not None:
            rows.append(row)
    return rows


def unavailable(version=None, reason="尚無可核對的本版回測結果。"):
    return {"version": version, "summary": None, "charts": [], "summary_note": reason,
            "chart_note": "尚無可核對的本版參數組合可供比較。"}


def _num(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _same_params(left, right):
    # Within a frozen strategy 1 and 1.0 denote the same value; a boolean switch
    # is a different parameter type. Keep this read path independent of worker services.
    if not isinstance(left, dict) or not isinstance(right, dict) or left.keys() != right.keys():
        return False
    return all(value == right[k] and isinstance(value, bool) == isinstance(right[k], bool) for k, value in left.items())


def _summary(source, context, scores, *, pips=False, run_id=None):
    count = scores.get("n_trades")
    if type(count) is not int or count < 0:
        return None
    keys = ("expectancy_pips", "total_pips", "win_rate", "n_trades") if pips else (
        "net_pnl_usd", "max_drawdown_pct", "win_rate", "n_trades")
    metrics = []
    for key in keys:
        value = scores.get(key)
        if not _num(value) or (count == 0 and key in ("win_rate", "expectancy_pips")):
            continue
        if key == "win_rate":
            if not 0 <= value <= 1:
                continue
            value *= 100
        metrics.append({**_STATS[key], "value": value})
    if metrics:
        return {**context, "source": source, "metrics": metrics, "run_id": run_id,
                **({"depleted": True} if scores.get("balance_depletion") else {})}
    return None


def _context(symbol, tf, window):
    return {"symbol": symbol, "timeframe": tf, "start": window[0], "end": window[1]}


def _point(params, value, count, *, baseline=False, run_id=None, depleted=False):
    if not isinstance(params, dict) or not all(type(v) is bool or _num(v) for v in params.values()):
        return None
    if not _num(value) or type(count) is not int or count < 0:
        return None
    return {"params": params, "value": value, "n_trades": count, "baseline": baseline is True,
            "selected": False, "run_id": run_id,
            **({"depleted": True} if depleted else {})}


def _chart_slices(points, context, label, metric, labels, decision=None):
    """Hold every other varying parameter fixed and emit measured coordinates only."""
    points = [p for p in points if p is not None]
    if len(points) < 2:
        return []
    names = tuple(points[0]["params"])
    if any(p["params"].keys() != points[0]["params"].keys() or
           any(isinstance(p["params"][k], bool) != isinstance(points[0]["params"][k], bool) for k in names)
           for p in points):
        return []
    varying = [k for k in names if len({p["params"][k] for p in points}) > 1]
    if not varying:
        return []
    # Try the first two axes first, including every third-axis slice of a regular grid.
    # Sparse manual searches may have measured comparable pairs only on different axes.
    candidates = combinations(varying, 2) if len(varying) > 1 else [tuple(varying)]
    for axes in candidates:
        fixed_names = [name for name in varying if name not in axes]
        slices = defaultdict(list)
        for p in points:
            slices[tuple(p["params"][k] for k in fixed_names)].append(p)
        charts = []
        for fixed_values, group in slices.items():
            if len(group) < 2:
                continue
            active = [k for k in axes if len({p["params"][k] for p in group}) > 1]
            if not active:
                continue
            fixed = {**dict(zip(fixed_names, fixed_values)), **{k: group[0]["params"][k] for k in axes if k not in active}}
            cells = {}
            for point in group:
                coords = tuple(point["params"][k] for k in active)
                # Repeated runs at identical settings are not separate chart cells.
                if coords in cells:
                    if cells[coords] is not None and any(
                            cells[coords].get(k) != point.get(k) for k in ("value", "n_trades", "depleted")):
                        cells[coords] = None
                    continue
                cells[coords] = {k: v for k, v in point.items() if k != "params"}
            visible = [{"coords": list(coords), **cell} for coords, cell in cells.items() if cell is not None]
            if len(visible) < 2:
                continue
            charts.append({**context, "label": label, "formal": decision is not None,
                           "status": decision.get("status") if decision else None, "metric": metric,
                           "axes": [{"key": k, "label": labels.get(k) or k,
                                     "values": sorted({point["params"][k] for point in group} |
                                                      set((decision or {}).get("core", {}).get(k, ())))} for k in active],
                           "fixed": fixed, "points": visible})
        if charts:
            return sorted(charts, key=lambda ch: (not any(p["selected"] or p.get("historical_selected") for p in ch["points"]),
                                                 not any(p["baseline"] for p in ch["points"])))
    return []


def _screen(app, directory, ident, symbol, labels):
    record = _read(app, directory / "篩選記錄.json")
    if (record.get("code") != directory.name or record.get("symbol") != symbol
            or diagnose_sources.identity(record) != ident):
        return None, []
    try:
        period, _, (start, end), kind = _record_period(record)
        window = _window(app, start.isoformat(), end.isoformat(), tune=period == "tune")
        gates = record["gates"]
        base = gates["A1" if kind == "A" else "1"]
        scores = base.get("metrics", base)
        if not window or not isinstance(scores, dict):
            return None, []
        context = _context(record["symbol"], record["timeframe"], window)
    except (ChartUnavailable, KeyError, TypeError, ValueError, AttributeError):
        return None, []
    source = "正式首輪回測" if period == "tune" else "正式首輪回測（開發段）"
    summary = _summary(source, context, scores, pips=True)
    by_axis = defaultdict(list)
    gate4 = gates.get("4")
    neighbors = gate4.get("neighbors") if isinstance(gate4, dict) else None
    if not isinstance(neighbors, list):
        return summary, []
    for n in neighbors:
        if not isinstance(n, dict) or not isinstance(n.get("param"), str) or not isinstance(n.get("metrics"), dict):
            continue
        k = n["param"]
        if k not in by_axis:
            by_axis[k].append(_point({k: n.get("default")}, scores.get("expectancy_pips"), scores.get("n_trades"),
                                     baseline=True, depleted=scores.get("balance_depletion")))
        score = n["metrics"]
        by_axis[k].append(_point({k: n.get("value")}, score.get("expectancy_pips"), score.get("n_trades"),
                                 depleted=score.get("balance_depletion")))
    charts = [chart for points in by_axis.values() for chart in
              _chart_slices(points, context, "首輪參數鄰域", _PIPS, labels)]
    return summary, charts


def _batch_ids(app, code, runs):
    result = {m[1] for r in runs if (m := _OPT_TAG.fullmatch(str(r.get("tag") or "")))}
    # Archived runs may have been removed. Optimizer batches retain a named strategy
    # snapshot. Probe just that path, without reading unrelated batches or run artifacts.
    root = app.runs_dir / "_optimization"
    for snapshot in root.glob(f"*/strategies/{code}/凍結.json"):
        key = snapshot.parents[2].name
        if tune_batch.JOB_ID_RE.fullmatch(key) and snapshot.resolve() == snapshot:
            result.add(key)
    return result


def _batch_matches(app, path, code, batch, ident):
    if (batch.get("id") != path.name or batch.get("strategy") != code
            or type(batch.get("version")) is not int or batch["version"] != ident[0]):
        return False
    pinned = any(k in batch for k in tune_batch.HASH_FIELDS)
    if pinned and diagnose_sources.identity(batch) != ident:
        return False
    snapshot = path / "strategies" / code
    receipt = snapshot / "凍結.json"
    if not receipt.exists() and not receipt.is_symlink():
        return pinned
    freeze = _read(app, receipt).get("current")
    if diagnose_sources.identity(freeze) != ident:
        return False
    if any((snapshot / name).is_symlink() for name in ("strategy.py", "規則單.md")):
        return False
    try:
        return current_hashes(snapshot) == ident[1:]
    except (OSError, ValueError):
        return False


def _previous_version(directory, ident, symbol, history):
    """Resolve the precise source named by this version's committed upgrade declaration."""
    code, root = directory.name, directory.parent.parent
    path = directory / f"screen_v2_upgrade_{code}_v{ident[0]}.json"
    try:
        if ident[0] < 2 or not path.is_file() or path.is_symlink():
            return None
        raw = path.read_bytes()
        rel = path.relative_to(root).as_posix()
        doc = json.loads(raw)
        source = diagnose_sources.identity({k: doc.get("from_" + k) for k in ("version", *tune_batch.HASH_FIELDS)})
        if (not source or source[0] != ident[0] - 1 or not any(diagnose_sources.identity(h) == source for h in history)
                or doc.get("schema") != "screen_v2_upgrade_reason_v1" or doc.get("change_category") != "rule_parameter_adjustment"
                or doc.get("development_only") is not True or doc.get("holdout_or_shadow_results_used") is not False
                or doc.get("from_strategy_code") != code or doc.get("symbol") != symbol
                or doc.get("target_version_id") != f"{code}:v{ident[0]}" or tune_batch._git_head_blob(root, rel) != raw):
            return None
        return {"source": source, "target": ident, "reason": doc["rationale"], "path": rel, "declaration": raw,
                "defaults": read_defaults((directory / "strategy.py").read_text(encoding="utf-8"))}
    except _READ_ERRORS:
        return None


def _selected_for_version(root, code, successor, stage, entry, chosen, rel, digest):
    target = successor["target"]
    retune = stage.get("retune") or {}
    screen = stage.get("screen") or {}
    if (not chosen or stage.get("phase") not in ("done", "screen") or stage.get("to_version") != target[0]
            or (retune.get("from_version"), retune.get("to_version")) != (entry["version"], target[0])
            or (retune.get("reason_doc") is not None and retune["reason_doc"] != successor["path"])
            or type(screen.get("version")) is not int or screen["version"] != target[0]
            or (any(k in screen or k in entry for k in tune_batch.HASH_FIELDS) and diagnose_sources.identity(screen) != target)
            or tune_gate._committed_identity(root, retune.get("artifact_commit"), code) != (target[0], target[1:])
            or tune_gate._git(root, "cat-file", "blob", f"{retune['artifact_commit']}:{successor['path']}") != successor["declaration"]):
        return False
    rationale = successor["reason"]
    if entry.get("reason"):
        if rationale != entry["reason"].strip():
            return False
    elif not (rationale.startswith("B 類第一批：只在調參段") and f"批次清單 {rel}（sha256 {digest[:16]}）" in rationale):
        return False
    defaults = stage["preflight"]["defaults"]
    changes = {k: {"from": defaults[k], "to": v} for k, v in chosen.items() if defaults[k] != v}
    expected = {k: v["to"] for k, v in changes.items()} if retune.get("adopted") else changes
    return (bool(changes) and retune.get("params") == expected and
            _same_params({k: successor["defaults"].get(k) for k in chosen}, chosen))


def _registered_decision(app, directory, batch, ident, successor=None):
    """Read the original grid's committed registration and matching completed checkpoint."""
    code, root = directory.name, directory.parent.parent
    ref = batch.get("client_ref")
    m = re.fullmatch(rf"tb-([0-9a-f]{{12}})-{re.escape(code)}-grid", ref) if isinstance(ref, str) else None
    if not m or batch.get("basis") != "screen":
        return None
    state = _read(app, root / ".cache" / "tune-batch" / m[1] / "state.json")
    rel = state.get("manifest_path")
    if (not isinstance(rel, str) or not rel.endswith(".json") or Path(rel).is_absolute()
            or ".." in Path(rel).parts or (root / rel).resolve() != root / rel):
        return None
    try:
        plan, digest = tune_batch.load_manifest(root / rel, root)
        stage = state["strategies"][code]
        entry = next(e for e in plan["strategies"] if e["code"] == code)
        # Older registered manifests have no pinned hashes. Resolve the exact freeze
        # at registration using the same provenance check as the diagnosis view.
        head = None if diagnose_sources.identity(entry) is not None else (
            tune_gate._git(root, "rev-parse", "--verify", "HEAD").decode().strip())
        if (digest[:12] != m[1] or state["manifest_sha256"] != digest or state["manifest_id"] != plan["manifest_id"]
                or diagnose_sources._original(root, head, rel, entry, stage) != ident):
            return None
        grid, plateau = stage["grid"], stage["plateau"]
        if (grid["batch_id"] != batch["id"] or grid["client_ref"] != ref or grid["state"] != "done"
                or grid["values"] != entry["core"] or stage["preflight"]["core"] != entry["core"]
                or stage.get("phase") in ("refused", "pending", "grid")
                or plateau["status"] not in ("selected", "first_batch_fail")):
            return None
        cases = {c["id"]: c for c in batch["cases"]}
        if (len(cases) != len(batch["cases"]) or len(cases) != len(grid["cases"])
                or math.prod(map(len, entry["core"].values())) > tune_batch.MAX_CASES):
            return None
        if not tune_batch.matches_registered_grid(
                entry["core"], grid["cases"], stage["preflight"]["defaults"]):
            return None
        for row in grid["cases"]:
            c = cases[row["id"]]
            score = c.get("pips") or {}
            if (not _same_params(row["params"], c["params"]) or row["baseline"] != c["baseline"] or row["status"] != c["status"]
                    or row["expectancy_pips"] != score.get("expectancy_pips") or row["n_trades"] != score.get("n_trades")):
                return None
        chosen = plateau.get("params")
        centre = plateau.get("centre")
        points = plateau["points"]
        if not isinstance(points, list) or not points:
            return None
        if plateau["status"] == "first_batch_fail" and (chosen is not None or centre is not None or any(
                p["eligible"] for p in points)):
            return None
        if plateau["status"] == "selected" and (not isinstance(chosen, dict) or chosen.keys() != entry["core"].keys()
                or centre not in points or centre.get("eligible") is not True or centre.get("params") != chosen
                or not any(c["status"] == "done" and all(c["params"].get(k) == v for k, v in chosen.items())
                           and c["pips"].get("expectancy_pips") == centre.get("expectancy_pips")
                           and c["pips"].get("n_trades") == centre.get("n_trades")
                           for c in cases.values())):
            return None
        if successor and (plateau["status"] != "selected" or not _selected_for_version(
                root, code, successor, stage, entry, chosen, rel, digest)):
            return None
        return {"status": plateau["status"], "params": chosen, "core": entry["core"],
                "cases": grid["cases"], "defaults": stage["preflight"]["defaults"],
                "rules": tune_batch.manifest_rules(plan)}
    except (*_READ_ERRORS, StopIteration):
        return None


def _centre_still_supported(decision, depleted):
    """只在找到耗盡證據時核對原中心。沿用登記門檻，不採用替代中心或改寫收據。"""
    from ..tuning.plateau import select_registered

    rules = decision["rules"]
    rows = [{**row, "balance_depletion": row.get("balance_depletion") or row["id"] in depleted}
            for row in decision["cases"] if row["status"] == "done"]
    try:
        result = select_registered(decision["core"], rows, default=decision["defaults"],
                                   min_trades=rules["min_trades"], radius=rules["radius"],
                                   min_fraction=rules["min_fraction"])
    except _READ_ERRORS:
        return False
    return result["status"] == "selected" and _same_params(result["params"], decision["params"])


def _signature(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _run_docs(app, run_id, code, ident):
    if not isinstance(run_id, str) or not api.RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        return {}, {}
    root = app.runs_dir / run_id
    if (root / "trades.json").is_symlink():
        return {}, {}
    raw = _read(app, root / "params.json")
    if not _current_run(raw, code, ident) or not _window(app, raw.get("start"), raw.get("end"), tune=True):
        return raw, {}
    return raw, _read(app, root / "summary.json")


def _current_run(raw, code, ident):
    frozen = raw.get("strategy_freeze")
    return (raw.get("strategy_key") == code and diagnose_sources.identity(frozen) == ident
            and frozen.get("status") == "frozen" and not raw.get("cross_symbol") and not raw.get("holdout")
            and raw.get("segment") in (None, "tune"))


def _same_summary(recorded, actual):
    if not isinstance(recorded, dict) or type(actual.get("n_trades")) is not int:
        return False
    for key, value in recorded.items():
        if actual.get(key) == value:
            continue
        # The optimizer records zero P/L and drawdown on a 0-trade run; ledger
        # summaries for those runs contain only the count and the initial balance.
        if (actual["n_trades"] != 0 or key not in ("net_pnl_usd", "max_drawdown_pct")
                or value != 0 or actual.get(key) is not None):
            return False
    return True


def _case_basis(app, case, request, batch_id, ident, window):
    """A saved request plus the actual comparison basis, when the run is still present."""
    run_id = case.get("run_id")
    if not isinstance(run_id, str) or not api.RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        return None
    basis = {k: v for k, v in request.items() if k != "params"}
    run = app.runs_dir / run_id
    if not run.exists() and not run.is_symlink():
        # The optimizer keeps its own case receipt after an original run is archived.
        return basis, None, False
    raw, summary = _run_docs(app, run_id, request["strategy"], ident)
    if (not summary or raw.get("run_id") != run_id
            or raw.get("tag") != f"opt-{batch_id}-{case.get('id')}" or raw.get("entrypoint") not in (None, "optimize")
            or not _same_params(raw.get("strategy_params"), request["params"])
            or raw.get("symbol") != request["symbol"] or raw.get("timeframe") != request["tf"]
            or _window(app, raw.get("start"), raw.get("end"), tune=True) != window
            or backtest_overrides_mismatch(raw, request) or not _same_summary(case.get("summary"), summary)):
        return None
    comparison = derive_comparison_basis(raw, summary)
    basis["recorded"] = comparison["fields"]
    return basis, run_id, not comparison["missing"]


def _batch_results(app, directory, ident, symbol, batch, window, labels, *, successor=None):
    code = directory.name
    is_pips = batch.get("basis") == "screen"
    metric = _PIPS if is_pips else _USD
    cases = batch.get("cases")
    if not isinstance(cases, list) or not 0 < len(cases) <= MANUAL_DEEP_MAX_CASES:
        return None, [], False
    decision = _registered_decision(app, directory, batch, ident, successor)
    if successor and not decision:
        return None, [], False
    groups, contexts = defaultdict(list), {}
    depleted = {row["id"] for row in (decision or {}).get("cases", []) if row.get("balance_depletion")}
    baseline = None
    for case in cases:
        if not isinstance(case, dict) or case.get("status") != "done":
            continue
        request = case.get("request")
        params, scores = case.get("params"), case.get("pips" if is_pips else "summary")
        if (not isinstance(request, dict) or not isinstance(scores, dict) or not isinstance(case.get("summary"), dict)
                or scores.get("n_trades") != case["summary"].get("n_trades")
                or not _same_params(params, request.get("params")) or request.get("strategy") != code
                or request.get("symbol") != symbol or case.get("tf") not in api.TIMEFRAMES
                or case["tf"] != request.get("tf") or request.get("holdout") or request.get("segment") not in (None, "tune")
                or _window(app, request.get("start"), request.get("end"), tune=True) != window):
            continue
        source = _case_basis(app, case, request, batch["id"], ident, window)
        if source is None:
            continue
        basis, run_id, aligned = source
        depletion = case_depletion(app.runs_dir, batch, case) or bool(decision and case["id"] in depleted)
        context = _context(symbol, case["tf"], window)
        if case.get("baseline") is True:
            baseline = _summary("調優基準回測", context, {**scores, "balance_depletion": depletion},
                                pips=is_pips, run_id=run_id)
        # Never pool batches or execution settings. Older batches pin a common market
        # snapshot in the batch receipt, even when individual data fingerprints are absent.
        if not aligned and not (isinstance(batch.get("market_files"), dict) and batch["market_files"]):
            continue
        key = _signature(basis)
        contexts[key] = context
        if decision and depletion:
            depleted.add(case["id"])
        groups[key].append(_point(params, scores.get(metric["key"]), scores.get("n_trades"),
                                  baseline=case.get("baseline"), run_id=run_id, depleted=depletion))

    completed = sum(isinstance(c, dict) and c.get("status") == "done" for c in cases)
    if len(groups) != 1 or sum(map(len, groups.values())) != completed:
        decision = None
    elif decision and decision["status"] == "selected":
        if depleted and not _centre_still_supported(decision, depleted):
            decision["status"] = "review_required"
        marker = "selected" if decision["status"] == "selected" else "historical_selected"
        for p in next(iter(groups.values())):
            if p and all(p["params"].get(k) == v for k, v in decision["params"].items()):
                p[marker] = True
    label = ("正式高原" if decision else "參數試算") + " · " + batch["id"]
    charts = []
    for key, points in groups.items():
        chart_label = label
        if len(groups) > 1:
            example = next((p["run_id"] for p in points if p and p["run_id"]), None)
            if example:
                chart_label += "（案例 " + example.rsplit("-", 1)[-1] + "）"
        charts.extend(_chart_slices(points, contexts[key], chart_label, metric, labels, decision))
    return baseline, charts, bool(decision and not decision["core"])


def strategy_results(app, directory: Path, row, current_freeze, runs, *, history=()):
    ident = diagnose_sources.identity(current_freeze)
    if row.get("unstable"):
        return unavailable(reason="版本資料正在更新，待重新核對。")
    if not ident or row["freeze"]["status"] != "frozen" or row["freeze"].get("version") != ident[0]:
        return unavailable(reason="目前沒有可核對的凍結版本。")
    if not isinstance(row.get("symbol"), str) or not api.SYMBOL_RE.fullmatch(row["symbol"]):
        return unavailable(ident[0], "規則單的原生品種待確認。")
    try:
        return _results(app, directory, row, ident, runs, history)
    except _READ_ERRORS:
        # A damaged optional receipt must not take down the rulesheet or its other tabs.
        return unavailable(ident[0], "本版的結果收據不完整，資料待確認。")


def _results(app, directory, row, ident, runs, history):
    code = directory.name
    symbol = row["symbol"]
    labels = dict(getattr(app.registry.get(code), "param_labels", {}) or {})
    result = unavailable(ident[0])
    summary, screen_charts = _screen(app, directory, ident, symbol, labels)
    standalone = defaultdict(list)
    manual_contexts, other_timeframe = {}, None
    for r in runs:
        if (r.get("recorded_strategy_key") != code or not isinstance(r.get("freeze"), dict)
                or r["freeze"].get("status") != "frozen" or diagnose_sources.identity(r["freeze"]) != ident
                or r.get("holdout") or r.get("symbol") != symbol or _OPT_TAG.fullmatch(str(r.get("tag") or ""))):
            continue
        raw, score = _run_docs(app, r["run_id"], code, ident)
        if (not score or raw.get("run_id", r["run_id"]) != r["run_id"]
                or raw.get("symbol") != symbol or raw.get("timeframe") not in api.TIMEFRAMES
                or raw.get("entrypoint") == "optimize" or _OPT_TAG.fullmatch(str(raw.get("tag") or ""))):
            continue
        window = _window(app, raw.get("start"), raw.get("end"), tune=True)
        if not window:
            continue
        context = _context(raw.get("symbol"), raw.get("timeframe"), window)
        if depletion := api.saved_depletion(app, app.runs_dir / r["run_id"], raw, score):
            score = {**score, "balance_depletion": depletion}
        if raw["timeframe"] == row.get("timeframe"):
            summary = summary or _summary("單次回測", context, score, run_id=r["run_id"])
        else:
            other_timeframe = other_timeframe or _summary("跨週期單次回測", context, score, run_id=r["run_id"])
        comparison = derive_comparison_basis(raw, score)
        if not comparison["missing"]:
            key = _signature(comparison["fields"])
            manual_contexts[key] = context
            standalone[key].append(_point(raw.get("strategy_params"), score.get(_USD["key"]), score.get("n_trades"),
                                          run_id=r["run_id"], depleted=score.get("balance_depletion")))

    batches, predecessors = [], []
    upgrade = _previous_version(directory, ident, symbol, history)
    for key in _batch_ids(app, code, runs):
        path = app.runs_dir / "_optimization" / key
        batch = _read(app, path / "batch.json")
        if batch.get("basis") not in (None, "usd", "screen"):
            continue
        window = _window(app, batch.get("start"), batch.get("end"), tune=True)
        if not window:
            continue
        if _batch_matches(app, path, code, batch, ident):
            batches.append((batch, window))
        elif upgrade and _batch_matches(app, path, code, batch, upgrade["source"]):
            _, source_charts, _ = _batch_results(app, directory, upgrade["source"], symbol, batch, window, labels,
                                                  successor=upgrade)
            if any(c["formal"] and any(p["selected"] or p.get("historical_selected") for p in c["points"])
                   for c in source_charts):
                predecessors.append(source_charts)
    charts, fixed_baseline = [], False
    for batch, window in sorted(batches, key=lambda item: str(item[0].get("created") or ""), reverse=True):
        baseline, parts, fixed = _batch_results(app, directory, ident, symbol, batch, window, labels)
        summary = summary or baseline
        charts.extend(parts)
        fixed_baseline |= fixed
    charts.extend(screen_charts)
    for key, group in standalone.items():
        sample = next((p["run_id"] for p in group if p is not None), "")
        label = "同條件單次回測" + (" · " + sample if len(standalone) > 1 else "")
        charts.extend(_chart_slices(group, manual_contexts[key], label, _USD, labels))
    charts.sort(key=lambda chart: not chart["formal"])
    summary = summary or other_timeframe
    result.update(summary=summary, charts=charts)
    if len(predecessors) == 1:
        result["previous_selection"] = {"version": upgrade["source"][0], "charts": predecessors[0]}
    if summary:
        result["summary_note"] = ""
    if charts:
        result["chart_note"] = ""
    elif fixed_baseline:
        result["chart_note"] = "本版只測了固定參數的基準組，沒有可比較的參數取值。"
    return result
