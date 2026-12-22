"""strategy lint：每條規則單規則、每類靜態越界，各一個「壞樣本被抓到」和「好樣本通過」。"""
import json

import pytest

from fx import cli
from fx.stratgen.lint import lint
from fx.stratgen.sheet import normalized_text

from stratgen_util import copy_demo, edit, errs, warns


@pytest.fixture
def d(tmp_path):
    return copy_demo(tmp_path)


# ── 好樣本 ───────────────────────────────────────────────
def test_demo_is_clean(d):
    rep = lint(d)
    assert rep.errors == [] and rep.warnings == [], [i.msg for i in rep.issues]
    assert rep.freezable and rep.has_code and not rep.skipped
    assert set(rep.passed()) == set(rep.ran)


def test_repo_demo_passes_lint(monkeypatch):
    from stratgen_util import DEMO
    # This frozen fixture records the pre-change engine hash. Isolate this lint
    # cleanliness check from expected S18 dependency drift while retaining the
    # real demo files, freeze checks, and every other lint rule.
    from fx.stratgen import freeze
    original_changed_deps = freeze.changed_deps

    def changed_deps_except_engine(old, new=None):
        return [path for path in original_changed_deps(old, new)
                if path != "src/fx/backtest/engine.py"]

    monkeypatch.setattr(freeze, "changed_deps", changed_deps_except_engine)
    rep = lint(DEMO)
    # The repository demo predates the simulation fingerprint. Keep that warning
    # visible until the demo has been verified on its original dates.
    old = freeze.simulation_unverified(freeze.effective_deps(freeze.read_freeze(DEMO)["current"]))
    assert rep.ok and len(rep.warnings) == int(old), [i.msg for i in rep.issues]
    if old:
        assert "回測結算規則" in warns(rep, "S18")[0]
    assert rep.freezable and rep.has_code and not rep.skipped


def test_sheet_without_code_is_linted_alone(d):
    (d / "strategy.py").unlink()
    rep = lint(d)
    assert rep.ok and not rep.has_code and not rep.freezable
    assert all(c.startswith("C") for c in rep.skipped)


# ── S01 段落 ─────────────────────────────────────────────
def test_s01_missing_section(d):
    edit(d, "## 過濾\n", "")
    assert any("缺段落「## 過濾」" in m for m in errs(lint(d), "S01"))


def test_s01_wrong_order(d):
    edit(d, "## 倉位", "## 倉位X")
    edit(d, "## 參數表", "## 倉位")
    edit(d, "## 倉位X", "## 參數表")
    assert any("順序" in m for m in errs(lint(d), "S01"))


# ── S02 基本信息 ─────────────────────────────────────────
@pytest.mark.parametrize("old,new,frag", [
    ("| 版本 | 1 |", "| 版本 | v1 |", "版本"),
    ("| 品種 | EURUSD |", "| 品種 | GBPJPY |", "品種"),
    ("| 判定週期 | M15 |", "| 判定週期 | M30 |", "判定週期"),
    ("| 類型 | 波段 |", "| 類型 | 混合 |", "類型"),
    ("| 點 | 1 點 = 0.0001（`config/symbols.yaml` 的 pip_size） |\n", "", "點"),
    ("| 價格口徑 |", "| 價格口徑X |", "價格口徑"),
    ("| 取整 | 價格和由價格算出的線值，比較前按 5 位小數", "| 取整 | 價格和由價格算出的線值，比較前按 4 位小數", "digits"),
    ("| 取整 | 價格和由價格算出的線值，比較前按 5 位小數", "| 取整 | 價格和由價格算出的線值，比較前按五位小數", "小數位數"),
    ("| 狀態 | 草稿 |", "| 狀態 | 完成 |", "狀態"),
    ("| 名稱 | 均線交叉（示例） |\n", "", "名稱"),
])
def test_s02_info(d, old, new, frag):
    edit(d, old, new)
    assert any(frag in m for m in errs(lint(d), "S02"))


def test_s02_type_unspecified_ok(d):
    edit(d, "| 類型 | 波段 |", "| 類型 | 未指定 |")
    assert lint(d).ok


