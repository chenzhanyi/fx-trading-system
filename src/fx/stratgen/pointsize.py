"""偵測 strategy.py 把某個品種的點值／最小報價單位寫死在代碼裡。

寫死了點值的策略換品種跑，止損距離、手數都會按錯的單位算，結果嚴重失真。
新策略應改用 fx.backtest.symbol_info.point_size(ctx.symbol) / tick_size(ctx.symbol)。
只讀 ast，不 import、不執行。
"""
from __future__ import annotations

import ast
import re

NAME_RE = re.compile(r"point|pip|tick|price_per|每點|點值", re.I)


def spec_values(symbols: dict | None = None) -> set[float]:
    """config/symbols.yaml 裡各品種的點值與最小報價單位。"""
    if symbols is None:
        from ..data import config
        symbols = config.symbols()
    out: set[float] = set()
    for spec in symbols.values():
        if spec.get("pip_size") is not None:
            out.add(float(spec["pip_size"]))
        if spec.get("digits") is not None:
            out.add(float(10.0 ** -int(spec["digits"])))
    return out


def _value(node) -> float | None:
    """數字常量、"0.0001" 字串、float("0.0001")；其他返回 None。"""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float" \
            and len(node.args) == 1 and not node.keywords:
        node = node.args[0]
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
        v = node.value
        if isinstance(v, str):
            try:
                return float(v.strip())
            except ValueError:
                return None
        if isinstance(v, (int, float)):
            return float(v)
    return None


def _name(target) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        return target.value
    return None


def _hit(v: float | None, values: set[float]) -> bool:
    return v is not None and v > 0 and any(abs(v - x) <= x * 1e-9 for x in values)


def find(source: str, values: set[float] | None = None) -> list[tuple[int | None, str]]:
    """[(行號, 說明)]：名字像點值、值等於某品種點值或最小報價單位的賦值／字典項。語法錯誤 ⟹ 空列表。"""
    values = spec_values() if values is None else values
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[tuple[int | None, str]] = []
    for n in ast.walk(tree):
        pairs = []
        if isinstance(n, ast.Assign):
            pairs = [(t, n.value) for t in n.targets]
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            pairs = [(n.target, n.value)]
        elif isinstance(n, ast.Dict):
            pairs = [(k, v) for k, v in zip(n.keys, n.values) if k is not None]
        elif isinstance(n, ast.keyword) and n.arg:
            pairs = [(ast.Name(id=n.arg), n.value)]
        for target, value in pairs:
            name = _name(target)
            v = _value(value)
            if name and NAME_RE.search(name) and _hit(v, values):
                out.append((getattr(value, "lineno", None), f"{name} = {v:g}"))
        # 沒有名字的寫法：價格 ± 點數 × 0.0001。只查小於 0.001 的值（0.01 常是百分比、手數步長，不算）
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Mult, ast.Div)):
            for side in (n.left, n.right):
                v = _value(side)
                if v is not None and v < 0.001 and _hit(v, values):
                    out.append((getattr(side, "lineno", None), f"… × {v:g}"))
    return sorted(set(out), key=lambda x: (x[0] or 0, x[1]))
