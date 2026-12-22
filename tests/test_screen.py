"""批量篩選：五道門各自的過與不過、驗證段使用記錄、拒絕條件、保留段、緩存、並行、相關性。

全部用合成數據（screen_util）和臨時的使用記錄文件，不讀真實數據、不碰真實驗證段。
"""
from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from fx import cli
from fx.screen import core, runs
from fx.screen.core import ScreenRefused, load_target, make_ctx, neighbors, screen
from fx.screen.corr import dedupe

from screen_util import CFG, EDGE, FLAT, FRAGILE, SEGS, THIN, edit_file, make_data, make_strategy


@pytest.fixture(scope="module")
def datasets(tmp_path_factory):
    """各種漂移形態的數據各造一份（模塊內共用）。"""
    root = tmp_path_factory.mktemp("screen_data")
    out = {}
    for name, prof, sign in (("edge", EDGE, 1.0), ("flat", FLAT, 1.0), ("thin", THIN, 1.0),
                             ("fragile", FRAGILE, 1.0), ("valbad", EDGE, -1.0),
                             ("mild", {7: 0.0, 8: 10.0, 9: 10.0}, 1.0)):
        make_data(root / name, prof, val_sign=sign)
        out[name] = root / name
    return out


def run(tmp_path, data, codes=("edge_a",), cfg=None, workers=1, cache="cache", log="v.log", summary=False,
        rerun=False, segments=SEGS, msgs=None):
    root = tmp_path / "strategies"
    for c in codes:
        if not (root / c).exists():
            make_strategy(root, c)
    ctx = make_ctx(cfg=cfg or CFG, segments=segments, data_dir=data, cache_dir=tmp_path / cache, workers=workers,
                   progress=(msgs.append if msgs is not None else (lambda *_: None)))
    return screen([root / c for c in codes], ctx=ctx, rerun=rerun, validation_log=tmp_path / log,
                  summary_path=(root / "_篩選總表.json") if summary else None)


def statuses(rec):
    return [rec["gates"][str(i)]["status"] for i in range(1, 6)]


def log_lines(tmp_path, name="v.log"):
    p = tmp_path / name
    return [x for x in p.read_text(encoding="utf-8").splitlines() if not x.startswith("#")] if p.exists() else []


# ── 五道門 ───────────────────────────────────────────────
def test_all_gates_pass_and_record_written(tmp_path, datasets):
    out = run(tmp_path, datasets["edge"])
    rec = out["records"]["edge_a"]
    assert statuses(rec) == ["pass"] * 5 and rec["passed"] and rec["stopped_at"] is None
    on_disk = json.loads((tmp_path / "strategies" / "edge_a" / "篩選記錄.json").read_text(encoding="utf-8"))
    assert on_disk["version"] == 1 and on_disk["sheet_sha256"] == rec["sheet_sha256"]
    assert len(on_disk["system_sha256"]["combined"]) == 64 and on_disk["elapsed_seconds"] >= 0
    g = rec["gates"]
    assert g["1"]["n_trades"] == 44 and g["1"]["threshold"] == 30
    assert g["2"]["expectancy_pips"] > 9 and len(g["3"]["tiers"]) == 3
    assert {(x["param"], x["value"]) for x in g["4"]["neighbors"]} == {
        ("entry_hour", 7), ("entry_hour", 9), ("stop_pips", 15.5), ("stop_pips", 24.5)}
    assert g["5"]["threshold_trades"] == 16 and g["5"]["n_trades"] == 21
    assert len(log_lines(tmp_path)) == 1 and log_lines(tmp_path)[0].split("\t")[-1] == "通過"


def test_gate1_fails_on_too_few_trades(tmp_path, datasets):
    rec = run(tmp_path, datasets["edge"], cfg={**CFG, "min_trades_tune": 45})["records"]["edge_a"]
    assert statuses(rec) == ["fail"] + ["unchecked"] * 4 and rec["stopped_at"] == 1
    assert rec["gates"]["1"]["n_trades"] == 44 and not log_lines(tmp_path)


