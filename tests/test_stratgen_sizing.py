"""逐策略校驗倉位與舊收據相容性；所有寫入及策略執行使用臨時測試目錄。"""
import json
import re

import pytest

from fx import cli
from fx.backtest.costs import size_lots
from fx.data import config
from fx.strategies import loader
from fx.stratgen.freeze import FreezeRefused, freeze, freeze_eligibility
from fx.stratgen.lint import lint
from fx.stratgen.sample import sample
from fx.stratgen.sheet import SHEET_NAME, parse
from fx.stratgen.sizing import SizingError, effective_sizing, sheet_sizing, verification_sizing_issue
from fx.stratgen.verify import VerifyRefused, prepare, verify

from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, edit


def declare(directory, value):
    edit(directory, "| 版本 | 1 |", f"| 版本 | 1 |\n| 校驗基礎倉位 | {value} |")


def legacy(directory, rule, param="", declaration=None):
    basic = f"| 校驗基礎倉位 | {declaration} |\n" if declaration is not None else ""
    text = f"""## 基本信息
| 項目 | 內容 |
|---|---|
{basic}
## 倉位
{rule}
## 參數表
| 名稱 | 預設 | 允許範圍 | 含義 | 來源 |
|---|---|---|---|---|
{param}
"""
    path = directory / SHEET_NAME
    path.write_text(text, encoding="utf-8")
    return sheet_sizing(parse(path))


@pytest.mark.parametrize("value", ["", "risk_pct=nan", "risk_pct=inf", "risk_pct=0", "risk_pct=-2",
                                   "risk_pct=101", "risk_pct=2%", "fixed_lots=0", "fixed_lots=Infinity",
                                   "risk_pct=2; fixed_lots=0.10", "risk_pct=2 | fixed_lots=0.10"])
def test_lint_blocks_invalid_declaration_before_implementation(tmp_path, value):
    d = copy_demo(tmp_path)
    (d / "strategy.py").unlink()
    declare(d, value)
    rep = lint(d)
    assert not rep.has_code
    assert any(x.check == "S02" and "校驗基礎倉位" in x.msg and x.where for x in rep.errors)


@pytest.mark.parametrize("declaration", [None, "risk_pct=2", "平台預設"])
def test_conflicting_active_requirements_are_errors(tmp_path, declaration):
    rule = "- **P1**〔原文〕回測基礎倉位須設定為每筆風險佔帳戶權益的 2%。\n- **P2**〔原文〕回測固定為 0.10 手。"
    with pytest.raises(SizingError, match="相互矛盾"):
        legacy(tmp_path, rule, declaration=declaration)


def test_duplicate_field_is_rejected(tmp_path):
    d = copy_demo(tmp_path)
    declare(d, "平台預設")
    declare(d, "fixed_lots=0.1")
    assert any("只能有一列" in x.msg for x in lint(d).errors)


@pytest.mark.parametrize(("value", "detail"), [
    ("0.001", "低於最小手數"), ("0.015", "引擎會向下取整為 0.01 手"), ("9" * 308, "數值太大"),
])
def test_fixed_lots_must_be_executable_as_written_before_implementation(tmp_path, value, detail):
    d = copy_demo(tmp_path)
    (d / "strategy.py").unlink()
    declare(d, f"fixed_lots={value}")
    error = next(x for x in lint(d).errors if x.check == "S02")
    assert "EURUSD" in error.msg and detail in error.msg and error.where


def test_fixed_lots_allow_float_noise_and_check_injected_instrument_spec(tmp_path, run_args):
    d = copy_demo(tmp_path)
    declare(d, "fixed_lots=0.030000000000000002")
    assert lint(d).ok
    actual = prepare(d, **run_args).kwargs["sizing"]
    assert actual.lots == float("0.030000000000000002")
    assert size_lots(actual, run_args["spec"], 10000, 1.1, 1.0) == (0.03, None)
    spec = {**run_args["spec"], "min_lot": 0.05, "lot_step": 0.05}
    with pytest.raises(VerifyRefused, match="最小手數 0.05"):
        prepare(d, **{**run_args, "spec": spec})


