"""Preregistration uses frozen inputs, preserves Git state and admits only valid grids."""
import itertools
import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fx.operations import tune_registration as reg
from fx.operations.tune_batch import eval_constraint, load_manifest, preflight
from fx.stratgen.freeze import current_hashes


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def frozen(tmp_path, *, meaning="快線根數", bounds="2–18", provenance="原文", constraint="", checks=""):
    d = tmp_path / "strategies/probe"
    d.mkdir(parents=True)
    sheet = "\n".join([
        "# 登記測試", "## 基本信息", "| 項目 | 內容 |", "|---|---|", "| 品種 | EURUSD |",
        "## 參數表", "| 名稱 | 預設值 | 允許範圍 | 含義 | 出處 |", "|---|---|---|---|---|",
        "| other | 3 | 1–5 | 波幅 | 〔AI補完〕 |",
        f"| fast | 8 | {bounds} | {meaning} | 〔{provenance}〕 |",
        "| slow | 12 | 5–22 | 慢線根數 | 〔原文〕 |", "| rr | 2.0 | 1–4 | 止盈倍率 | 〔轉述〕 |",
        "| switch | true | false–true | 開關 | 〔AI補完〕 |", "| fixed | 3 | 固定 | 固定值 | 〔原文〕 |",
        *(["## 參數約束", constraint] if constraint else []), ""])
    (d / "規則單.md").write_text(sheet)
    (d / "strategy.py").write_text(
        'DEFAULTS = {"fast": 8, "slow": 12, "other": 3, "rr": 2.0, "switch": True, "fixed": 3}\n'
        "class Strategy:\n    def __init__(self, **params):\n        p = {**DEFAULTS, **params}\n"
        + ("        " + checks.replace("\n", "\n        ") + "\n" if checks else "")
        + '    def on_bar(self, ctx):\n        raise AssertionError("登記不能跑回測")\n')
    sh, cs = current_hashes(d)
    freeze = {"version": 1, "sheet_sha256": sh, "code_sha256": cs, "screen_v2": {"classification": "B"}}
    (d / "凍結.json").write_text(json.dumps({"current": freeze}))
    return d, freeze


def initial_commit(root):
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "add", "strategies")
    git(root, "commit", "-qm", "original")


def test_source_priority_and_grid_without_reading_scores(tmp_path):
    d, freeze = frozen(tmp_path)
    (d / "篩選記錄.json").write_text("invalid performance data")
    entry = reg.build_entry(d)
    assert entry["code_sha256"] == freeze["code_sha256"]
    assert entry["sheet_sha256"] == freeze["sheet_sha256"]
    assert entry["core"] == {"fast": [2, 8, 18], "slow": [5, 12, 22], "rr": [1, 2.0, 4]}
    assert entry["non_core_scan"] == {"other": [1, 3, 5]}
    assert entry["range_source"] == {"fast": "原文", "slow": "原文", "rr": "轉述", "other": "AI補完"}
    assert reg.build_entry(d) == entry


def test_numeric_codes_for_categorical_modes_are_not_tuned(tmp_path):
    d, _ = frozen(tmp_path, meaning="出場模式編號，2=追蹤、8=固定、18=反手")
    entry = reg.build_entry(d)
    assert "fast" not in entry["core"] and "fast" not in entry["non_core_scan"]
    assert not next(r for r in reg.sheet_parameters(d) if r["name"] == "fast")["adjustable"]