def test_gate2_fails_without_edge(tmp_path, datasets):
    rec = run(tmp_path, datasets["flat"])["records"]["edge_a"]
    assert statuses(rec) == ["pass", "fail"] + ["unchecked"] * 3
    assert rec["gates"]["2"]["expectancy_pips"] < 0 and not log_lines(tmp_path)


def test_gate3_fails_when_slippage_eats_thin_edge(tmp_path, datasets):
    rec = run(tmp_path, datasets["thin"])["records"]["edge_a"]
    assert statuses(rec) == ["pass", "pass", "fail", "unchecked", "unchecked"]
    tiers = rec["gates"]["3"]["tiers"]
    assert [t["passed"] for t in tiers] == [False, False, False]
    assert tiers[2]["mode"] == "fixed" and tiers[2]["spread_pips"] == 1.6


def test_gate4_fails_when_neighbour_flips_to_equal_loss(tmp_path, datasets):
    rec = run(tmp_path, datasets["fragile"])["records"]["edge_a"]
    assert statuses(rec) == ["pass", "pass", "pass", "fail", "unchecked"]
    g4 = rec["gates"]["4"]
    flipped = {x["value"] for x in g4["neighbors"] if x["below_floor"]}
    assert flipped == {7, 9} and g4["floor_pips"] == pytest.approx(-rec["gates"]["2"]["expectancy_pips"])
    assert not log_lines(tmp_path)


def test_gate4_ratio_alone_can_fail(tmp_path, datasets):
    # 7 點進場小虧（不到 −基準）：比例 3/4 = 75%
    ok = run(tmp_path, datasets["mild"], cfg={**CFG, "neighbor_min_positive_ratio": 0.75}, log="a.log")
    assert ok["records"]["edge_a"]["gates"]["4"]["status"] == "pass"
    bad = run(tmp_path, datasets["mild"], cfg={**CFG, "neighbor_min_positive_ratio": 0.8}, log="b.log")
    g4 = bad["records"]["edge_a"]["gates"]["4"]
    assert g4["status"] == "fail" and g4["ratio"] == 0.75 and g4["n_below_floor"] == 0


def test_gate5_fails_when_validation_reverses(tmp_path, datasets):
    rec = run(tmp_path, datasets["valbad"])["records"]["edge_a"]
    assert statuses(rec) == ["pass"] * 4 + ["fail"]
    assert rec["gates"]["5"]["expectancy_pips"] < 0
    assert log_lines(tmp_path)[0].split("\t")[-1] == "不通過"


def test_tune_only_runs_four_gates_without_writing_formal_results(tmp_path, datasets, monkeypatch):
    d = make_strategy(tmp_path, "edge_a")
    ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=datasets["edge"], cache_dir=tmp_path / "cache", workers=1)

    def unexpected_validation(*args):
        pytest.fail("調參段初篩不應讀取驗證段記錄")

    monkeypatch.setattr(core, "validation_log_path", unexpected_validation)
    summary = tmp_path / "_篩選總表.json"
    rec = screen([d], ctx=ctx, tune_only=True, summary_path=summary)["records"]["edge_a"]
    assert statuses(rec) == ["pass"] * 4 + ["unchecked"]
    assert rec["passed"] and set(rec["ranges"]) == {"tune"}
    assert "調參段四道門通過" in core.render(rec)
    assert not (d / "篩選記錄.json").exists() and not summary.exists()


def test_gate5_fails_on_too_few_validation_trades(tmp_path, datasets):
    # 調參段門檻 40 ⟹ 驗證段 ceil(40 × 31/60) = 21，正好夠；42 ⟹ 22，不夠
    rec = run(tmp_path, datasets["edge"], cfg={**CFG, "min_trades_tune": 42})["records"]["edge_a"]
    assert statuses(rec) == ["pass"] * 4 + ["fail"]
    assert rec["gates"]["5"]["threshold_trades"] == 22 and rec["gates"]["5"]["expectancy_pips"] > 0