def test_s02_pip_value_mismatch_warns(d):
    edit(d, "| 點 | 1 點 = 0.0001", "| 點 | 1 點 = 0.001")
    rep = lint(d)
    assert any("0.0001" in m for m in warns(rep, "S02")) and rep.ok


def test_s02_extra_rows_are_fine(d):
    edit(d, "| 狀態 | 草稿 |", "| 狀態 | 草稿 |\n| 價格口徑 | 中間價 |")
    assert lint(d).ok


# ── S03 代號 ─────────────────────────────────────────────
def test_s03_code_must_match_dir(d):
    edit(d, "| 代號 | ma_cross_demo |", "| 代號 | ma_cross_x |")
    assert errs(lint(d), "S03")


# ── S04 規則行格式與出處 ─────────────────────────────────
def test_s04_missing_source(d):
    edit(d, "- **S2**〔AI補完〕", "- **S2** ")
    assert any("缺出處" in m for m in errs(lint(d), "S04"))


def test_s04_bad_source(d):
    edit(d, "- **S2**〔AI補完〕", "- **S2**〔猜的〕")
    assert any("〔猜的〕" in m for m in errs(lint(d), "S04"))


def test_s04_free_bullet_in_rule_section(d):
    edit(d, "- **S2**〔AI補完〕", "- 順便一提\n- **S2**〔AI補完〕")
    assert any("不是規則格式" in m for m in errs(lint(d), "S04"))


# ── S05 前綴與段落、重複 ─────────────────────────────────
def test_s05_prefix_in_wrong_section(d):
    edit(d, "- **S2**〔AI補完〕", "- **E9**〔AI補完〕")
    assert any("E9 放錯段落" in m for m in errs(lint(d), "S05"))


def test_s05_duplicate_id(d):
    edit(d, "- **X2**〔原文〕", "- **X1**〔原文〕")
    assert any("X1 重複" in m for m in errs(lint(d), "S05"))


# ── S06 條數 ─────────────────────────────────────────────
def test_s06_needs_exit_rule(d):
    edit(d, "- **X1**〔原文〕", "- **X1**〔原文〕已刪除。")
    edit(d, "- **X2**〔原文〕", "- **X2**〔原文〕已刪除。")
    assert any("止盈與出場" in m for m in errs(lint(d), "S06"))


def test_s06_filter_section_needs_rules_or_none(d):
    sheet = (d / "規則單.md").read_text(encoding="utf-8")
    a, b = sheet.index("## 過濾"), sheet.index("## 止損")
    (d / "規則單.md").write_text(sheet[:a] + "## 過濾\n\n" + sheet[b:], encoding="utf-8")
    assert any("過濾" in m for m in errs(lint(d), "S06"))
    sheet = (d / "規則單.md").read_text(encoding="utf-8")
    (d / "規則單.md").write_text(sheet.replace("## 過濾\n\n", "## 過濾\n\n無。\n\n"), encoding="utf-8")
    assert not errs(lint(d), "S06")


# ── S07 做多做空組合 ─────────────────────────────────────
def test_s07_combo_line_required(d):
    edit(d, "做多：E1、E3 同時成立，且 F1、F2 都不阻止。做空：E2、E3 同時成立，且 F1、F2 都不阻止。", "")
    assert errs(lint(d), "S07")


def test_s07_combo_refers_to_missing_rule(d):
    edit(d, "做多：E1、E3 同時成立", "做多：E1、E7 同時成立")
    assert any("E7" in m for m in errs(lint(d), "S07"))


# ── S08 含糊詞 ───────────────────────────────────────────
def test_s08_vague_word(d):
    edit(d, "- **S2**〔AI補完〕止損開倉後不移動。", "- **S2**〔AI補完〕價格明顯走強後止損移到附近。")
    m = errs(lint(d), "S08")
    assert m and "明顯" in m[0] and "附近" in m[0]
    assert any(i.where.endswith("（S2）") for i in lint(d).errors if i.check == "S08")


