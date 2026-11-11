"""自動發現倉庫根下 strategies/<代號>/strategy.py。

約定：模塊裡有一個 Strategy 類和一個 DEFAULTS 字典。登記鍵就是目錄名（代號）。
- 只有規則單、還沒有 strategy.py 的目錄：跳過，不算錯。
- 加載失敗（語法錯、缺 Strategy/DEFAULTS、import 報錯……）：記進錯誤表，不影響其他策略。
模塊以 fx.strategies.ext_<代號> 的名字加載、包為 fx.strategies，
所以策略裡 `from ..indicators import sma` 這種相對寫法與 `from fx.indicators import sma` 等價。
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import traceback
from pathlib import Path

from ..data.config import ROOT

# 環境變量 FX_STRATEGIES_DIR 可把策略目錄指到別處：策略生成流程讓代理在隔離的工作目錄裡跑
# `python -m fx strategy lint|verify <代號>` 時用它（見 src/fx/genflow/）。不設時就是倉庫根 strategies/。
STRATEGIES_DIR = Path(os.environ["FX_STRATEGIES_DIR"]).resolve() if os.environ.get("FX_STRATEGIES_DIR") else ROOT / "strategies"
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
PACKAGE = "fx.strategies"


class StrategyLoadError(Exception):
    pass


def module_name(code: str) -> str:
    return f"{PACKAGE}.ext_{code}"


def load_module(code_dir: Path):
    """執行 strategy.py 並返回模塊；失敗拋 StrategyLoadError（中文說明）。"""
    code_dir = Path(code_dir)
    code = code_dir.name
    path = code_dir / "strategy.py"
    if not CODE_RE.fullmatch(code):
        raise StrategyLoadError(f"目錄名 {code!r} 不是合法代號（小寫英文開頭，只含小寫英文、數字、底線）")
    if not path.is_file():
        raise StrategyLoadError(f"{code}：沒有 strategy.py")
    name = module_name(code)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = PACKAGE
    old = sys.modules.get(name)
    sys.modules[name] = mod                       # dataclass 等需要在 sys.modules 裡找得到模塊
    try:
        spec.loader.exec_module(mod)
    except SyntaxError as e:
        _restore(name, old)
        raise StrategyLoadError(f"{code}：strategy.py 第 {e.lineno} 行語法錯誤：{e.msg}") from None
    except Exception as e:
        _restore(name, old)
        tb = traceback.extract_tb(e.__traceback__)
        where = next((f"第 {f.lineno} 行" for f in reversed(tb) if f.filename == str(path)), "")
        raise StrategyLoadError(f"{code}：加載 strategy.py 時出錯{('（' + where + '）') if where else ''}："
                                f"{type(e).__name__}: {e}") from None
    cls = getattr(mod, "Strategy", None)
    defaults = getattr(mod, "DEFAULTS", None)
    if not isinstance(cls, type):
        _restore(name, old)
        raise StrategyLoadError(f"{code}：strategy.py 裡沒有 Strategy 類")
    if not isinstance(defaults, dict):
        _restore(name, old)
        raise StrategyLoadError(f"{code}：strategy.py 裡沒有 DEFAULTS 字典")
    if not callable(getattr(cls, "on_bar", None)):
        _restore(name, old)
        raise StrategyLoadError(f"{code}：Strategy 類沒有 on_bar 方法")
    return mod


def _restore(name, old):
    if old is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = old


def load_class(code_dir: Path):
    return load_module(code_dir).Strategy


def discover(root: Path = STRATEGIES_DIR, reserved=()) -> tuple[dict, dict]:
    """返回 ({代號: Strategy 類}, {代號: 加載失敗的原因})。沒有 strategy.py 的目錄不出現在任何一邊。"""
    found, errors = {}, {}
    root = Path(root)
    if not root.is_dir():
        return found, errors
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
        if not (d / "strategy.py").is_file():
            continue
        if d.name in reserved:
            errors[d.name] = f"{d.name}：與內置策略重名，請換一個代號"
            continue
        try:
            found[d.name] = load_class(d)
        except StrategyLoadError as e:
            errors[d.name] = str(e)
    return found, errors
