"""已有策略換到別的品種研究試跑前的把關：哪些策略換品種跑出來的數字不可信，直接拒絕。

- 規則依賴 COT 持倉：持倉數據綁的是原品種的合約，目標品種沒有對應綁定，換過去只會讀到別的品種的持倉。
- 代碼寫死了點值：止損距離、手數都按原品種的點值算，換品種嚴重失真。

收件「各生成一份」產生的新策略按目標品種重新生成，點值從系統取，不經過這裡。
"""
from __future__ import annotations

import ast
from pathlib import Path

from . import codecheck, pointsize


def declared_symbol(code_dir: Path) -> str | None:
    """規則單宣告的品種；讀不到 ⟹ None。"""
    try:
        from .sheet import parse
        value = parse(Path(code_dir) / "規則單.md").info_value("品種")
    except Exception:
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


def cross_symbol_block(code_dir: Path, symbol: str) -> str | None:
    """換到 symbol 試跑不可信時給出原因（繁體、給用戶看）；同品種、讀不到規則單或可以跑 ⟹ None。"""
    code_dir = Path(code_dir)
    declared = declared_symbol(code_dir)
    if not declared or declared == symbol:
        return None
    try:
        source = (code_dir / "strategy.py").read_text(encoding="utf-8-sig")
        tree = ast.parse(source)
    except (OSError, SyntaxError, ValueError):
        return None
    if codecheck.declares_cot_requirements(tree):
        return (f"這份策略要用 {declared} 的 COT 持倉數據，{symbol} 沒有對應的持倉數據，"
                f"換過去只會讀到 {declared} 的持倉，不能在 {symbol} 上試跑。")
    hits = pointsize.find(source)
    if hits:
        return (f"這份策略的程式把 {declared} 的點值寫死了（{hits[0][1]}），換到 {symbol} 算出的止損和手數會失真，"
                f"不能試跑。要在 {symbol} 上跑，請從收件把這個想法另外生成 {symbol} 版本。")
    return None