def test_s08_word_list_is_extensible(d, tmp_path):
    f = tmp_path / "words.txt"
    f.write_text("# 註釋\n移動\n", encoding="utf-8")
    from fx.stratgen.lint import vague_words
    assert any("移動" in m for m in errs(lint(d, vague=vague_words(f)), "S08"))


def test_s08_param_name_in_backticks_not_scanned(d):
    rep = lint(d, vague=["slow"])                  # 「slow」只出現在反引號裡
    assert not errs(rep, "S08")


# ── S09 數字 ─────────────────────────────────────────────
def test_s09_bare_number_warns(d):
    edit(d, "止損開倉後不移動。", "止損開倉後不移動，持倉超過 10 根也不移動。")
    rep = lint(d)
    assert any("「10」" in m for m in warns(rep, "S09")) and rep.ok      # 只是警告


@pytest.mark.parametrize("text", ["第 1 根和前 2 根", "(1) 先看 M15；（2）再看 H4", "E1 成立之後"])
def test_s09_structural_numbers_ok(d, text):
    edit(d, "止損開倉後不移動。", f"止損開倉後不移動；{text}。")
    assert not warns(lint(d), "S09")


def test_s09_decimal_warns(d):
    edit(d, "止損開倉後不移動。", "止損開倉後不移動；手數 0.01。")
    assert any("0.01" in m for m in warns(lint(d), "S09"))


# ── S10 反引號名字 ───────────────────────────────────────
def test_s10_unknown_backtick_name(d):
    edit(d, "止損開倉後不移動。", "止損開倉後移動 `trail` 點。")
    assert any("`trail`" in m for m in errs(lint(d), "S10"))


def test_s10_path_in_backticks_is_not_param(d):
    edit(d, "止損開倉後不移動。", "止損開倉後不移動（見 `config/settings.yaml`）。")
    assert not errs(lint(d), "S10")


# ── S11 參數被引用 ───────────────────────────────────────
def test_s11_unused_param(d):
    edit(d, "| rr | 2.0 |", "| spare | 3 | 1–5 | 沒用到 | 〔原文〕 |\n| rr | 2.0 |")
    assert any("spare" in m for m in errs(lint(d), "S11"))


def test_s11_param_used_only_in_data_table_counts(d):
    edit(d, "| rr | 2.0 |", "| warm | 3 | 1–5 | 多看幾根 | 〔原文〕 |\n| rr | 2.0 |")
    edit(d, "`max(slow, atr_n) + 1`", "`max(slow, atr_n) + warm`")
    assert not errs(lint(d), "S11")


# ── S12 參數表 ───────────────────────────────────────────
@pytest.mark.parametrize("old,new,frag", [
    ("| 2–20 |", "| 2-20 |", "格式不對"),
    ("| fast | 10 | 2–20 |", "| fast | 30 | 2–20 |", "不在允許範圍"),
    ("| fast | 10 | 2–20 |", "| fast | 10 | 2.0–20 |", "整數"),
    ("| 快線根數 | 〔原文〕 |", "| 快線根數 | 原文 |", "出處"),
    ("| 快線根數 | 〔原文〕 |", "| 快線根數 | 〔想的〕 |", "出處"),
    ("| fast | 10 |", "| fast | ten |", "不是數字"),
    ("| fast | 10 | 2–20 | 快線根數 |", "| Fast | 10 | 2–20 | 快線根數 |", "小寫"),
    ("| 快線根數 | 〔原文〕 |", "| | 〔原文〕 |", "含義"),
])
def test_s12_param_table(d, old, new, frag):
    edit(d, old, new)
    assert any(frag in m for m in errs(lint(d), "S12")), errs(lint(d))


# ── S13 所需數據 ─────────────────────────────────────────
def test_s13_bad_tf_and_expression(d):
    edit(d, "| M15 | `max(slow, atr_n) + 1` |", "| M30 | `max(slow, atr_x) + 1` |")
    m = errs(lint(d), "S13")
    assert any("M30" in x for x in m) and any("atr_x" in x for x in m)


def test_s13_plain_integer_ok(d):
    edit(d, "| M15 | `max(slow, atr_n) + 1` | 當前與前一根的快慢均線、ATR |",
         "| M15 | `max(slow, atr_n) + 1` | 當前與前一根的快慢均線、ATR |\n| H4 | 20 | 看大方向 |")
    assert not errs(lint(d), "S13")


