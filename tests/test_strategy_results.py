"""Strategy detail presents only the current, native strategy's recorded results."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fx.stratgen.freeze import read_freeze
from fx.web import api
from fx.web.console import Console
from screen_util import make_strategy, mark_tuned

SEGS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
        "holdout": ["2024-01-01", None]}
BATCH = "012345abcdef"


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))


@pytest.fixture
def setup(tmp_path):
    d = make_strategy(tmp_path / "strategies")
    app = api.App(tmp_path / "runs", tmp_path / "data", SEGS, {"EURUSD": {"digits": 5}}, {}, strategies_dir=d.parent)
    console = Console(app, settings={}, git_root=tmp_path, live_dir=tmp_path / "live", bridge_state=tmp_path / "bridge")
    return console, d


def run(setup, index, *, values=None, score=8.0, count=20, changes=None, tag=None):
    con, d = setup
    frozen = {"status": "frozen", **read_freeze(d)["current"]}
    name = f"20261124-1234{index:02d}_{d.name}_EURUSD_H1" + ("_" + tag if tag else "")
    params = {"run_id": name, "strategy_key": d.name, "strategy_freeze": frozen, "symbol": "EURUSD",
              "timeframe": "H1", "start": "2016-01-01", "end": "2017-01-01", "tag": tag,
              "segment": None, "holdout": False, "cost_model": "data", "spread_source": "data",
              "spread_floor_enabled": False, "spread_pips": None, "slippage_pips": 0,
              "trade_through_pips": 0, "commission_usd_per_lot": 0, "sizing": "fixed", "lots": 1,
              "initial_balance": 10000, "risk_pct": None, "warmup_from": "2015-12-01",
              "day_boundary": "NY", "deps_sha256": "f" * 64, "pnl_units": ["USD", "pips"],
              "data_fingerprint": {"scheme": "test", "sha256": "e" * 64, "rows": 1000},
              "entrypoint": "optimize" if tag else "web", "strategy_params": values or {"entry_hour": 8}}
    params.update(changes or {})
    path = con.app.runs_dir / name
    write(path / "params.json", params)
    write(path / "summary.json", {"n_trades": count, "net_pnl_usd": score, "win_rate": 0.6,
                                  "max_drawdown_pct": 2.5} if count else {"n_trades": 0})
    return name


def batch(setup, values, *, pips=True):
    con, d = setup
    current = read_freeze(d)["current"]
    path = con.app.runs_dir / "_optimization" / BATCH
    for f in ("規則單.md", "strategy.py", "凍結.json"):
        target = path / "strategies" / d.name / f
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(d / f, target)
    cases = []
    for i, params in enumerate(values, 1):
        name = run(setup, i, values=params, score=i, tag=f"opt-{BATCH}-{i:02d}")
        request = {"strategy": d.name, "symbol": "EURUSD", "tf": "H1", "start": "2016-01-01",
                   "end": "2017-01-01", "params": params, "cost": "data", "spread": None,
                   "slippage": 0, "sizing": "fixed", "size": 1, "balance": 10000}
        cases.append({"id": f"{i:02d}", "params": params, "status": "done", "baseline": i == 1,
                      "tf": "H1", "run_id": name, "summary": {"n_trades": 20, "net_pnl_usd": i},
                      "request": request, "pips": {"n_trades": 20, "expectancy_pips": 1.0}})
    doc = {"id": BATCH, "strategy": d.name, **{k: current[k] for k in ("version", "sheet_sha256", "code_sha256")},
           "basis": "screen" if pips else "usd", "status": "done", "start": "2016-01-01",
           "end": "2017-01-01", "market_files": {"2016": [100, 331]}, "cases": cases}
    write(path / "batch.json", doc)
    return path / "batch.json", doc


def detail(setup):
    console, d = setup
    status, data = console.strategy_detail(d.name)
    assert status == 200
    json.dumps(data, allow_nan=False)
    return data


def test_recovered_legacy_balance_does_not_make_a_usable_plateau_or_rank(setup):
    con, _ = setup
    path, grid = batch(setup, [{"entry_hour": 8}, {"entry_hour": 9}], pips=False)
    a, b = [row["run_id"] for row in grid["cases"]]
    ledger = con.app.runs_dir / a / "trades.json"
    write(ledger, [{"trade_id": i, "balance_after": -2 if i == 10 else 10001} for i in range(1, 21)])
    before = (path.read_bytes(), ledger.read_bytes())
    result = detail(setup)["results"]
    assert result["summary"]["depleted"] and result["summary"]["run_id"] == a
    points = result["charts"][0]["points"]
    assert [p["run_id"] for p in points if p.get("depleted")] == [a]
    comparison = api.compare_runs(con.app, [a, b])[1]
    assert comparison["depleted_runs"] == [a]
    assert not comparison["ui"]["rank"] and not comparison["comparable"]
    assert before == (path.read_bytes(), ledger.read_bytes())


def test_current_window_fingerprints_native_symbol_and_safe_history(setup, monkeypatch):
    con, d = setup
    good = run(setup, 1)
    frozen = {"status": "frozen", **read_freeze(d)["current"]}
    old = run(setup, 2, changes={"strategy_freeze": {**frozen, "version": 7}})
    wrong_hash = run(setup, 3, changes={"strategy_freeze": {**frozen, "code_sha256": "a" * 64}})
    protected = run(setup, 4, score=9876543.0, changes={"end": "2024-03-01", "segment": "tune"})
    run(setup, 5, score=3456123.0, changes={"holdout": True})
    cross = run(setup, 6, changes={"symbol": "XAUUSD", "cross_symbol": True, "declared_symbol": "EURUSD"})
    run(setup, 7, changes={"timeframe": "H4"})
    # No part of this view needs to inspect any other strategy's summary or trades.
    foreign = con.app.runs_dir / "20261124-123400_unrelated_strategy_EURUSD_H1" / "params.json"
    write(foreign, {"strategy_key": "unrelated_strategy"})
    read_text = Path.read_text

    def checked(path, *args, **kwargs):
        assert path != foreign
        assert path.name != "trades.json"
        assert not (path.parent.name == protected and path.name == "summary.json")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", checked)
    monkeypatch.setattr(api, "list_runs", lambda *_: pytest.fail("unrelated run catalog scan"))
    data = detail(setup)
    summary = data["results"]["summary"]
    assert (summary["run_id"], summary["symbol"], summary["timeframe"]) == (good, "EURUSD", "H1")
    assert {(m["key"], m["value"], m["unit"]) for m in summary["metrics"]} == {
        ("win_rate", 60.0, "%"), ("n_trades", 20, "筆"), ("net_pnl_usd", 8.0, "USD"),
        ("max_drawdown_pct", 2.5, "%")}
    assert data["results"]["charts"] == []
    assert {old, wrong_hash, cross, protected} <= {r["run_id"] for r in data["runs"]}
    assert "9876543" not in json.dumps(data) and "3456123" not in json.dumps(data)
    assert api.run_detail(con.app, good)[1]["params"]["strategy_key"] == d.name


def test_no_trade_current_receipt_does_not_invent_expectancy(setup):
    good = run(setup, 1, count=0)
    summary = detail(setup)["results"]["summary"]
    assert summary["run_id"] == good
    assert summary["metrics"] == [{"key": "n_trades", "label": "成交筆數", "value": 0, "unit": "筆"}]


def test_only_native_results_survive_mismatch_and_cross_symbol_trial(setup):
    _, directory = setup
    trial = run(setup, 1, changes={"symbol": "XAUUSD", "cross_symbol": True})
    data = detail(setup)
    assert data["results"]["summary"] is None and data["results"]["charts"] == []
    assert trial in [r["run_id"] for r in data["runs"]]
    run(setup, 2)
    with (directory / "strategy.py").open("a") as source:
        source.write("# changed\n")
    result = detail(setup)["results"]
    assert result["summary"] is None and result["summary_note"] and not result["charts"]


@pytest.mark.parametrize("row_key", ["A1", "1"])
def test_first_round_shows_only_whitelisted_baseline_and_real_neighbors(setup, row_key):
    _, d = setup
    score = {"expectancy_pips": -2.5, "n_trades": 20, "win_rate": 0.4, "total_pips": -50.0}
    gates = {row_key: score, "5": {"expectancy_pips": 5432109, "n_trades": 194827},
             "A5": {"expectancy_pips": 7654321}, "holdout": {"net_pnl_usd": 456789}}
    rec = {"code": d.name, **read_freeze(d)["current"], "symbol": "EURUSD", "timeframe": "H1",
           "ruleset_id": "two_round_v2", "lineage": {"classification": "A" if row_key == "A1" else "B"},
           "ranges": {"tune": SEGS["tune"], "validate": SEGS["validate"]}, "gates": gates}
    if row_key == "1":
        rec["gates"]["4"] = {"neighbors": [{"param": "entry_hour", "value": 9, "default": 8,
                                             "metrics": {**score, "expectancy_pips": 1.3}}]}
    write(d / "篩選記錄.json", rec)
    result = detail(setup)["results"]
    assert result["summary"]["source"] == "正式首輪回測" and result["summary"]["run_id"] is None
    assert all(str(i) not in json.dumps(result) for i in (5432109, 194827, 7654321, 456789))
    if row_key == "1":
        chart, = result["charts"]
        assert [p["coords"] for p in chart["points"]] == [[8], [9]] and not chart["formal"]
    rec["version"] += 1
    write(d / "篩選記錄.json", rec)
    assert detail(setup)["results"]["summary"] is None


def test_sparse_three_axis_grid_uses_measured_slices_only(setup):
    values = [{"x": x, "y": y, "z": z} for z in (3, 4) for x, y in ((1, 10), (1, 20), (2, 20))]
    path, doc = batch(setup, values, pips=False)
    charts = detail(setup)["results"]["charts"]
    assert [c["fixed"] for c in charts] == [{"z": 3}, {"z": 4}]
    assert all([a["key"] for a in c["axes"]] == ["x", "y"] for c in charts)
    assert all([p["coords"] for p in c["points"]] == [[1, 10], [1, 20], [2, 20]] for c in charts)
    assert all(c["metric"]["unit"] == "USD" and not c["formal"] for c in charts)
    # Reusing an unrelated case's valid run link must not show its score.
    doc["cases"][1]["run_id"] = doc["cases"][0]["run_id"]
    write(path, doc)
    points = [p for c in detail(setup)["results"]["charts"] for p in c["points"]]
    assert len(points) == 5 and all(p["value"] != 2 for p in points)


def test_archived_optimizer_scores_and_boolean_axis_have_no_dead_links(setup):
    path, doc = batch(setup, [{"flag": False}, {"flag": True}], pips=False)
    for case in doc["cases"]:
        shutil.rmtree(setup[0].app.runs_dir / case["run_id"])
    # Early optimizer batches pin identity in the immutable strategy directory only.
    for key in ("sheet_sha256", "code_sha256"):
        del doc[key]
    write(path, doc)
    result = detail(setup)["results"]
    chart, = result["charts"]
    assert chart["axes"][0]["values"] == [False, True] and not chart["formal"]
    assert all(p["run_id"] is None for p in chart["points"])
    assert result["summary"]["run_id"] is None
    (path.parent / "strategies" / setup[1].name / "strategy.py").write_text("changed")
    assert detail(setup)["results"]["charts"] == []


def _registered_batch(setup):
    con, d = setup
    path = mark_tuned(d)
    state = json.loads(path.read_text())
    stage = state["strategies"][d.name]
    cases = stage["grid"]["cases"]
    receipt, doc = batch(setup, [c["params"] for c in cases])
    doc["client_ref"] = stage["grid"]["client_ref"]
    for i, (row, case) in enumerate(zip(cases, doc["cases"]), 1):
        row["id"] = f"{i:02d}"
        case["pips"]["n_trades"] = case["summary"]["n_trades"] = row["n_trades"]
        write(con.app.runs_dir / case["run_id"] / "summary.json", case["summary"])
        case["baseline"] = row["baseline"]
    write(receipt, doc)
    write(path, state)
    return path, state, receipt, doc


@pytest.mark.parametrize("exhausted", [{7, 9}, {8}, {7}])
def test_depleted_grid_keeps_original_centre_for_history_only(setup, exhausted):
    con, _ = setup
    path, _, receipt, doc = _registered_batch(setup)
    for case in doc["cases"]:
        if case["params"]["entry_hour"] in exhausted:
            write(con.app.runs_dir / case["run_id"] / "trades.json", [
                {"trade_id": n, "balance_after": 0 if n == 2 else 10001}
                for n in range(1, case["summary"]["n_trades"] + 1)])
    before = (path.read_bytes(), receipt.read_bytes())
    chart, = detail(setup)["results"]["charts"]
    assert chart["formal"] and chart["status"] == "review_required"
    assert [p["coords"] for p in chart["points"] if p.get("historical_selected")] == [[8]]
    assert not any(p["selected"] for p in chart["points"])
    assert {p["coords"][0] for p in chart["points"] if p.get("depleted")} == exhausted
    assert (path.read_bytes(), receipt.read_bytes()) == before


def test_formal_decision_requires_its_original_grid_and_committed_freeze(setup, monkeypatch):
    path, state, _, _ = _registered_batch(setup)
    stage = state["strategies"][setup[1].name]
    from fx.tuning import plateau
    monkeypatch.setattr(plateau, "select_registered", lambda *a, **k: pytest.fail("must not rerun selection"))
    result = detail(setup)["results"]
    chart, = result["charts"]
    assert chart["formal"] and chart["status"] == "selected"
    assert [p["coords"] for p in chart["points"] if p["selected"]] == [[8]]
    assert all(p["run_id"] for p in chart["points"])
    stage["preflight"]["sheet_sha256"] = "b" * 64
    write(path, state)
    chart, = detail(setup)["results"]["charts"]
    assert not chart["formal"] and not any(p["selected"] for p in chart["points"])


def test_same_run_basis_only_and_repeated_conflicting_observations(setup):
    for i, (x, value) in enumerate(((1, 3), (2, 4), (3, 5), (3, 6), (3, 7)), 1):
        run(setup, i, values={"x": x}, score=value)
    run(setup, 6, values={"x": 8}, score=91234, changes={"lots": 2})
    run(setup, 7, values={"x": 9}, score=91235, changes={"deps_sha256": None})
    chart, = detail(setup)["results"]["charts"]
    assert [(p["coords"], p["value"]) for p in sorted(chart["points"], key=lambda p: p["coords"])] == [
        ([1], 3), ([2], 4)]
    assert chart["formal"] is False


@pytest.mark.parametrize("broken", ["bad json", {}, {"cases": "invalid"}, {"cases": [False, {"request": []}]}])
def test_damaged_results_leave_strategy_detail_usable(setup, broken):
    path, doc = batch(setup, [{"x": 1}, {"x": 2}])
    if isinstance(broken, str):
        path.write_text(broken)
    else:
        write(path, {**doc, **broken, "code_sha256": []} if not broken else {**doc, **broken})
    data = detail(setup)
    assert data["sheet"] and data["results"]["summary"] is None and data["results"]["chart_note"]


def test_damaged_screen_metadata_is_retryable_from_detail(setup):
    _, d = setup
    write(d / "篩選記錄.json", {"code": d.name, **read_freeze(d)["current"], "cohort": "bad"})
    data = detail(setup)
    assert "待確認" in data["results"]["summary_note"] and data["results"]["summary"] is None


@pytest.mark.parametrize("legacy", [False, True])
def test_only_the_documented_predecessor_can_supply_the_selection_history(setup, legacy):
    from fx.stratgen.freeze import current_hashes
    from fx.tuning.plateau import select_registered
    from test_tune_batch import git

    con, directory = setup
    code, root = directory.name, directory.parent.parent
    state_path = mark_tuned(directory, legacy=legacy)
    state = json.loads(state_path.read_text())
    stage = state["strategies"][code]
    cases = stage["grid"]["cases"]
    batch_path, doc = batch(setup, [c["params"] for c in cases])
    doc["client_ref"] = stage["grid"]["client_ref"]
    for i, (row, case) in enumerate(zip(cases, doc["cases"]), 1):
        row["id"] = case["id"]
        row["expectancy_pips"] = 5.0 if i == 3 else 1.0
        case["baseline"] = row["baseline"]
        case["pips"] = {key: row[key] for key in ("n_trades", "expectancy_pips")}
        case["summary"]["n_trades"] = row["n_trades"]
        write(con.app.runs_dir / case["run_id"] / "summary.json", case["summary"])
    write(batch_path, doc)
    stage["plateau"] = select_registered(stage["grid"]["values"], cases, default=stage["preflight"]["defaults"])
    assert stage["plateau"]["params"] == {"entry_hour": 9}

    original = read_freeze(directory)["current"]
    reason = directory / f"screen_v2_upgrade_{code}_v2.json"
    write(reason, {"schema": "screen_v2_upgrade_reason_v1", "change_category": "rule_parameter_adjustment",
                   "symbol": "EURUSD", "development_only": True, "holdout_or_shadow_results_used": False,
                   "from_version": 1, "from_strategy_code": code, "target_version_id": f"{code}:v2",
                   "from_code_sha256": original["code_sha256"], "from_sheet_sha256": original["sheet_sha256"],
                   "rationale": f"B 類第一批：只在調參段測試，批次清單 {state['manifest_path']}（sha256 {state['manifest_sha256'][:16]}）"})
    source = directory / "strategy.py"
    source.write_text(source.read_text().replace('"entry_hour": 8', '"entry_hour": 9'))
    sheet = directory / "規則單.md"
    sheet.write_text(sheet.read_text().replace("| 版本 | 1", "| 版本 | 2").replace("| entry_hour | 8", "| entry_hour | 9"))
    sh, cs = current_hashes(directory)
    target = {"version": 2, "code_sha256": cs, "sheet_sha256": sh}
    freeze = {"code": code, "history": [original, target], "current": target}
    write(directory / "凍結.json", freeze)
    git(root, "add", "--", "strategies")
    git(root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "-c", "commit.gpgSign=false",
        "commit", "-qm", "Fixture applies the recorded centre")
    stage.update(phase="done", to_version=2, screen={"state": "recorded", **({"version": 2} if legacy else target)},
                 retune={"from_version": 1, "to_version": 2, "artifact_commit": git(root, "rev-parse", "HEAD").strip(),
                         "params": {"entry_hour": {"from": 8, "to": 9}}, "reason_doc": reason.relative_to(root).as_posix()})
    write(state_path, state)
    result = detail(setup)["results"]
    assert result["version"] == 2 and not result["charts"] and result["summary"] is None
    previous = result["previous_selection"]
    assert previous["version"] == 1 and len(previous["charts"]) == 1
    points = previous["charts"][0]["points"]
    assert [p["coords"] for p in points if p["selected"]] == [[9]]
    assert all(api.run_detail(con.app, p["run_id"])[1]["params"]["strategy_freeze"]["version"] == 1 for p in points)

    # The same version number or a case with attractive scores cannot fill a missing link.
    write(directory / "凍結.json", {**freeze, "history": [target]})
    assert "previous_selection" not in detail(setup)["results"]
    write(directory / "凍結.json", freeze)
    stage["screen"]["sheet_sha256"] = "f" * 64
    write(state_path, state)
    assert "previous_selection" not in detail(setup)["results"]
    if legacy:
        del stage["screen"]["sheet_sha256"]
    else:
        stage["screen"]["sheet_sha256"] = target["sheet_sha256"]
    write(state_path, state)
    reason.write_text(reason.read_text() + "\n")
    assert "previous_selection" not in detail(setup)["results"]