@pytest.mark.parametrize(("rule", "param", "expected", "provenance"), [
    ("- **P1**〔原文〕回測基礎倉位使用每筆風險占開倉時帳戶權益 `risk_pct`% 的模式。",
     "| risk_pct | 2 | 固定 | 回測每筆交易的基礎帳戶風險百分比 | 〔原文〕 |",
     {"mode": "risk", "risk_pct": 2}, "P1〔原文〕／risk_pct〔原文〕"),
    ("- **P1**〔原文〕作者給初學者的單筆風險為資本的 1% 至 2%，兩端皆含。\n"
     "- **P2**〔AI補完〕回測基礎倉位須設定為每筆風險佔當前帳戶權益的 2%，各訊號使用完整基礎倉位。",
     "", {"mode": "risk", "risk_pct": 2}, "P2〔AI補完〕"),
    ("- **P1**〔原文〕單筆基礎風險按帳戶權益百分比設定，作者的單筆風險範圍見 `risk_pct`。\n"
     "- **P2**〔AI補完〕回測採每筆權益風險百分比模式，以 `risk_pct` 設定基礎倉位。",
     "| risk_pct | 2 | 1–2 | 回測的單筆基礎風險佔權益百分比，2 代表 2% | 〔AI補完〕 |",
     {"mode": "risk", "risk_pct": 2}, "P2〔AI補完〕／risk_pct〔AI補完〕"),
    ("- **P1**〔AI補完〕回測基礎倉位使用固定 `base_lots` 手，屬回測設定，不在策略內自行決定手數。",
     "| base_lots | 0.01 | 固定 | 基礎固定手數，僅回測設定 | 〔AI補完〕 |",
     {"mode": "fixed", "lots": 0.01}, "P1〔AI補完〕／base_lots〔AI補完〕"),
    ("- **P2**〔AI補完〕回測必需設定為每筆風險模式，基礎風險為帳戶權益的 `base_risk_pct`%，"
     "所有信號使用基礎倉位的 `position_factor`。",
     "| base_risk_pct | 0.5 | 固定 | 回測基礎倉位所需的每筆帳戶權益風險百分比 | 〔AI補完〕 |",
     {"mode": "risk", "risk_pct": 0.5}, "P2〔AI補完〕／base_risk_pct〔AI補完〕"),
])
def test_legacy_active_value_and_its_source(tmp_path, rule, param, expected, provenance):
    got = legacy(tmp_path, rule, param)
    assert got.as_record() == expected
    assert got.source == provenance


def test_ranges_signal_factors_internal_limits_and_leverage_leave_default(tmp_path):
    rule = """- **P1**〔原文〕作者建議單筆風險為資本的 1% 至 2%，未指定固定值。
- **P2**〔AI補完〕所有信號使用基礎倉位的 `entry_fraction`。
- **P3**〔原文〕策略內部每筆風險佔帳戶權益 6%，槓桿限制最高為 20 倍。
- **P4**〔原文〕每筆風險佔權益 3% 以內，槓桿上限為資本的 25%。
- **P5**〔原文〕已刪除。回測採固定 0.5 手。
- **P6**〔原文〕固定手數為 0.10 手與 0.20 手二選一。"""
    param = "| entry_fraction | 0.25 | 固定 | 每個信號的開倉比例 | 〔原文〕 |"
    assert legacy(tmp_path, rule, param) is None


def test_unitless_legacy_percentages_require_disambiguation(tmp_path):
    rule = "- **P1**〔原文〕回測基礎風險為帳戶權益的 0.02"
    with pytest.raises(SizingError, match="百分數或權益倍數"):
        legacy(tmp_path, rule)
    assert legacy(tmp_path, rule, declaration="risk_pct=2").value == 2
    assert legacy(tmp_path, rule + " 倍").value == 2
    assert legacy(tmp_path, rule + "%").value == 0.02