# ── 鄰域的構造 ───────────────────────────────────────────
def P(name, d, lo, hi, is_int=True, fixed=False):
    return core.Param(name, d, lo, hi, is_int, fixed)


def test_neighbours_clamp_skip_and_fixed():
    nb, sk = neighbors([P("a", 3, 3, 4), P("b", 120, 50, 240), P("c", 2.0, 0.5, 5.0, False),
                        P("d", 1.0, 0.0, 1.0, False), P("f", 0.95, 0.0, 1.0, False),
                        P("e", 15, 15, 15, fixed=True)], 0.1)
    got = [(x["param"], x["value"]) for x in nb]
    assert got == [("a", 4), ("b", 119), ("b", 121), ("c", 1.55), ("c", 2.45), ("d", 0.9), ("f", 0.85), ("f", 1.0)]
    assert ("a", 3) in [(x["param"], x["value"]) for x in sk] and ("d", 1.0) in [(x["param"], x["value"]) for x in sk]
    assert [x["clamped"] for x in nb if x["param"] == "f"] == [False, True]
    assert neighbors([P("e", 15, 15, 15, fixed=True)], 0.1) == ([], [])


def test_gate4_not_applicable_when_all_fixed(tmp_path, datasets):
    root = tmp_path / "strategies"
    d = make_strategy(root, "edge_a", frozen=False)
    edit_file(d / "規則單.md", "| 8 | 1–22 |", "| 8 | 固定 |")
    edit_file(d / "規則單.md", "| 20.0 | 5.0–50.0 |", "| 20.0 | 固定 |")
    from screen_util import freeze_now
    freeze_now(d)
    g4 = run(tmp_path, datasets["edge"])["records"]["edge_a"]["gates"]["4"]
    assert g4["status"] == "pass" and g4["ratio"] is None and "不適用" in g4["note"]


# ── 拒絕 ─────────────────────────────────────────────────
def test_unfrozen_and_mismatch_refused(tmp_path, datasets):
    root = tmp_path / "strategies"
    make_strategy(root, "draft_one", frozen=False)
    d = make_strategy(root, "changed_one")
    edit_file(d / "strategy.py", 'title = "測試優勢策略"', 'title = "改過"')
    with pytest.raises(ScreenRefused, match="未凍結"):
        load_target(root / "draft_one")
    with pytest.raises(ScreenRefused, match="與凍結版本 v1 不一致"):
        load_target(d)
    out = run(tmp_path, datasets["edge"], codes=("draft_one", "changed_one"))
    assert set(out["refused"]) == {"draft_one", "changed_one"} and not out["records"]
    assert not (d / "篩選記錄.json").exists()


def test_deps_changed_refused(tmp_path, monkeypatch):
    d = make_strategy(tmp_path, "edge_a")
    monkeypatch.setattr("fx.stratgen.freeze.freeze_status",
                        lambda _d: {"status": "frozen", "version": 1, "deps_changed": ["src/fx/backtest/engine.py"],
                                    "sheet_sha256": "x", "code_sha256": "y"})
    with pytest.raises(ScreenRefused, match="系統代碼改過"):
        load_target(d)


# ── 驗證段使用記錄 ───────────────────────────────────────
def test_validation_log_first_reuse_and_rerun(tmp_path, datasets):
    run(tmp_path, datasets["edge"])
    assert len(log_lines(tmp_path)) == 1
    msgs = []
    rec2 = run(tmp_path, datasets["edge"], msgs=msgs)["records"]["edge_a"]
    assert len(log_lines(tmp_path)) == 1 and rec2["gates"]["5"]["reused"]
    assert any("沿用" in m for m in msgs) and not any("完成：edge_a 驗證段" in m for m in msgs)
    rec3 = run(tmp_path, datasets["edge"], rerun=True)["records"]["edge_a"]
    assert len(log_lines(tmp_path)) == 2 and not rec3["gates"]["5"]["reused"] and rec3["gates"]["5"]["prior_uses"] == 1