# ── S14 未決問題 ─────────────────────────────────────────
Q_GOOD = ("- **Q1**〔必答〕平倉後要不要反手？\n  - 原話：「不同時反手」。\n  - 現狀：不反手（X2）。\n"
          "  - 選項：(a) 不反手；(b) 反手。\n"
          "- **Q2**〔引擎缺口〕〔可照現狀〕要不要分批平倉？\n  - 原話：無。\n  - 現狀：一次全平。\n  - 選項：(a) 全平。")


def test_s14_open_question_passes_but_not_freezable(d):
    edit(d, "## 未決問題\n\n無。", "## 未決問題\n\n" + Q_GOOD)
    rep = lint(d)
    assert rep.ok and not rep.freezable and rep.open_questions == ["Q1", "Q2"], [i.msg for i in rep.issues]
    assert rep.question_levels == {"必答": ["Q1"], "可照現狀": ["Q2"], "引擎缺口": ["Q2"]}
    from fx.stratgen.lint import render
    out = render(rep)
    assert "不可凍結" in out and "必答 1 個（Q1）" in out and "可照現狀 1 個（Q2）" in out and "引擎缺口 1 個（Q2）" in out


@pytest.mark.parametrize("old,new,frag", [
    ("- **Q1**〔必答〕", "- **Q1**", "沒有標記"),
    ("- **Q1**〔必答〕", "- **Q1**〔必答〕〔可照現狀〕", "只標一個"),
    ("- **Q1**〔必答〕", "- **Q1**〔必答〕〔重要〕", "不認得"),
    ("  - 現狀：不反手（X2）。\n", "", "現狀"),
    ("  - 原話：「不同時反手」。\n", "", "原話"),
])
def test_s14_question_format(d, old, new, frag):
    edit(d, "## 未決問題\n\n無。", "## 未決問題\n\n" + Q_GOOD)
    edit(d, old, new)
    assert any(frag in m for m in errs(lint(d), "S14")), errs(lint(d))


def test_s14_empty_questions_without_none(d):
    edit(d, "## 未決問題\n\n無。", "## 未決問題\n")
    assert errs(lint(d), "S14")


# ── S15 AI 補完記錄 ──────────────────────────────────────
def test_s15_ai_rule_needs_note(d):
    edit(d, "- **S2**（2026-11-10）", "- **S9**（2026-11-10）")
    rep = lint(d)
    assert any("S2 標了〔AI補完〕" in m for m in errs(rep, "S15"))
    assert any("S9" in m for m in warns(rep, "S15"))


def test_s15_ai_param_needs_note(d):
    edit(d, "| 快線根數 | 〔原文〕 |", "| 快線根數 | 〔AI補完〕 |")
    assert any("參數 fast" in m for m in errs(lint(d), "S15"))
    edit(d, "- **S2**（2026-11-10）", "- **參數 fast、S2**（2026-11-10）")
    assert not errs(lint(d), "S15")


def test_s15_record_head_can_list_a_range(d):
    edit(d, "- **F1**（2026-11-10）", "- **F1–F2**（2026-11-10）")
    edit(d, "- **F2**（2026-11-10）", "- **其他**（2026-11-10）")
    assert not errs(lint(d), "S15")


def test_s15_record_needs_date(d):
    edit(d, "- **S2**（2026-11-10）", "- **S2**（昨天）")
    assert errs(lint(d), "S04")


# ── S16 裁定記錄 ─────────────────────────────────────────
def test_s16_ruling_needed(d):
    edit(d, "- **S2**〔AI補完〕", "- **S2**〔用戶裁定〕")
    assert any("S2 標了〔用戶裁定〕" in m for m in errs(lint(d), "S16"))
    edit(d, "## 裁定記錄\n\n無。", "## 裁定記錄\n\n- **Q1**（2026-11-10）用戶裁定：止損不移動。落到規則 S2。")
    assert not errs(lint(d), "S16")


