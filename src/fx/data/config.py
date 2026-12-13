"""讀取 config/ 下的品種規格與設定。"""
from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = ROOT / "config"


# 按檔案身分（路徑、inode、大小、修改時間）快取解析結果：控制台與選單列每 10 秒讀十幾次
# settings.yaml，每次 YAML 解析約 35 毫秒。檔案一改身分就變，下一次讀到的就是新內容；
# 每次回傳深拷貝，呼叫方改動回傳值不會污染快取。
_CACHE: dict[Path, tuple[tuple[int, int, int], dict]] = {}


def _load(name: str) -> dict:
    p = CONFIG_DIR / name
    with open(p, encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        ident = (st.st_ino, st.st_size, st.st_mtime_ns)
        hit = _CACHE.get(p)
        if hit is not None and hit[0] == ident:
            return copy.deepcopy(hit[1])
        result = yaml.safe_load(f) or {}
    _CACHE[p] = (ident, copy.deepcopy(result))
    return result


def symbols() -> dict:
    return _load("symbols.yaml")


def symbol(name: str) -> dict:
    s = symbols()
    if name not in s:
        raise KeyError(f"config/symbols.yaml 沒有品種 {name}")
    return s[name]


def settings() -> dict:
    result = _load("settings.yaml")
    from ..backtest.costs import validate_cost_settings
    validate_cost_settings(result.get("backtest", {}))
    return result


# 不接受環境變量覆蓋的鍵。保留段使用記錄若能被環境變量改寫，就等於能悄悄繞開記錄；
# 測試需要別的位置時，顯式給 HoldoutPass(log_path=...) 或 monkeypatch。
NO_ENV_OVERRIDE = {"holdout_log", "validation_log"}


def path(key: str) -> Path:
    """settings.yaml 裡的路徑；環境變量 FX_<KEY 大寫>（如 FX_DATA_DIR）可覆蓋，供測試與分析平台用。

    holdout_log、validation_log 例外：永遠是 settings.yaml 裡寫的位置。
    """
    env = None if key in NO_ENV_OVERRIDE else os.environ.get(f"FX_{key.upper()}")
    p = Path(env) if env else Path(settings()[key])
    return p if p.is_absolute() else ROOT / p


def data_dir() -> Path:
    return path("data_dir")


def cot_data_dir() -> Path:
    """Persistent COT cache; a worker may pin its own local disk path explicitly."""
    value = os.environ.get("FX_COT_DATA_DIR") or settings().get("cot_data_dir")
    if value:
        p = Path(value)
        return p if p.is_absolute() else ROOT / p
    return data_dir() / "cot"


def reports_dir() -> Path:
    return path("reports_dir")


def oanda_key() -> str:
    """環境變量優先，其次項目根 .env；找不到就報錯。"""
    key = os.environ.get("OANDA_API_KEY")
    env = ROOT / ".env"
    if not key and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "OANDA_API_KEY":
                key = v.strip().strip('"').strip("'")
    if not key:
        raise RuntimeError("找不到 OANDA_API_KEY（環境變量或項目根 .env）")
    return key