def test_validation_log_without_record_needs_rerun(tmp_path, datasets):
    run(tmp_path, datasets["edge"])
    (tmp_path / "strategies" / "edge_a" / "篩選記錄.json").unlink()
    with pytest.raises(ScreenRefused, match="--rerun"):
        run(tmp_path, datasets["edge"])
    assert len(log_lines(tmp_path)) == 1


def test_lost_remote_gate5_blocks_repeat_until_explicit_rerun(tmp_path, datasets, monkeypatch):
    monkeypatch.setattr("fx.screen.remote.preflight_validation", lambda worker, specs: None)
    remote_calls = []
    real = core.run_many

    def run_many(specs, **kwargs):
        if specs and not specs[0].cacheable:
            remote_calls.append(specs[0].code)
            if len(remote_calls) == 1:
                raise RuntimeError("workstation result was lost")
        with monkeypatch.context() as local:
            local.setenv("FX_SCREEN_WORKER", "local")
            return real(specs, **kwargs)

    monkeypatch.setattr(core, "run_many", run_many)
    monkeypatch.setenv("FX_SCREEN_WORKER", "test-host")
    with pytest.raises(RuntimeError, match="workstation result was lost"):
        run(tmp_path, datasets["edge"])
    target = load_target(tmp_path / "strategies" / "edge_a")
    marker = core.validation_pending_path(tmp_path / "v.log", target.code, target.sheet_sha256, target.code_sha256)
    assert marker.is_file()
    assert not log_lines(tmp_path)
    monkeypatch.setenv("FX_SCREEN_WORKER", "local")
    with pytest.raises(ScreenRefused, match="結果未確認"):
        run(tmp_path, datasets["edge"])
    assert remote_calls == ["edge_a"]
    result = run(tmp_path, datasets["edge"], rerun=True)
    assert result["records"]["edge_a"]["gates"]["5"]["status"] == "pass"
    assert remote_calls == ["edge_a", "edge_a"] and len(log_lines(tmp_path)) == 1 and not marker.exists()


def test_screen_checks_expected_fingerprint_before_any_gate(tmp_path, monkeypatch):
    directory = make_strategy(tmp_path, "expected")
    target = load_target(directory)

    def unexpected(*args, **kwargs):
        pytest.fail("queued fingerprint mismatch entered backtesting")

    monkeypatch.setattr(core, "run_many", unexpected)
    ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path)
    result = screen([directory], ctx=ctx, validation_log=tmp_path / "v.log", expected_version=1,
                    expected_fingerprint=("a" * 64, target.code_sha256))
    assert not result["records"] and "策略指紋已改變" in result["refused"]["expected"]


def _screen_lock_process(log_path, code, ready, entered, release):
    def fake_locked(code_dirs, *, validation_log, **kwargs):
        target = SimpleNamespace(code=code, version=1, sheet_sha256="a" * 64,
                                 code_sha256="b" * 64, symbol="EURUSD", timeframe="H1")
        uses = core._log_uses(validation_log, target)
        entered.set()
        if not release.wait(10):
            raise RuntimeError("timed out waiting to release lock")
        if uses == 0:
            core._append_log(validation_log, target, ("a", "b"), True)

    core._screen_locked = fake_locked
    ready.set()
    core.screen([Path(code)], ctx=None, validation_log=log_path,
                rules_submission=core.legacy_submission_snapshot())