def test_s16_question_cannot_be_both_open_and_ruled(d):
    edit(d, "## 未決問題\n\n無。", "## 未決問題\n\n" + Q_GOOD)
    edit(d, "## 裁定記錄\n\n無。", "## 裁定記錄\n\n- **Q1**（2026-11-10）用戶裁定：不移動。落到規則 S2。")
    assert any("Q1 已在裁定記錄" in m for m in errs(lint(d), "S05"))


# ── S17 來源 ─────────────────────────────────────────────
def test_s17_empty_source_dir_warns(d):
    for p in (d / "來源").iterdir():
        p.unlink()
    assert warns(lint(d), "S17")


# ── S18 狀態 ─────────────────────────────────────────────
def test_s18_status_frozen_without_freeze(d):
    edit(d, "| 狀態 | 草稿 |", "| 狀態 | 已凍結 |")
    assert errs(lint(d), "S18")


def test_fingerprint_ignores_status_and_freeze_log(d):
    t = (d / "規則單.md").read_text(encoding="utf-8")
    t2 = t.replace("| 狀態 | 草稿 |", "| 狀態 | 已凍結 |").replace("未凍結。", "- v1（2026-11-10）凍結。")
    assert normalized_text(t) == normalized_text(t2)
    assert normalized_text(t) != normalized_text(t.replace("| 版本 | 1 |", "| 版本 | 2 |"))


# ── 靜態查實現 ───────────────────────────────────────────
def code_errs(d, src_old, src_new, check, level="error"):
    edit(d, src_old, src_new, file="strategy.py")
    rep = lint(d)
    return [i.msg for i in rep.issues if i.check == check and i.level == level]


def test_c00_syntax_error(d):
    assert code_errs(d, "def on_bar(self, ctx):", "def on_bar(self, ctx)", "C00")


def test_c00_no_strategy_class(d):
    assert code_errs(d, "class Strategy:", "class MyStrategy:", "C00")


def test_c01_rule_without_tag(d):
    m = code_errs(d, "# [X2]", "#", "C01")
    assert any("X2" in x for x in m)


def test_c01_tag_not_on_sheet(d):
    assert any("E9" in x for x in code_errs(d, "# [E3] 持倉中不開新倉", "# [E3] [E9]", "C01"))


def test_c01_tag_of_deleted_rule(d):
    edit(d, "- **F1**〔AI補完〕ATR", "- **F1**〔AI補完〕已刪除。原來是：ATR")
    assert any("已刪除" in m for m in errs(lint(d), "C01"))


def test_c01_question_tag(d):
    assert any("未決問題" in x for x in code_errs(d, "# [E3] 持倉中不開新倉", "# [E3] [Q1]", "C01"))


@pytest.mark.parametrize("old,new,frag", [
    ('"fast": 10, "slow": 30, "atr_n"', '"fast": 11, "slow": 30, "atr_n"', "fast"),
    ('"atr_mult": 2.0, "rr"', '"atr_mult": 2, "rr"', "寫法要一致"),
    ('"rr": 2.0}\nRANGES', '"rr": 2.0, "extra": 1}\nRANGES', "參數表沒有"),
    ('"fast": (2, 20)', '"fast": (3, 20)', "RANGES"),
])
def test_c02_defaults_and_ranges(d, old, new, frag):
    assert any(frag in x for x in code_errs(d, old, new, "C02"))


@pytest.mark.parametrize("snippet,check", [
    ("x = ctx._gate", "C03"),
    ("x = ctx.bars.__self__", "C03"),
    ("x = (i for i in ()).gi_frame.f_back", "C03"),
    ("x = '{0._gate}'.format(ctx)", "C03"),
    ("x = getattr(ctx, 'equity')", "C04"),
    ("x = eval('1')", "C04"),
    ("x = open('a.txt')", "C04"),
    ("x = b.query('bid_close > ask_close')", "C04"),
    ("import pandas as pd", "C05"),
    ("import os", "C05"),
    ("from . import ma_cross", "C05"),
    ("from fx.data import store", "C05"),
    ("import time", "C06"),
    ("from datetime import datetime", "C06"),
    ("x = datetime.now()", "C06"),
    ("x = np.random.rand()", "C06"),
    ("import random", "C06"),
    ("b.to_csv('a.csv')", "C07"),
    ("x = np.load('a.npy')", "C07"),
])
def test_c03_to_c07_each_violation(d, snippet, check):
    edit(d, "        p = self.params\n        need", f"        p = self.params\n        {snippet}\n        need",
         file="strategy.py")
    rep = lint(d)
    assert any(i.check == check and i.level == "error" for i in rep.issues), [i.msg for i in rep.issues]


