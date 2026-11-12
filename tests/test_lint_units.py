"""lint S19：規則單不許用 pip、pips、point、points、小點、微點（模板寫法規定第 11 條）。"""
import pytest

from fx.data.config import ROOT
from fx.stratgen.lint import lint, other_unit_hits

SHEET = """# 示例
## 基本信息
- 點：0.0001
## 入場
- **E1**〔原文〕價格回落 `entry_rev_pips` 點後做多
## 參數表
| 名稱 | 預設值 | 允許範圍 | 出處 |
|---|---|---|---|
| entry_rev_pips | 5 | 1–10 | 原文 |
| stop_points | 5 | 1–10 | 原文 |
"""


def test_names_in_backticks_and_param_name_column_do_not_count():
    assert other_unit_hits(SHEET) == []


@pytest.mark.parametrize("line,word", [
    ("- **E2**〔原文〕止損 20 pips", "pips"), ("止損 1 Pip", "Pip"), ("相差 5 POINTS 以上", "POINTS"),
    ("相差 5 point", "point"), ("回撤 3 個小點", "小點"), ("微點不算", "微點"), ("（50 pips）", "pips"),
    ("| x | 5 | 1–10 | 原文寫 10 pips |", "pips"),                 # 參數表的其他欄照查
])
def test_hits(line, word):
    hits = other_unit_hits(SHEET + line + "\n")
    assert [w for _, w in hits] == [word]


@pytest.mark.parametrize("line", ["checkpoint 與 pipeline 不是單位", "`stop_pips` 用參數名", "entry_rev_pips_x 這種名字", "breakpoints"])
def test_not_hits(line):
    assert other_unit_hits(SHEET + line + "\n") == []


def test_real_sheets():
    """bb_revert 是現成的反例（裁定記錄裡寫了「50 pips」）；兩個已凍結的策略不受影響。"""
    rep = lint(ROOT / "strategies" / "bb_revert")
    assert [i.check for i in rep.errors] == ["S19"] and "第 84 行" in rep.errors[0].where
    for code in ("cz1", "ma_cross_demo"):
        rep = lint(ROOT / "strategies" / code)
        assert not [i for i in rep.issues if i.check == "S19"] and rep.ok, code