def test_screen_processes_overlap_for_different_codes_and_serialize_same_code(tmp_path):
    context = multiprocessing.get_context("spawn")
    log_path = tmp_path / "v.log"
    children = []

    def launch(code):
        ready, entered, release = context.Event(), context.Event(), context.Event()
        process = context.Process(target=_screen_lock_process, args=(log_path, code, ready, entered, release))
        process.start()
        children.append((process, release))
        assert ready.wait(10)
        return entered, release

    try:
        first, release_first = launch("alpha")
        assert first.wait(3)
        second, release_second = launch("beta")
        assert second.wait(3)
        duplicate, release_duplicate = launch("alpha")
        assert not duplicate.wait(0.3)
        release_first.set()
        release_second.set()
        assert duplicate.wait(3)
        release_duplicate.set()
        for process, _ in children:
            process.join(5)
            assert process.exitcode == 0
        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3 and lines[0].startswith("#")
        assert {line.split("\t")[1] for line in lines[1:]} == {"alpha", "beta"}
        assert all(len(line.split("\t")) == 10 for line in lines[1:])
    finally:
        for process, release in children:
            release.set()
            if process.is_alive():
                process.kill()
            process.join()


def test_default_validation_log_is_redirected_in_tests(tmp_path):
    from fx.data import config
    p = core.validation_log_path()
    assert p == config.path("validation_log") and p != config.ROOT / "validation_usage.log"


def test_validation_log_not_env_overridable(monkeypatch):
    from fx.data import config
    assert "validation_log" in config.NO_ENV_OVERRIDE


# ── 保留段 ───────────────────────────────────────────────
def test_never_touches_holdout(tmp_path, datasets, monkeypatch):
    """數據一直延伸到保留段（2024-04 起）；篩選組裝的每個區間都在保留段之前，引擎守衛也沒被觸發。"""
    seen = []
    real = runs.run_many

    def spy(specs, **kw):
        seen.extend(specs)
        return real(specs, **kw)
    monkeypatch.setattr(core, "run_many", spy)
    run(tmp_path, datasets["edge"])
    h0 = pd.Timestamp("2024-04-01", tz="UTC")
    assert seen and all(pd.Timestamp(s.end) <= h0 and s.segments == SEGS for s in seen)


@pytest.mark.parametrize("segs", [
    {"tune": ["2024-01-01", "2024-03-01"], "validate": ["2024-03-01", "2024-05-01"], "holdout": ["2024-04-01", None]},
    {"tune": ["2024-01-01", "2024-03-01"], "validate": ["2024-03-01", None], "holdout": ["2024-04-01", None]},
])
def test_segments_overlapping_holdout_refused(tmp_path, datasets, segs):
    with pytest.raises(ScreenRefused):
        run(tmp_path, datasets["edge"], segments=segs)
    assert not log_lines(tmp_path)


# ── 緩存與並行 ───────────────────────────────────────────
def _strip(rec):
    rec = json.loads(json.dumps(rec, default=str))
    for k in ("screened_at", "elapsed_seconds", "run_seconds"):
        rec.pop(k)
    rec["gates"]["1"].pop("cached")
    rec["gates"]["5"].pop("ran_at", None)
    return rec


def test_cache_hit_on_rerun_and_validation_not_cached(tmp_path, datasets):
    run(tmp_path, datasets["edge"])
    files = sorted((tmp_path / "cache").rglob("*.json"))
    assert len(files) == 1 + 3 + 4                       # 基準 + 3 檔成本 + 4 個鄰居；驗證段不緩存
    assert all(json.loads(f.read_text(encoding="utf-8"))["spec"]["end"].startswith("2024-03-01") for f in files)
    msgs = []
    rec = run(tmp_path, datasets["edge"], msgs=msgs)["records"]["edge_a"]
    assert sum("緩存命中" in m for m in msgs) == 8 and not any("完成：" in m for m in msgs)
    assert rec["gates"]["1"]["cached"]


