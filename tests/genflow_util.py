"""策略生成流程測試的共用件：由示例策略造出假 claude 要寫的各種規則單、實現、抽查報告。"""
import re

from fx.data.config import ROOT
from fx.stratgen.sheet import set_status_and_freeze_log

DEMO = ROOT / "strategies" / "ma_cross_demo"

QUESTIONS = """- **Q1**〔必答〕快線用幾根 K 線？
  - 原話：「快慢均線交叉」
  - 現狀：E1 用 `fast` 根。
  - 選項：(a) 照現狀，取 10 根；(b) 改成 20 根，交易次數變少。
- **Q2**〔可照現狀〕止損要不要移動？
  - 原話：「止損放在 ATR 外」
  - 現狀：S2 不移動。
  - 選項：(a) 不移動；(b) 每根 K 線收盤後跟著移動。
"""

GAP = """- **Q3**〔必答〕〔引擎缺口〕原文要同時持有兩筆，引擎做不到，怎麼辦？
  - 原話：「可以同時拿兩筆」
  - 現狀：E3 只在空倉時開倉。
  - 選項：(a) 去掉這條要求，一次只持一筆；(b) 保留要求，等引擎支持。
"""


def base_sheet() -> str:
    text = (DEMO / "規則單.md").read_text(encoding="utf-8")
    text = set_status_and_freeze_log(text, "草稿", ["未凍結。"])
    text = re.sub(r"\| 版本 \| \d+ \|", "| 版本 | 1 |", text)
    return text.replace("| 代號 | ma_cross_demo |", "| 代號 | __CODE__ |")


def sheet_with(questions: str) -> str:
    s = base_sheet()
    assert "## 未決問題\n\n無。" in s
    return s.replace("## 未決問題\n\n無。", "## 未決問題\n\n" + questions.rstrip())


def ruled_sheet() -> str:
    s = base_sheet()
    return s.replace("## 裁定記錄\n\n無。", "## 裁定記錄\n\n- **Q1**（2026-11-11）用戶裁定：照現狀。落到規則 E1。\n"
                     "- **Q2**（2026-11-11）用戶選擇照現狀。落到規則 S2。")


def bad_sheet() -> str:
    return "# 壞的規則單\n\n## 基本信息\n\n只有這一段。\n"


def demo_code() -> str:
    return (DEMO / "strategy.py").read_text(encoding="utf-8")


def report(verdicts) -> str:
    import json
    block = {"trades": [{"trade": str(i + 1), "verdict": v, "reason": "逐條核對"} for i, v in enumerate(verdicts)],
             "overall": "抽查完畢"}
    return "# 抽查報告\n\n逐筆如下。\n\n```結論JSON\n" + json.dumps(block, ensure_ascii=False) + "\n```\n"
