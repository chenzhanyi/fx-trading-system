"""Catalog reads reuse only stable input files and keep strategy decisions current."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from fx.web import api, console
from screen_util import make_strategy


def _app(root: Path) -> api.App:
    return api.App(runs_dir=root / "runs", data_dir=root / "data", strategies_dir=root / "strategies",
                   segments={"tune": ["2015-01-01", "2023-12-20"], "validate": ["2023-12-20", "2024-01-01"],
                             "holdout": ["2024-01-01", None]},
                   symbols={"EURUSD": {"digits": 5}}, registry={})


def _console(root: Path, app: api.App) -> console.Console:
    return console.Console(app, settings={}, holdout_log=root / "h", validation_log=root / "v",
                           roadmap_path=root / "roadmap.yaml", cache_dir=root / "cache",
                           live_dir=root / "live", bridge_state=root / "bridge")


def _write_run(app, run_id="historic-run", *, n_trades=3, legacy=False):
    d = app.runs_dir / run_id
    d.mkdir(parents=True)
    (d / "params.json").write_text(json.dumps({"strategy_key": "retired", "symbol": "EURUSD", "timeframe": "M15",
                                               "start": "2020-01-01", "end": "2020-02-01",
                                               "strategy_params": {"fast": [3, 5]}}), encoding="utf-8")
    if not legacy:
        (d / "summary.json").write_text(json.dumps({"n_trades": n_trades}), encoding="utf-8")
    return d


def _runs(app):
    return api.list_runs(app)[1]["runs"]


def test_thousands_of_runs_reuse_metadata_across_full_scans(tmp_path, monkeypatch):
    app = _app(tmp_path)
    for i in range(2051):
        _write_run(app, f"historic-{i:04d}", legacy=i == 7)
    reads = []
    read_text = Path.read_text

    def counted(path, *args, **kwargs):
        reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    cold = _runs(app)
    assert len(cold) == 2051 and len(reads) == 4101
    assert cold[0]["run_id"] == "historic-2050"
    assert cold[-8]["run_id"] == "historic-0007" and cold[-8]["n_trades"] is None

    reads.clear()
    assert _runs(app) == cold
    assert not reads


def test_metadata_rewrite_replacement_add_and_delete(tmp_path):
    app = _app(tmp_path)
    d = _write_run(app)
    summary = d / "summary.json"
    assert _runs(app)[0]["n_trades"] == 3

    # In-place edit keeps both byte length and mtime. An atomic replacement can do the same.
    original = summary.stat()
    summary.write_text(json.dumps({"n_trades": 9}), encoding="utf-8")
    os.utime(summary, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert _runs(app)[0]["n_trades"] == 9
    replacement = d / "new-summary"
    replacement.write_text(json.dumps({"n_trades": 5}), encoding="utf-8")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(summary)
    assert _runs(app)[0]["n_trades"] == 5

    summary.unlink()
    assert _runs(app)[0]["n_trades"] is None
    summary.write_text(json.dumps({"n_trades": 7}), encoding="utf-8")
    assert _runs(app)[0]["n_trades"] == 7

    added = _write_run(app, "new-run")
    assert [r["run_id"] for r in _runs(app)] == [added.name, d.name]
    (d / "params.json").unlink()
    assert [r["run_id"] for r in _runs(app)] == [added.name]


@pytest.mark.parametrize("filename", ["params.json", "summary.json"])
def test_transient_read_error_recovers_without_touching_files(tmp_path, monkeypatch, filename):
    app = _app(tmp_path)
    failed_path = _write_run(app) / filename
    read_text = Path.read_text
    failed = False

    def fail_once(path, *args, **kwargs):
        nonlocal failed
        if path == failed_path and not failed:
            failed = True
            raise OSError("暫時讀取失敗")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_once)
    first = _runs(app)
    assert failed
    if filename == "params.json":
        assert first == []
    else:
        assert first[0]["n_trades"] is None
    assert _runs(app)[0]["n_trades"] == 3


def test_overlapping_readers_reload_after_atomic_replacement(tmp_path, monkeypatch):
    app = _app(tmp_path)
    summary = _write_run(app) / "summary.json"
    read_text = Path.read_text
    first_read, release = Event(), Event()

    def pause_first_read(path, *args, **kwargs):
        value = read_text(path, *args, **kwargs)
        if path == summary and not first_read.is_set():
            first_read.set()
            assert release.wait(5)
        return value

    monkeypatch.setattr(Path, "read_text", pause_first_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_runs, app)
        try:
            assert first_read.wait(5)
            replacement = summary.with_suffix(".new")
            replacement.write_text(json.dumps({"n_trades": 8}), encoding="utf-8")
            replacement.replace(summary)
            assert _runs(app)[0]["n_trades"] == 8
        finally:
            release.set()
        assert pending.result()[0]["n_trades"] == 8
    assert _runs(app)[0]["n_trades"] == 8


def test_cached_inputs_use_current_registry_and_segments_and_isolate_responses(tmp_path):
    app = _app(tmp_path)
    d = _write_run(app)
    first = _runs(app)[0]
    assert first["strategy_key"] is None and first["segment"]["key"] == "tune"
    first["strategy_params"]["fast"].append(99)
    api.run_detail(app, d.name)[1]["params"]["strategy_params"]["fast"].append(100)

    class Restored:
        title = "恢復的策略"
        param_labels = {"fast": "週期"}

    app.registry["retired"] = Restored
    app.segments["tune"][1] = "2019-01-01"
    app.segments["validate"][0] = "2019-01-01"
    updated = _runs(app)[0]
    assert updated["strategy_key"] == "retired" and updated["strategy_title"] == "恢復的策略"
    assert updated["param_labels"] == {"fast": "週期"} and updated["segment"]["key"] == "validate"
    assert updated["strategy_params"]["fast"] == [3, 5]
    Restored.param_labels["fast"] = "均線週期"
    assert _runs(app)[0]["param_labels"] == {"fast": "均線週期"}
    app.registry.clear()
    assert _runs(app)[0]["strategy_title"] is None


def test_sheet_label_retries_and_refreshes_alongside_live_freeze_check(tmp_path, monkeypatch):
    app = _app(tmp_path)
    d = make_strategy(app.strategies_dir)
    c = _console(tmp_path, app)
    original = console._sheet_labels
    attempts = 0

    def flaky_labels(path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("暫時讀取失敗")
        return original(path)

    monkeypatch.setattr(console, "_sheet_labels", flaky_labels)

    def row():
        return c.strategies()[1]["strategies"][0]

    assert row()["name"] is None
    assert row()["name"] == f"測試優勢策略 {d.name}"
    assert row()["freeze"]["status"] == "frozen" and attempts == 2
    sheet = d / "規則單.md"
    replacement = d / "updated-sheet.md"
    replacement.write_text(sheet.read_text(encoding="utf-8").replace("測試優勢", "更新名稱"), encoding="utf-8")
    replacement.replace(sheet)
    updated = row()
    assert updated["name"] == f"更新名稱策略 {d.name}"
    assert updated["freeze"]["status"] == "mismatch" and attempts == 3


def test_overview_scans_each_catalog_once(tmp_path, monkeypatch):
    app = _app(tmp_path)
    c = _console(tmp_path, app)
    _write_run(app)
    list_runs = api.list_runs
    inventory = c.inventory.summary
    counts = {"runs": 0, "inventory": 0}

    def counted_runs(app):
        counts["runs"] += 1
        return list_runs(app)

    def counted_inventory():
        counts["inventory"] += 1
        return inventory()

    monkeypatch.setattr(api, "list_runs", counted_runs)
    monkeypatch.setattr(c.inventory, "summary", counted_inventory)
    overview = c.overview()[1]
    assert counts == {"runs": 1, "inventory": 1}
    assert overview["recent"]["runs"][0]["run_id"] == "historic-run"
    assert overview["segments"]["holdout"] == ["2024-01-01", None]


def test_preview_marks_only_uncached_strategy_rows_and_matches_full_after_loading(tmp_path, monkeypatch):
    from fx.strategies import BUILTIN
    from fx.stratgen import lint as lint_module

    app = _app(tmp_path)
    app.registry.update(BUILTIN)
    app.load_errors["missing_strategy"] = "目錄不存在"
    d = make_strategy(app.strategies_dir, "first_strategy")
    c = _console(tmp_path, app)
    check = lint_module.lint
    checked = []

    def counted(path, **kwargs):
        checked.append(path)
        return check(path, **kwargs)

    monkeypatch.setattr(lint_module, "lint", counted)
    cold = c.strategies(lint_mode="cached")[1]
    by_code = {r["code"]: r for r in cold["strategies"]}
    assert cold["lint_pending"] and by_code[d.name]["lint_pending"]
    assert by_code[d.name]["lint"] is None and not checked
    for code in ("ma_cross", "missing_strategy"):
        assert by_code[code]["lint"] is None and "lint_pending" not in by_code[code]
    assert c.strategy_detail(d.name)[1]["lint_detail"] is not None
    assert checked and set(checked) == {d}

    second = make_strategy(app.strategies_dir, "second_strategy")
    checked.clear()
    partial = c.strategies(lint_mode="cached")[1]
    assert not checked and partial.pop("lint_pending")
    expected = {r["code"]: r for r in partial["strategies"]}
    assert "lint_pending" not in expected[d.name] and expected[d.name]["lint"] is not None
    assert expected[second.name].pop("lint_pending") and expected[second.name]["lint"] is None

    full = c.strategies()[1]
    assert checked == [second]
    complete = {r["code"]: r for r in full["strategies"]}
    expected[second.name]["lint"] = complete[second.name]["lint"]
    assert partial == full
    checked.clear()
    assert c.strategies(lint_mode="cached")[1] == full and not checked


def test_preview_rejects_same_size_replacement_and_keeps_current_freeze(tmp_path):
    app = _app(tmp_path)
    d = make_strategy(app.strategies_dir)
    c = _console(tmp_path, app)
    full = c.strategies()[1]
    assert full == c.strategies(lint_mode="cached")[1]

    code = d / "strategy.py"
    before = code.stat()
    replacement = d / "new-code"
    replacement.write_bytes(code.read_bytes().replace(b"from ", b"fro! ", 1))
    assert before.st_size == replacement.stat().st_size
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(code)
    preview = c.strategies(lint_mode="cached")[1]
    row = preview["strategies"][0]
    assert preview["lint_pending"] and row["lint_pending"] and row["lint"] is None
    assert row["freeze"]["status"] == "mismatch" and row["lifecycle"] == "mismatch"
    strict = c.strategies()[1]
    assert strict["strategies"][0]["lint"]["n_errors"] > full["strategies"][0]["lint"]["n_errors"]
    assert c.strategies(lint_mode="cached")[1] == strict

    app.symbols["EURUSD"]["digits"] = 3
    assert c.strategies(lint_mode="cached")[1]["lint_pending"]


@pytest.mark.parametrize("detail", [False, True])
def test_file_replaced_after_check_reloads_freeze_and_lint_in_same_response(tmp_path, monkeypatch, detail):
    from fx.stratgen.sheet import set_status_and_freeze_log
    from screen_util import freeze_now
    from stratgen_util import copy_demo

    app = _app(tmp_path)
    d = copy_demo(app.strategies_dir)
    sheet = d / "規則單.md"
    sheet.write_text(set_status_and_freeze_log(sheet.read_text(encoding="utf-8"), "已凍結", ["v1 凍結。"]), encoding="utf-8")
    freeze_now(d)
    sibling = make_strategy(app.strategies_dir, "a_first")
    c = _console(tmp_path, app)
    original = _console(tmp_path, app).strategy_detail(d.name)[1]
    assert original["freeze"]["status"] == "frozen" and original["lint"]["n_errors"] == 0
    signature = c._lint_signature
    seen = []

    def replace_before_final_signature(directory):
        seen.append(directory)
        if directory == d and seen.count(d) == 2:
            code = d / "strategy.py"
            replacement = d / "replacement"
            replacement.write_bytes(code.read_bytes().replace(b"from ", b"fro! ", 1))
            replacement.replace(code)
        return signature(directory)

    monkeypatch.setattr(c, "_lint_signature", replace_before_final_signature)
    if detail:
        current = c.strategy_detail(d.name)[1]
        assert current == _console(tmp_path, app).strategy_detail(d.name)[1]
        assert not current["freeze_eligibility"]["eligible"]
        assert len(current["lint_detail"]["errors"]) == current["lint"]["n_errors"]
    else:
        rows = c.strategies()[1]["strategies"]
        current = next(r for r in rows if r["code"] == d.name)
        assert seen.count(sibling) == 2  # The stable sibling was read once, before the affected row.
    assert seen.count(d) == 4
    assert current["freeze"]["status"] == current["lifecycle"] == "mismatch"
    assert current["lint"]["n_errors"] > original["lint"]["n_errors"]
    preview = c.strategies(lint_mode="cached")[1]["strategies"]
    assert next(r["lint"] for r in preview if r["code"] == d.name) == current["lint"]


@pytest.mark.parametrize("detail", [False, True])
def test_repeated_edits_make_complete_read_retryable_and_do_not_seed_lint(tmp_path, monkeypatch, detail):
    app = _app(tmp_path)
    d = make_strategy(app.strategies_dir)
    c = _console(tmp_path, app)
    check = c._lint
    checks = []

    def edit_during_each_check(directory):
        report = check(directory)
        checks.append(directory)
        with (directory / "strategy.py").open("a", encoding="utf-8") as source:
            source.write("# 讀取中變更\n")
        return report

    monkeypatch.setattr(c, "_lint", edit_during_each_check)
    if detail:
        status, row = c.strategy_detail(d.name)
    else:
        status, out = c.strategies()
        row = next(r for r in out["strategies"] if r["code"] == d.name)
        assert out["lint_pending"] is True
    # 審查 #9：不再 503 整頁，只把這一行標記稍後重試。
    assert status == 200 and row["unstable"] is True and row["lint_pending"] is True
    assert row["lint"] is None and "重試" in row["unstable_note"]
    if detail:
        assert row["freeze_eligibility"]["eligible"] is False and row["lint_detail"] is None
    assert checks == [d, d]
    preview = c.strategies(lint_mode="cached")[1]
    assert preview["lint_pending"] and preview["strategies"][0]["lint"] is None


def test_cached_preview_drops_report_if_files_change_while_building_row(tmp_path, monkeypatch):
    app = _app(tmp_path)
    d = make_strategy(app.strategies_dir)
    c = _console(tmp_path, app)
    assert c.strategies()[1]["strategies"][0]["freeze"]["status"] == "frozen"
    build_row = c._row

    def edit_after_cache_hit(directory, runs, lint):
        row = build_row(directory, runs, lint)
        if lint is not None:
            with (d / "strategy.py").open("a", encoding="utf-8") as source:
                source.write("# 預覽讀取中更新\n")
        return row

    monkeypatch.setattr(c, "_row", edit_after_cache_hit)
    preview = c.strategies(lint_mode="cached")[1]
    row = preview["strategies"][0]
    assert preview["lint_pending"] and row["lint_pending"] and row["lint"] is None
    assert row["freeze"]["status"] == "mismatch"


def test_overview_matches_complete_catalog_without_running_lint(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    app = _app(tmp_path)
    d = make_strategy(app.strategies_dir)
    with (d / "strategy.py").open("a", encoding="utf-8") as file:
        file.write("# 已改動\n")
    monkeypatch.setattr(console, "_now", lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))

    complete = _console(tmp_path, app)
    full_catalog = complete.strategies

    def with_lint(runs=None, **kwargs):
        return full_catalog(runs, lint_mode="full")

    monkeypatch.setattr(complete, "strategies", with_lint)
    expected = complete.overview()

    fast = _console(tmp_path, app)
    monkeypatch.setattr(fast, "_lint", lambda *a, **kw: pytest.fail("總覽不呈現 lint"))
    assert fast.overview() == expected
    assert any(item["href"] == f"#/strategies/{d.name}" for item in expected[1]["attention"])