def tick_fixture(root, meaning, *, bounds="2.5–4.5", default=2.5, step=0.5, second_axis=None):
    directory, _ = frozen(root)
    rows = [f"| rr | {default} | {bounds} | {meaning} | 〔原文〕 |",
            f"| rr_step | {step} | 固定 | 止盈固定間距 | 〔原文〕 |"]
    defaults = {"rr": default, "rr_step": step}
    if second_axis:
        rows.append("| length | 2 | 1–3 | " + second_axis + " | 〔原文〕 |")
        defaults["length"] = 2
    sheet = directory / "規則單.md"
    sheet.write_text(sheet.read_text().split("| other |")[0] + "\n".join(rows) + "\n")
    (directory / "strategy.py").write_text(
        f"DEFAULTS = {defaults!r}\nclass Strategy:\n    def __init__(self, **params):\n"
        "        self.params = {**DEFAULTS, **params}\n    def on_bar(self, ctx):\n        pass\n")
    sh, cs = current_hashes(directory)
    freeze = {"version": 1, "sheet_sha256": sh, "code_sha256": cs, "screen_v2": {"classification": "B"}}
    (directory / "凍結.json").write_text(json.dumps({"current": freeze}))
    return directory, freeze


@pytest.mark.parametrize("meaning", ["限從下限起按 rr_step 遞增的值", "步長為 0.5", "每次加 0.5",
                                     "只接受數值 2.5、3、3.5、4 或 4.5"])
def test_new_registration_includes_each_explicit_tick_once(tmp_path, meaning):
    d, freeze = tick_fixture(tmp_path, meaning, second_axis="週期根數")
    initial_commit(tmp_path)
    path = reg.register(tmp_path, d, freeze)
    entry = load_manifest(path, tmp_path)[0]["strategies"][0]
    assert entry["core"] == {"rr": [2.5, 3.0, 3.5, 4.0, 4.5], "length": [1, 2, 3]}
    assert preflight(entry, strategies_dir=d.parent, repo_root=tmp_path)["core"] == entry["core"]
    assert reg.register(tmp_path, d, freeze) == path


@pytest.mark.parametrize("end,count", [(31, 32), (32, 3)])
def test_tick_budget_includes_baseline_without_enumerating_subsets(tmp_path, end, count):
    d, _ = tick_fixture(tmp_path, "步長 1", bounds=f"0–{end}", default=0, step=1)
    values = reg.build_entry(d)["core"]["rr"]
    assert len(values) == count and values[0] == 0 and values[-1] == end
    assert all(type(v) is int for v in values)


def test_unclear_upper_tick_and_off_tick_default_require_review(tmp_path):
    d, _ = tick_fixture(tmp_path / "upper", "步長 0.6")
    with pytest.raises(reg.TuneRegistrationError, match="請覆審"):
        reg.build_entry(d)
    d, _ = tick_fixture(tmp_path / "default", "步長 0.5", default=2.75)
    with pytest.raises(reg.TuneRegistrationError, match="預設"):
        reg.build_entry(d)


def test_decimal_steps_in_a_named_constraint_and_replay_of_old_grid(tmp_path):
    d, _ = tick_fixture(tmp_path, "止盈倍率", bounds="0.1–0.5", default=0.1, step=0.1)
    sheet = d / "規則單.md"
    sheet.write_text(sheet.read_text() + "## 參數約束\nrr 的步長為 rr_step\n")
    freeze = json.loads((d / "凍結.json").read_text())["current"]
    freeze["sheet_sha256"] = current_hashes(d)[0]
    (d / "凍結.json").write_text(json.dumps({"current": freeze}))
    initial_commit(tmp_path)
    assert reg.build_entry(d)["core"]["rr"] == [.1, .2, .3, .4, .5]
    path = reg.register(tmp_path, d, freeze, override={"core": {"rr": [.1, .3, .5]}})
    original = path.read_bytes()
    before = git(tmp_path, "rev-parse", "HEAD")
    assert reg.register(tmp_path, d, freeze) == path and path.read_bytes() == original
    assert git(tmp_path, "rev-parse", "HEAD") == before


def test_budget_applies_to_the_whole_core_product(tmp_path):
    d, _ = tick_fixture(tmp_path, "步長為 1", bounds="1–12", default=1, step=1, second_axis="週期根數")
    assert reg.build_entry(d)["core"] == {"rr": [1, 6, 12], "length": [1, 2, 3]}