def test_cache_key_changes_with_params_cost_and_code(tmp_path):
    d = make_strategy(tmp_path, "edge_a")
    t = load_target(d, None)
    ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "c", workers=1)
    base = core._spec(ctx, t, "tune", t.defaults, "data", None, 0.0, "x")
    assert base.key() == core._spec(ctx, t, "tune", t.defaults, "data", None, 0.0, "另一個標籤").key()
    assert base.key() != core._spec(ctx, t, "tune", {**t.defaults, "entry_hour": 9}, "data", None, 0.0, "x").key()
    assert base.key() != core._spec(ctx, t, "tune", t.defaults, "data", None, 0.5, "x").key()
    assert base.key() != core._spec(ctx, t, "validate", t.defaults, "data", None, 0.0, "x").key()
    import dataclasses
    assert base.key() != dataclasses.replace(base, code_sha256="0" * 64).key()


def test_parallel_equals_serial(tmp_path, datasets):
    a = run(tmp_path / "s", datasets["edge"], codes=("edge_a", "edge_b"), workers=1)
    b = run(tmp_path / "p", datasets["edge"], codes=("edge_a", "edge_b"), workers=3)
    for c in ("edge_a", "edge_b"):
        assert _strip(a["records"][c]) == _strip(b["records"][c])


def test_frozen_defaults_untouched(tmp_path, datasets):
    from fx.stratgen.sheet import file_sha256, sheet_sha256
    root = tmp_path / "strategies"
    d = make_strategy(root, "edge_a")
    before = (sheet_sha256(d / "規則單.md"), file_sha256(d / "strategy.py"), (d / "凍結.json").read_bytes())
    run(tmp_path, datasets["edge"])
    assert (sheet_sha256(d / "規則單.md"), file_sha256(d / "strategy.py"), (d / "凍結.json").read_bytes()) == before
    assert load_target(d).defaults == {"entry_hour": 8, "stop_pips": 20.0, "hold": 1}


# ── 成績口徑 ─────────────────────────────────────────────
def test_metrics_weight_by_lots():
    spec = {"pip_size": 0.0001, "contract_size": 100000}
    res = {"trades": [{"pnl_pips": 10.0, "pnl_usd": 100.0, "size_factor": 1.0, "n_partials": 0},
                      {"pnl_pips": 10.0, "pnl_usd": 30.0, "size_factor": 0.3, "n_partials": 0},
                      {"pnl_pips": -5.0, "pnl_usd": -40.0, "size_factor": 1.0, "n_partials": 1}]}
    m = core.metrics(res, spec, 1.0)
    assert m["expectancy_pips"] == pytest.approx((10 + 3 - 4) / 3)
    assert m["expectancy_pips_unweighted"] == pytest.approx(5.0) and m["n_scaled"] == 1 and m["n_partial"] == 1
    assert core.metrics({"trades": []}, spec, 1.0)["expectancy_pips"] is None


# ── 相關性 ───────────────────────────────────────────────
def test_dedupe_keeps_more_robust_then_more_trades_then_name():
    idx = pd.RangeIndex(10)
    x = pd.Series(range(10), index=idx, dtype=float)
    y = pd.Series([0, 1, 0, 1, 0, 1, 0, 1, 0, 1], index=idx, dtype=float)
    series = {"a": x, "b": x * 2 + 1, "c": y, "d": x}
    cands = [{"code": "a", "ratio": 0.8, "n_trades": 200}, {"code": "b", "ratio": 1.0, "n_trades": 100},
             {"code": "c", "ratio": 0.75, "n_trades": 100}, {"code": "d", "ratio": 1.0, "n_trades": 100}]
    out, mat = dedupe(cands, series, 0.7)
    assert out["b"]["kept"] and out["c"]["kept"]           # b、d 並列：同比例同筆數 ⟹ 字母序 b 先
    assert out["d"] == {"kept": False, "with": "b", "corr": pytest.approx(1.0), "label": out["d"]["label"]}
    assert not out["a"]["kept"] and out["a"]["with"] == "b" and "與 b 高度相關" in out["a"]["label"]
    assert mat["a"]["c"] < 0.7


