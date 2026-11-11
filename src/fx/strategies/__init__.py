"""策略登記：名稱 → 類。

內置示例 ma_cross 加上倉庫根 strategies/<代號>/strategy.py 自動發現的策略。
LOAD_ERRORS 記錄加載失敗的策略與原因（一個壞策略不影響其他策略）。
"""
from .loader import discover
from .ma_cross import MACross

BUILTIN = {"ma_cross": MACross}
_found, LOAD_ERRORS = discover(reserved=BUILTIN)
REGISTRY = {**BUILTIN, **_found}
del _found