def test_large_decimal_lattice_uses_legal_coarse_points_and_checks_overrides(tmp_path):
    d, _ = tick_fixture(tmp_path, "步長為 0.1", bounds="0–1000", default=0.0, step=0.1)
    entry = reg.build_entry(d)
    assert entry["core"] == {"rr": [0.0, 500.0, 1000.0]}
    expr, = entry["constraints"]
    assert len(expr) < 100 and eval_constraint(expr, {"rr": 123.4})
    assert not eval_constraint(expr, {"rr": 123.45})
    with pytest.raises(reg.TuneRegistrationError, match="不符合"):
        reg.build_entry(d, override={"core": {"rr": [0.0, 123.45]}})


@pytest.mark.parametrize(("constraint", "checks"), [
    ("fast 必須小於 slow", ""),
    ("", "if p['fast'] >= p['slow']:\n    raise ValueError('fast 必須小於 slow')"),
    ("", "self.short = int(p.get('fast', 8))\nlong = p['slow']\nif self.short >= long:\n    raise ValueError('週期順序')"),
])
def test_clear_constraints_select_a_valid_rectangular_grid(tmp_path, constraint, checks):
    d, _ = frozen(tmp_path, constraint=constraint, checks=checks)
    e = reg.build_entry(d)
    assert e["constraints"] and len(e["core"]["fast"]) >= 2 and len(e["core"]["slow"]) >= 2
    assert all(fast < slow for fast, slow in itertools.product(e["core"]["fast"], e["core"]["slow"]))
    initial_commit(tmp_path)
    assert preflight(e, strategies_dir=d.parent, repo_root=tmp_path)["core"] == e["core"]


def test_ambiguous_constraint_needs_an_explicit_valid_review(tmp_path):
    d, freeze = frozen(tmp_path, meaning="快線根數，須與 slow 成比例")
    with pytest.raises(reg.TuneRegistrationError, match="覆審"):
        reg.build_entry(d)
    override = {"core": {"fast": [5, 8], "slow": [12, 18]},
                "non_core_scan": {"rr": [1.0, 3.0], "other": [1, 5]}, "constraints": ["fast < slow"]}
    for patch in ({"constraints": []}, {"rules": {}}, {"constraints": ["unknown < fast"]},
                  {"core": {"fast": [6.5, 8], "slow": [12, 18]}},
                  {"core": {"fast": [8, 30], "slow": [12, 18]}},
                  {"non_core_scan": {"rr": [1.0, 3.0], "other": [1, 5], "switch": [True, False]}}):
        with pytest.raises(reg.TuneRegistrationError):
            reg.build_entry(d, override={**override, **patch})
    initial_commit(tmp_path)
    p = reg.register(tmp_path, d, freeze, override=override)
    manifest, _ = load_manifest(p, tmp_path)
    assert manifest["registration"] == "reviewed"
    assert manifest["strategies"][0]["constraints"] == ["fast < slow"]
    assert reg.register(tmp_path, d, freeze) == p
    with pytest.raises(reg.TuneRegistrationError, match="已登記"):
        reg.register(tmp_path, d, freeze, override={**override, "core": {"fast": [3, 8], "slow": [12, 18]}})


@pytest.mark.parametrize(("kw", "expected"), [
    ({"bounds": "依市況決定"}, "允許範圍"), ({"provenance": "待確認"}, "來源.*不明"),
    ({"checks": "if p['fast'] == 18:\n    raise ValueError('不在策略範圍')"}, "拒絕取值"),
])
def test_ambiguous_ranges_sources_and_implementation_disagreements_are_visible(tmp_path, kw, expected):
    d, _ = frozen(tmp_path, **kw)
    with pytest.raises(reg.TuneRegistrationError, match=expected) as exc:
        reg.build_entry(d)
    assert not isinstance(exc.value, reg.TuneRegistrationStorageError)
    row = next(r for r in reg.sheet_parameters(d) if r["name"] == "fast")
    assert row["raw_default"] == "8"
    if "checks" not in kw:
        assert not row["adjustable"] and row["issue"]