def test_all_with_correlation_end_to_end(tmp_path, datasets):
    root = tmp_path / "strategies"
    make_strategy(root, "draft_one", frozen=False)
    out = run(tmp_path, datasets["edge"], codes=("edge_b", "edge_a", "draft_one"), summary=True)
    s = json.loads((root / "_篩選總表.json").read_text(encoding="utf-8"))
    assert s["survivors"] == ["edge_a"] and s["strategies"]["edge_b"]["correlation"]["with"] == "edge_a"
    assert "未凍結" in s["strategies"]["draft_one"]["result"]
    assert s["groups"]["EURUSD"]["matrix"]["edge_a"]["edge_b"] == pytest.approx(1.0)
    rec_b = json.loads((root / "edge_b" / "篩選記錄.json").read_text(encoding="utf-8"))
    assert rec_b["correlation"]["kept"] is False and out["records"]["edge_a"]["correlation"]["kept"]


# ── 命令行 ───────────────────────────────────────────────
def test_cli_arguments():
    with pytest.raises(SystemExit, match="二者擇一"):
        cli.main(["screen"])
    with pytest.raises(SystemExit, match="二者擇一"):
        cli.main(["screen", "cz1", "--all"])
    with pytest.raises(SystemExit, match="不合法"):
        cli.main(["screen", "Bad-Code"])


def test_cli_screen_end_to_end(tmp_path, datasets, monkeypatch, capsys):
    from fx.strategies import loader
    root = tmp_path / "strategies"
    make_strategy(root, "edge_a")
    monkeypatch.setattr(loader, "STRATEGIES_DIR", root)
    real = core.make_ctx
    capture = core.submission_snapshot
    monkeypatch.setattr(core, "submission_snapshot", lambda: capture(cfg=CFG, segments=SEGS))
    monkeypatch.setattr(core, "make_ctx", lambda **kw: real(data_dir=datasets["edge"],
                                                             cache_dir=tmp_path / "cache", **kw))
    cli.main(["screen", "--all", "--workers", "1"])
    text = capsys.readouterr().out
    assert "五道門全部通過" in text and "相關性之後保留：edge_a" in text
    assert (root / "_篩選總表.json").is_file()


def _gate5_remote_failure(monkeypatch, exc_factory):
    """Fail the first remote gate-5 dispatch with ``exc_factory(spec)``; run everything else locally."""
    real = core.run_many
    monkeypatch.setattr("fx.screen.remote.preflight_validation", lambda worker, specs: None)
    calls = []

    def run_many(specs, **kwargs):
        if specs and not specs[0].cacheable:
            calls.append([s.code for s in specs])
            if len(calls) == 1:
                raise exc_factory(specs[0])
        with monkeypatch.context() as local:
            local.setenv("FX_SCREEN_WORKER", "local")
            return real(specs, **kwargs)

    monkeypatch.setattr(core, "run_many", run_many)
    monkeypatch.setenv("FX_SCREEN_WORKER", "test-host")
    return calls


def _not_started(spec):
    exc = RuntimeError("遠端工作站傳檔失敗：OSError")      # controller-side, before the launch
    exc.remote_not_started = (spec.code, spec.sheet_sha256, spec.code_sha256)
    return exc


def test_gate5_missing_prewarm_is_refused_before_creating_any_marker(tmp_path, datasets, monkeypatch):
    calls = _gate5_remote_failure(monkeypatch, _not_started)
    def missing(worker, specs):
        assert worker == "test-host" and len(specs) == 2
        assert all(not spec.cacheable for spec in specs)
        raise RuntimeError("工作站行情快取缺少")
    monkeypatch.setattr("fx.screen.remote.preflight_validation", missing)
    with pytest.raises(RuntimeError, match="工作站行情快取缺少"):
        run(tmp_path, datasets["edge"], codes=("edge_a", "edge_b"))
    assert not calls and not log_lines(tmp_path)
    for code in ("edge_a", "edge_b"):
        t = load_target(tmp_path / "strategies" / code)
        assert not core.validation_pending_path(tmp_path / "v.log", code, t.sheet_sha256, t.code_sha256).exists()


