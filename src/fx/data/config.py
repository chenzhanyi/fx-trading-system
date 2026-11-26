"""讀取 config/ 下的品種規格與設定。"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = ROOT / "config"


def _load(name: str) -> dict:
    with open(CONFIG_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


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
