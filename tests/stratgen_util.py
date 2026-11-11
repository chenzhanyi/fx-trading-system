"""策略生成測試的共用件：把示例策略複製到臨時目錄，改幾個字看工具是否抓到。"""
import re
import shutil
from pathlib import Path

from fx.data.config import ROOT
from fx.stratgen.sheet import set_status_and_freeze_log

DEMO = ROOT / "strategies" / "ma_cross_demo"
SYNTH_TUNE = {"tune": ["2024-01-01", "2025-01-01"], "validate": ["2025-01-01", "2026-01-01"],
              "holdout": ["2100-01-01", None]}


def copy_demo(root: Path, name: str = "ma_cross_demo") -> Path:
    """示例策略的乾淨副本：只帶規則單、strategy.py、來源/；狀態改回草稿、凍結記錄清空。"""
    d = Path(root) / name
    d.mkdir(parents=True)
    shutil.copytree(DEMO / "來源", d / "來源")
    shutil.copy(DEMO / "strategy.py", d / "strategy.py")
    text = (DEMO / "規則單.md").read_text(encoding="utf-8")
    text = set_status_and_freeze_log(text, "草稿", ["未凍結。"])
    text = re.sub(r"\| 版本 \| \d+ \|", "| 版本 | 1 |", text)          # 副本沒有凍結記錄：從 v1 起算
    if name != "ma_cross_demo":
        text = text.replace("| 代號 | ma_cross_demo |", f"| 代號 | {name} |")
    (d / "規則單.md").write_text(text, encoding="utf-8")
    return d


def edit(d: Path, old: str, new: str, file: str = "規則單.md", count: int = 1) -> None:
    p = Path(d) / file
    s = p.read_text(encoding="utf-8")
    assert old in s, f"{file} 裡找不到 {old!r}"
    p.write_text(s.replace(old, new, count), encoding="utf-8")


def errs(rep, check=None):
    return [i.msg for i in rep.errors if check is None or i.check == check]


def warns(rep, check=None):
    return [i.msg for i in rep.warnings if check is None or i.check == check]