@pytest.mark.parametrize("unit", [" 倍", ""])
def test_fraction_and_declared_percentage_use_the_same_decimal_value(tmp_path, unit):
    rule = "- **P1**〔原文〕每筆風險佔權益的 0.011" + unit
    assert legacy(tmp_path, rule, declaration="risk_pct=1.1").as_record() == {"mode": "risk", "risk_pct": 1.1}
    with pytest.raises(SizingError):
        legacy(tmp_path, rule, declaration="risk_pct=1.11")


@pytest.mark.parametrize("meaning", ["策略內部每筆風險上限", "帳戶槓桿上限", "每個訊號使用的基礎倉位比例"])
def test_matching_only_a_parameter_name_does_not_set_base_risk(tmp_path, meaning):
    with pytest.raises(SizingError, match="有歧義"):
        legacy(tmp_path, "- **P1**〔原文〕每筆風險佔權益的 `setting`%。",
               f"| setting | 2 | 固定 | {meaning} | 〔原文〕 |")


@pytest.mark.parametrize("value", ["nan", "inf", "-2", "0"])
def test_bad_legacy_values_do_not_fall_back_to_platform(tmp_path, value):
    with pytest.raises(SizingError, match="無效"):
        legacy(tmp_path, "- **P1**〔原文〕每筆風險佔權益的 `risk_pct`%。",
               f"| risk_pct | {value} | 固定 | 基礎風險百分比 | 〔原文〕 |")


@pytest.fixture(scope="module")
def run_args():
    return {"start": "2024-03-05", "end": "2024-03-07",
            "m1": random_walk_m1(start="2024-03-04", days=4, seed=21),
            "segments": SYNTH_TUNE, "spec": config.symbol("EURUSD")}


@pytest.mark.parametrize(("declaration", "active", "display"), [
    ("risk_pct=2", {"mode": "risk", "risk_pct": 2}, "每筆風險 2.0%"),
    ("fixed_lots=0.10", {"mode": "fixed", "lots": 0.1}, "固定 0.1 手"),
    ("平台預設", {"mode": "risk", "risk_pct": 1}, "每筆風險 1.0%"),
])
def test_verify_and_sample_use_same_real_order_size_and_freeze_receipt(tmp_path, run_args, monkeypatch,
                                                                       declaration, active, display):
    d = copy_demo(tmp_path)
    declare(d, declaration)
    settings = config.settings()
    bt = {**settings["backtest"], "sizing": "risk", "risk_pct": 1.0}
    monkeypatch.setattr(config, "settings", lambda: {**settings, "backtest": bt})
    rec = verify(d, **run_args, progress=lambda _: None)
    assert rec["passed"] and rec["n_trades"] > 0 and rec["verification_sizing"] == active
    assert verification_sizing_issue(d, rec) is None
    path = sample(d, 2, **run_args)
    context = json.loads(path.with_suffix(".json").read_text())["platform_context"]
    assert context["verification_sizing"] == active and context["sizing"]["mode"] == active["mode"]
    assert context["verification_sizing_source"] == rec["verification_sizing_source"]
    text = path.read_text()
    assert display in text
    actual = {int(i): float(v) for i, v in
              re.findall(r"## 第 \d+ 筆（成交編號 (\d+)，.*?\n\| 手數 \| ([0-9.]+)", text, re.S)}
    required = sheet_sizing(parse(d / SHEET_NAME))
    assert bt["risk_pct"] == 1 and bt["sizing"] == "risk"
    for entry in context["sampled_entries"]:
        lots, reason = size_lots(effective_sizing(required, bt), context["instrument_spec"], entry["balance_before_entry"],
                                 entry["sizing_entry_price"], entry["initial_stop"])
        assert reason is None and lots == entry["base_lots"] == actual[entry["trade_id"]]
    assert freeze(d)["verification_sizing"] == active