def test_register_with_parallel_callers_only_commits_the_manifest(tmp_path):
    d, freeze = frozen(tmp_path)
    initial_commit(tmp_path)
    change = tmp_path / "user.txt"
    change.write_text("staged")
    git(tmp_path, "add", "user.txt")
    change.write_text("working")
    before = git(tmp_path, "diff", "--cached", "--binary")
    with ThreadPoolExecutor(max_workers=3) as pool:
        paths = list(pool.map(lambda _: reg.register(tmp_path, d, freeze), range(3)))
    assert len(set(paths)) == 1
    assert git(tmp_path, "rev-list", "--count", "HEAD").strip() == b"2"
    assert git(tmp_path, "diff", "--cached", "--binary") == before and change.read_text() == "working"
    p = paths[0]
    assert git(tmp_path, "show", "--format=", "--name-only", "HEAD").decode().strip() == p.relative_to(tmp_path).as_posix()
    manifest, _ = load_manifest(p, tmp_path)
    assert manifest["workers"] == ["local", "windows-office", "windows-mt4"]
    assert manifest["rules"] == {"min_trades": 20, "min_fraction": .7, "radius": 2, "expand_ratio": .2}
    assert manifest["strategies"] == [reg.build_entry(d)]
    with pytest.raises(reg.TuneRegistrationStorageError, match="指紋"):
        reg.register(tmp_path, d, {**freeze, "sheet_sha256": "a" * 64})


def test_failure_before_commit_keeps_other_index_changes_and_retries(tmp_path):
    d, freeze = frozen(tmp_path)
    initial_commit(tmp_path)
    hook = tmp_path / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    (tmp_path / "operator.txt").write_text("pending")
    git(tmp_path, "add", "operator.txt")
    before = git(tmp_path, "diff", "--cached", "--binary")
    with pytest.raises(reg.TuneRegistrationStorageError, match="Git 登記失敗"):
        reg.register(tmp_path, d, freeze)
    assert git(tmp_path, "diff", "--cached", "--binary") == before
    assert not list((tmp_path / "docs/auto-tune").glob("*.json"))
    hook.unlink()
    path = reg.register(tmp_path, d, freeze)
    assert load_manifest(path, tmp_path)[0]["strategies"][0]["code"] == "probe"
    assert git(tmp_path, "diff", "--cached", "--binary") == before


def test_uncommitted_strategy_is_an_operational_hold(tmp_path):
    d, freeze = frozen(tmp_path)
    git(tmp_path, "init", "-q")
    with pytest.raises(reg.TuneRegistrationStorageError, match="Git HEAD"):
        reg.register(tmp_path, d, freeze)
    assert not (tmp_path / "docs/auto-tune").exists()


@pytest.mark.parametrize(("code", "axis", "bad"), [
    ("yt_cswc2wwbhhe_b1b1_i01", "trail_period", {"trail_period": 150}),
    ("yt_f61gtr_cave_2b8e_i01", "h4_swing_n", {"gap_min": 16, "gap_max": 15}),
    ("yt_frhe_ft4dvo_6614_i03", None, None),
])
def test_frozen_production_rule_sheets(tmp_path, code, axis, bad):
    original = Path(__file__).resolve().parents[1] / "strategies" / code
    d = tmp_path / code
    d.mkdir()
    for name in ("規則單.md", "strategy.py", "凍結.json"):
        shutil.copyfile(original / name, d / name)
    if axis is None:
        # 2026-12-08 裁定：沒有可調數值參數不滯留，登記為空網格，只以凍結預設值回測一次。
        e = reg.build_entry(d)
        assert (e["core"], e["non_core_scan"], e["constraints"], e["range_source"]) == ({}, {}, [], {})
        assert not any(row["adjustable"] for row in reg.sheet_parameters(d))
        with pytest.raises(reg.TuneRegistrationError, match="不接受人工網格"):
            reg.build_entry(d, override={"core": {}, "non_core_scan": {}, "constraints": []})
    else:
        e = reg.build_entry(d)
        assert axis in e["core"]
        defaults = {r["name"]: r["default"] for r in reg.sheet_parameters(d)}
        assert not all(eval_constraint(expr, {**defaults, **bad}) for expr in e["constraints"])