def test_gate5_marker_removed_only_with_proof_that_remote_never_started(tmp_path, datasets, monkeypatch):
    calls = _gate5_remote_failure(monkeypatch, _not_started)
    msgs = []
    with pytest.raises(RuntimeError, match="傳檔失敗"):
        run(tmp_path, datasets["edge"], msgs=msgs)
    target = load_target(tmp_path / "strategies" / "edge_a")
    marker = core.validation_pending_path(tmp_path / "v.log", target.code, target.sheet_sha256, target.code_sha256)
    assert not marker.exists() and not log_lines(tmp_path)
    assert any("確認未開始" in m for m in msgs)
    # No --rerun needed: the validation segment was never used.
    result = run(tmp_path, datasets["edge"])
    assert result["records"]["edge_a"]["gates"]["5"]["status"] == "pass"
    assert len(calls) == 2 and len(log_lines(tmp_path)) == 1 and not marker.exists()


def test_gate5_proof_never_removes_a_marker_this_run_did_not_create(tmp_path, datasets, monkeypatch):
    target = load_target(make_strategy(tmp_path / "strategies", "edge_a"))
    marker = core.validation_pending_path(tmp_path / "v.log", target.code, target.sheet_sha256, target.code_sha256)
    marker.parent.mkdir(parents=True)
    marker.touch()                                   # an earlier attempt whose outcome is unknown
    _gate5_remote_failure(monkeypatch, _not_started)
    with pytest.raises(RuntimeError, match="傳檔失敗"):
        run(tmp_path, datasets["edge"], rerun=True)
    assert marker.is_file()


def test_gate5_marker_kept_when_proof_names_another_strategy(tmp_path, datasets, monkeypatch):
    def other(spec):
        exc = RuntimeError("connection lost after launch")
        exc.remote_not_started = ("someone_else", spec.sheet_sha256, spec.code_sha256)
        return exc

    _gate5_remote_failure(monkeypatch, other)
    with pytest.raises(RuntimeError, match="connection lost"):
        run(tmp_path, datasets["edge"])
    target = load_target(tmp_path / "strategies" / "edge_a")
    assert core.validation_pending_path(tmp_path / "v.log", target.code, target.sheet_sha256,
                                        target.code_sha256).is_file()


def test_gate5_proof_removes_only_the_proven_strategy_in_a_batch(tmp_path, datasets, monkeypatch):
    def first_not_started(spec):
        return _not_started(spec)                    # proof names the first target only

    calls = _gate5_remote_failure(monkeypatch, first_not_started)
    with pytest.raises(RuntimeError, match="傳檔失敗"):
        run(tmp_path, datasets["edge"], codes=("edge_a", "edge_b"))
    assert calls == [["edge_a", "edge_b"]]
    markers = {}
    for code in ("edge_a", "edge_b"):
        t = load_target(tmp_path / "strategies" / code)
        markers[code] = core.validation_pending_path(tmp_path / "v.log", t.code, t.sheet_sha256, t.code_sha256)
    # The later target was (by run_many's current order) never sent, but its marker is kept anyway.
    assert not markers["edge_a"].exists() and markers["edge_b"].is_file()
    assert not log_lines(tmp_path)


def test_gate5_marker_kept_after_explicit_refusal_received_after_launch(tmp_path, datasets, monkeypatch):
    from fx.screen import remote

    def refused_after_launch(spec):
        error = remote.AdmissionRefused("工作站 test-host 拒絕開始篩選：工作站的計算名額正被其他任務佔用")
        error.reason = "slot_busy"                   # explicit code, but no pre-launch proof attached
        return error

    _gate5_remote_failure(monkeypatch, refused_after_launch)
    with pytest.raises(remote.AdmissionRefused):
        run(tmp_path, datasets["edge"])
    t = load_target(tmp_path / "strategies" / "edge_a")
    assert core.validation_pending_path(tmp_path / "v.log", t.code, t.sheet_sha256, t.code_sha256).is_file()