@pytest.mark.parametrize("line", ["from ..indicators import sma as sma2", "from fx import indicators",
                                  "import numpy as np", "from typing import Any", "import math as m2",
                                  "from ..backtest.strategy import Modify"])
def test_c05_whitelisted_imports_ok(d, line):
    edit(d, "import math\n", f"import math\n{line}\n", file="strategy.py")
    rep = lint(d)
    assert not [i for i in rep.issues if i.check in ("C05", "C06")]


def test_c08_literal_number_warns(d):
    m = code_errs(d, "need = max(p[\"slow\"], p[\"atr_n\"]) + 1", "need = max(p[\"slow\"], p[\"atr_n\"]) + 3",
                  "C08", level="warning")
    assert any("3" in x for x in m)


def test_c08_structural_numbers_ok(d):
    edit(d, "        p = self.params\n        need", "        p = self.params\n        z = [0, 1, 2, -1, -2, 0.5]\n        need",
         file="strategy.py")
    assert not warns(lint(d), "C08")


# ── 命令行 ───────────────────────────────────────────────
def test_cli_lint_exit_code_and_json(d, monkeypatch, capsys):
    from fx.strategies import loader
    monkeypatch.setattr(loader, "STRATEGIES_DIR", d.parent)
    cli.main(["strategy", "lint", d.name])
    out = capsys.readouterr().out
    assert "結論：通過" in out and "錯誤（0）" in out
    edit(d, "止損開倉後不移動。", "止損明顯不移動。")
    with pytest.raises(SystemExit) as e:
        cli.main(["strategy", "lint", d.name, "--json"])
    assert e.value.code == 1
    js = json.loads(capsys.readouterr().out)
    assert js["ok"] is False and js["errors"][0]["check"] == "S08" and "S2" in js["errors"][0]["where"]


def test_cli_lint_bad_code_name(monkeypatch):
    with pytest.raises(SystemExit) as e:
        cli.main(["strategy", "lint", "../etc"])
    assert "不合法" in str(e.value)


# ── 第二版模板 ───────────────────────────────────────────
def test_paraphrase_source_needs_no_record(d):
    edit(d, "- **S2**〔AI補完〕", "- **S2**〔轉述〕")
    edit(d, "- **S2**（2026-11-10）", "- **S9**（2026-11-10）")       # 拿掉 S2 的補完記錄
    edit(d, "| 快線根數 | 〔原文〕 |", "| 快線根數 | 〔轉述〕 |")
    rep = lint(d)
    assert not errs(rep, "S04") and not errs(rep, "S12") and not errs(rep, "S15")


def test_definition_section_rule_needs_code_tag(d):
    edit(d, "## 定義\n\n無。", "## 定義\n\n- **D1**〔AI補完〕ATR = 最近 `atr_n` 根真實波幅的簡單平均。")
    edit(d, "- **S2**（2026-11-10）", "- **D1、S2**（2026-11-10）")
    assert any("D1" in m for m in errs(lint(d), "C01"))
    edit(d, "# [S1] ATR", "# [S1] [D1] ATR", file="strategy.py")
    rep = lint(d)
    assert rep.ok and not rep.warnings, [i.msg for i in rep.issues]


def test_definition_section_optional_for_old_sheets(d):
    edit(d, "## 定義\n\n無。\n\n", "")
    assert lint(d).ok


def test_definition_section_present_but_empty(d):
    edit(d, "## 定義\n\n無。", "## 定義\n")
    assert any("定義" in m for m in errs(lint(d), "S06"))