@pytest.mark.parametrize("n_trades", [0, 7])
def test_retry_sample_and_cli_freeze_require_fresh_matching_sizing(tmp_path, run_args, monkeypatch, n_trades):
    d = copy_demo(tmp_path)
    monkeypatch.setattr(loader, "STRATEGIES_DIR", d.parent)
    declare(d, "risk_pct=2")
    rep = lint(d)
    stale = {"passed": True, "n_trades": n_trades, "sheet_sha256": rep.sheet_sha256, "code_sha256": rep.code_sha256,
             "data_range": {"start": "2024-03-05T00:00:00+00:00", "end": "2024-03-07T00:00:00+00:00"}}
    for metadata in ({}, {"verification_sizing": {"mode": "risk", "risk_pct": 1}}):
        record = {**stale, **metadata}
        (d / "校驗記錄.json").write_text(json.dumps(record))
        assert "重新校驗" in verification_sizing_issue(d, record)
        assert not freeze_eligibility(d)["eligible"]
        with pytest.raises(FreezeRefused, match="重新校驗"):
            freeze(d)
        with pytest.raises(SystemExit, match="重新校驗"):
            cli.main(["strategy", "freeze", d.name])
        with pytest.raises(VerifyRefused, match="重新校驗"):
            sample(d, n=1, **run_args)
        assert not (d / "抽查").exists()


def test_fresh_disk_receipt_cannot_be_combined_with_old_flow_approval(tmp_path):
    from fx.genflow import state
    d = copy_demo(tmp_path)
    declare(d, "fixed_lots=0.10")
    rep = lint(d)
    fresh = {"passed": True, "sheet_sha256": rep.sheet_sha256, "code_sha256": rep.code_sha256,
             "verification_sizing": {"mode": "fixed", "lots": 0.1}}
    (d / "校驗記錄.json").write_text(json.dumps(fresh))
    state.write(d, {"state": "freezable", "verify": {"passed": True, "n_trades": 0}, "review": {"skipped": True}})
    with pytest.raises(FreezeRefused, match="重新校驗"):
        freeze(d)
    assert not (d / "凍結.json").exists()


def test_already_frozen_version_does_not_acquire_a_new_retry_requirement(tmp_path):
    d = copy_demo(tmp_path)
    declare(d, "risk_pct=2")
    rep = lint(d)
    record = {"passed": True, "sheet_sha256": rep.sheet_sha256, "code_sha256": rep.code_sha256,
              "verification_sizing": {"mode": "risk", "risk_pct": 2}}
    (d / "校驗記錄.json").write_text(json.dumps(record))
    freeze(d)
    frozen = (d / "凍結.json").read_bytes()
    del record["verification_sizing"]
    (d / "校驗記錄.json").write_text(json.dumps(record))
    reasons = freeze_eligibility(d)["reasons"]
    assert len(reasons) == 1 and "不需要重複凍結" in reasons[0]
    assert (d / "凍結.json").read_bytes() == frozen


def test_legacy_default_receipts_and_active_only_settings(tmp_path, monkeypatch):
    d = copy_demo(tmp_path)
    assert verification_sizing_issue(d, {"passed": True}) is None
    declare(d, "平台預設")
    assert verification_sizing_issue(d, {"passed": True}) is None
    settings = config.settings()
    bt = dict(settings["backtest"], sizing="fixed", lots=0.15, risk_pct=3)
    monkeypatch.setattr(config, "settings", lambda: {**settings, "backtest": bt})
    assert verification_sizing_issue(d, {"verification_sizing": {"mode": "fixed", "lots": 0.15}}) is None
    assert verification_sizing_issue(d, {"verification_sizing": {"mode": "risk", "risk_pct": 3}})
    declare_value = "fixed_lots=0.15"
    edit(d, "| 校驗基礎倉位 | 平台預設 |", f"| 校驗基礎倉位 | {declare_value} |")
    assert verification_sizing_issue(d, {}) and verification_sizing_issue(d, {"verification_sizing": None})
    assert verification_sizing_issue(d, {"verification_sizing": {"mode": "fixed", "lots": True}})
    assert verification_sizing_issue(d, {"verification_sizing": {"mode": "fixed", "lots": float("nan")}})