def fixed_only(tmp_path):
    """參數表只有固定值與開關：沒有可調數值參數。"""
    d = tmp_path / "strategies/probe"
    d.mkdir(parents=True)
    (d / "規則單.md").write_text("\n".join([
        "# 登記測試", "## 基本信息", "| 項目 | 內容 |", "|---|---|", "| 品種 | EURUSD |",
        "## 參數表", "| 名稱 | 預設值 | 允許範圍 | 含義 | 出處 |", "|---|---|---|---|---|",
        "| switch | true | false–true | 開關 | 〔AI補完〕 |", "| fixed | 3 | 固定 | 固定值 | 〔原文〕 |",
        "| mode | 2 | 1–3 | 出場模式編號，1=追蹤、2=固定、3=反手 | 〔原文〕 |", ""]))
    (d / "strategy.py").write_text(
        'DEFAULTS = {"switch": True, "fixed": 3, "mode": 2}\n'
        "class Strategy:\n    def __init__(self, **params):\n        self.p = {**DEFAULTS, **params}\n"
        '    def on_bar(self, ctx):\n        raise AssertionError("登記不能跑回測")\n')
    sh, cs = current_hashes(d)
    freeze = {"version": 1, "sheet_sha256": sh, "code_sha256": cs, "screen_v2": {"classification": "B"}}
    (d / "凍結.json").write_text(json.dumps({"current": freeze}))
    return d, freeze


def test_fixed_parameters_register_an_empty_grid_that_runs_the_frozen_defaults(tmp_path):
    from fx.operations.tune_batch import validate_manifest

    d, freeze = fixed_only(tmp_path)
    assert not any(r["adjustable"] for r in reg.sheet_parameters(d))
    entry = reg.build_entry(d)
    assert (entry["core"], entry["non_core_scan"], entry["constraints"], entry["range_source"]) == ({}, {}, [], {})
    assert entry["sheet_sha256"] == freeze["sheet_sha256"] and entry["symbol"] == "EURUSD"
    with pytest.raises(reg.TuneRegistrationError, match="不接受人工網格"):
        reg.build_entry(d, override={"core": {"fixed": [3, 4]}})
    initial_commit(tmp_path)
    path = reg.register(tmp_path, d, freeze)
    manifest, _ = load_manifest(path, tmp_path)
    validate_manifest(manifest)
    assert manifest["strategies"] == [entry]
    assert "無可調數值參數" in manifest["selection_policy"] and manifest["registration"] == "automatic"
    info = preflight(entry, strategies_dir=d.parent, repo_root=tmp_path)
    assert info["core"] == {} and info["defaults"] == {}
    assert reg.register(tmp_path, d, freeze) == path


def test_fixed_parameters_still_need_a_constructor_that_accepts_the_defaults(tmp_path):
    d, _ = fixed_only(tmp_path)
    code = d / "strategy.py"
    code.write_text(code.read_text().replace("self.p = {**DEFAULTS, **params}", 'raise ValueError("壞")'))
    sh, cs = current_hashes(d)
    (d / "凍結.json").write_text(json.dumps({"current": {"version": 1, "sheet_sha256": sh, "code_sha256": cs,
                                                         "screen_v2": {"classification": "B"}}}))
    with pytest.raises(reg.TuneRegistrationError, match="拒絕取值"):
        reg.build_entry(d)