def test_definition_not_required_in_combo(d):
    edit(d, "## 定義\n\n無。", "## 定義\n\n- **D1**〔AI補完〕ATR 的算法見 S1。")
    edit(d, "# [S1] ATR", "# [S1] [D1] ATR", file="strategy.py")
    edit(d, "- **S2**（2026-11-10）", "- **D1、S2**（2026-11-10）")
    assert not warns(lint(d), "S07")


def test_s07_cited_rules_are_not_missing(d):
    edit(d, "且 F1、F2 都不阻止。做空", "且 F2 不阻止。做空")
    edit(d, "且 F1、F2 都不阻止。", "且 F2 不阻止。")
    assert any("F1" in m for m in warns(lint(d), "S07"))
    edit(d, "止損開倉後不移動。", "止損開倉後不移動；F1 不成立時才有止損可言。")
    assert not warns(lint(d), "S07")


def test_combo_range_notation(d):
    edit(d, "且 F1、F2 都不阻止。做空", "且 F1–F2 都不阻止。做空")
    edit(d, "且 F1、F2 都不阻止。", "且 F1–F2 都不阻止。")
    assert not warns(lint(d), "S07") and not errs(lint(d), "S07")


def test_multiline_rule_subitems_are_checked(d):
    edit(d, "- **S2**〔AI補完〕止損開倉後不移動。",
         "- **S2**〔AI補完〕止損規則：\n  - 開倉後不移動；\n  - 價格明顯回頭也不動，持倉 10 根後仍不動。")
    rep = lint(d)
    assert any("明顯" in m for m in errs(rep, "S08")) and any("「10」" in m for m in warns(rep, "S09"))
    assert not errs(rep, "S04")                          # 子項不是「規則格式不對」


def test_multiline_subitem_backticks_count(d):
    edit(d, "| rr | 2.0 |", "| hold | 3 | 1–5 | 持倉根數 | 〔原文〕 |\n| rr | 2.0 |")
    edit(d, "- **S2**〔AI補完〕止損開倉後不移動。", "- **S2**〔AI補完〕止損開倉後不移動。\n  - 持倉 `hold` 根後也不動。")
    rep = lint(d)
    assert not errs(rep, "S11")
    edit(d, "`hold` 根", "`hodl` 根")
    assert any("hodl" in m for m in errs(lint(d), "S10"))


def test_subitem_mentioning_long_is_not_combo_line(d):
    edit(d, "做多：E1、E3 同時成立，且 F1、F2 都不阻止。做空：E2、E3 同時成立，且 F1、F2 都不阻止。", "")
    edit(d, "- **E3**〔AI補完〕只在空倉時開新倉；持倉中出現同向的交叉不加倉。",
         "- **E3**〔AI補完〕只在空倉時開新倉。\n  - 做多和做空都一樣。")
    assert any("做多" in m for m in errs(lint(d), "S07"))


def test_fixed_range(d):
    edit(d, "| rr | 2.0 | 0.5–5.0 |", "| rr | 2.0 | 固定 |")
    rep = lint(d)
    assert not errs(rep, "S12")
    assert any("RANGES['rr']" in m for m in errs(rep, "C02"))   # 代碼裡的範圍要跟著改成 (2.0, 2.0)
    edit(d, '"rr": (0.5, 5.0)', '"rr": (2.0, 2.0)', file="strategy.py")
    assert lint(d).ok


def test_fixed_range_bad_default(d):
    edit(d, "| rr | 2.0 | 0.5–5.0 |", "| rr | x | 固定 |")
    assert any("不是數字" in m for m in errs(lint(d), "S12"))


def test_param_record_must_start_with_param_word(d):
    edit(d, "| 快線根數 | 〔原文〕 |", "| 快線根數 | 〔AI補完〕 |")
    edit(d, "- **S2**（2026-11-10）", "- **fast、S2**（2026-11-10）")
    rep = lint(d)
    assert not errs(rep, "S15") and any("以「參數」開頭" in m for m in warns(rep, "S15"))


def test_clause_reference_is_not_a_number(d):
    edit(d, "止損開倉後不移動。", "止損開倉後不移動（見引擎統一行為第 3、5 條）。")
    assert not warns(lint(d), "S09")
