"""主 K 線政策：讀取、驗證、指紋。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
from pathlib import Path

import pandas as pd
import yaml

from ..bridge.livestore import SOURCE_RE

ROOT = Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / "config" / "master_bars.yaml"
# 不影響任何一根怎麼決定的運行設定：不進指紋。
RUNTIME_KEYS = ("serve", "serve_as_source", "serve_as_sources", "build_in_readers", "_dynamic_symbols")


class PolicyError(ValueError):
    pass


def _positive(value, name, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise PolicyError(f"master_bars.{name} 須為有限數")
    if value < 0 or (value == 0 and not allow_zero):
        raise PolicyError(f"master_bars.{name} 須為{'非負' if allow_zero else '正'}數")
    return value


def _valid_digit(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and 0 <= value <= 10


def _valid_digits_spec(value) -> bool:
    if _valid_digit(value):
        return True
    return isinstance(value, list) and bool(value) and all(_valid_digit(v) for v in value) and len(set(value)) == len(value)


def validate(raw: dict) -> dict:
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise PolicyError("master_bars 須為 schema_version 1 的映射")
    priority = raw.get("priority")
    if (not isinstance(priority, list) or not priority
            or any(not isinstance(s, str) or not SOURCE_RE.fullmatch(s) for s in priority)
            or len(set(priority)) != len(priority)):
        raise PolicyError("master_bars.priority 須為不重複的來源 ID 清單")
    symbols = raw.get("symbols")
    if not isinstance(symbols, list) or not symbols or any(not isinstance(s, str) for s in symbols):
        raise PolicyError("master_bars.symbols 須為品種清單")
    for key in ("grace_seconds", "stale_seconds", "long_dead_seconds", "grid_seconds", "alive_lookback_minutes"):
        _positive(raw.get(key), key, allow_zero=(key == "grace_seconds"))
    if raw["long_dead_seconds"] < raw["stale_seconds"]:
        raise PolicyError("master_bars.long_dead_seconds 不可小於 stale_seconds")
    if raw["grid_seconds"] != int(raw["grid_seconds"]) or 60 % int(raw["grid_seconds"]):
        raise PolicyError("master_bars.grid_seconds 須為能整除 60 的整數秒")
    try:
        start = pd.Timestamp(raw.get("start_utc"))
    except (TypeError, ValueError):
        raise PolicyError("master_bars.start_utc 須為時間") from None
    if start.tzinfo is None or start != start.floor("min"):
        raise PolicyError("master_bars.start_utc 須帶時區且為整分鐘")
    est = raw.get("ask_estimate")
    if not isinstance(est, dict):
        raise PolicyError("master_bars.ask_estimate 須為映射")
    for key in ("lookback_days", "max_sessions", "min_samples", "min_sessions", "factor_min_common_minutes"):
        value = est.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise PolicyError(f"master_bars.ask_estimate.{key} 須為正整數")
    if isinstance(est.get("window_minutes"), bool) or not isinstance(est.get("window_minutes"), int) \
            or est["window_minutes"] < 0:
        raise PolicyError("master_bars.ask_estimate.window_minutes 須為非負整數")
    fixed = est.get("fixed_spread_pips")
    if not isinstance(fixed, dict) or set(fixed) != set(symbols):
        raise PolicyError("master_bars.ask_estimate.fixed_spread_pips 須逐品種給值")
    for symbol, pips in fixed.items():
        _positive(pips, f"ask_estimate.fixed_spread_pips.{symbol}")
    xc = raw.get("cross_check")
    if not isinstance(xc, dict):
        raise PolicyError("master_bars.cross_check 須為映射")
    for key in ("check_wait_seconds", "health_window_minutes", "health_min_compared"):
        _positive(xc.get(key), f"cross_check.{key}", allow_zero=(key == "check_wait_seconds"))
    if xc["check_wait_seconds"] > raw["grace_seconds"]:
        raise PolicyError("master_bars.cross_check.check_wait_seconds 不可大於 grace_seconds")
    ratio = xc.get("degrade_ratio")
    _positive(ratio, "cross_check.degrade_ratio")
    if ratio >= 1:
        raise PolicyError("master_bars.cross_check.degrade_ratio 須小於 1")
    for key in ("max_dev_pips", "max_spread_pips"):
        table = xc.get(key)
        if not isinstance(table, dict) or set(table) != set(symbols):
            raise PolicyError(f"master_bars.cross_check.{key} 須逐品種給值")
        for symbol, pips in table.items():
            _positive(pips, f"cross_check.{key}.{symbol}")
    digits = raw.get("source_digits", {})
    if not isinstance(digits, dict) or not set(digits) <= set(priority):
        raise PolicyError("master_bars.source_digits 須為 來源 → {品種: 位數}，來源須在 priority 內")
    for source, table in digits.items():
        if not isinstance(table, dict) or any(not _valid_digits_spec(v) for v in table.values()):
            raise PolicyError(f"master_bars.source_digits.{source} 須為 品種 → 0~10 的整數或非空不重複整數清單")
    serve = raw.get("serve", {})
    if not isinstance(serve, dict) or any(not isinstance(v, bool) for v in serve.values()) \
            or not set(serve) <= set(symbols):
        raise PolicyError("master_bars.serve 須為 品種 → 布林")
    sas = raw.get("serve_as_source")
    if not isinstance(sas, str) or not SOURCE_RE.fullmatch(sas):
        raise PolicyError("master_bars.serve_as_source 須為來源 ID")
    sas_list = raw.get("serve_as_sources", [])
    if not isinstance(sas_list, list) or any(not isinstance(s, str) or not SOURCE_RE.fullmatch(s) for s in sas_list):
        raise PolicyError("master_bars.serve_as_sources 須為來源 ID 清單")
    if not isinstance(raw.get("build_in_readers", False), bool):
        raise PolicyError("master_bars.build_in_readers 須為布林")
    if "_dynamic_symbols" in raw:
        dyn = raw["_dynamic_symbols"]
        if (not isinstance(dyn, list)
                or any(not isinstance(s, str) for s in dyn)
                or not set(dyn) <= set(symbols)):
            raise PolicyError("master_bars._dynamic_symbols 須為 symbols 內的品種清單")
    return raw


def load_policy(path: Path | None = None) -> dict:
    path = Path(path) if path is not None else Path(os.environ.get("FX_MASTER_POLICY") or POLICY_PATH)
    return validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def expand_policy_symbols(policy: dict, active_symbols) -> dict:
    """為動態啟用的採集品種補齊主 K 線政策參數；若無新增品種則原樣回傳（指紋不變）。"""
    existing = set(policy.get("symbols") or ())
    active_list = list(active_symbols or ())
    if set(active_list) <= existing:
        return policy
    from ..bridge.collection import CATALOG_SPECS, CATALOG_SYMBOLS
    active_set = set(active_list)
    extras = [s for s in CATALOG_SYMBOLS if s in active_set and s not in existing]
    for s in active_list:
        if s not in existing and s not in extras:
            extras.append(s)
    out = copy.deepcopy(policy)
    for sym in extras:
        if sym not in CATALOG_SPECS:
            raise PolicyError(f"主 K 線動態擴充不支援品種：{sym}")
        spec = CATALOG_SPECS[sym]
        out["symbols"].append(sym)
        out["ask_estimate"]["fixed_spread_pips"][sym] = float(spec["fixed_spread_pips"])
        out["cross_check"]["max_dev_pips"][sym] = float(spec["max_dev_pips"])
        out["cross_check"]["max_spread_pips"][sym] = float(spec["max_spread_pips"])
        for table in (out.get("source_digits") or {}).values():
            if sym not in table:
                table[sym] = list(spec["source_digits_allow"])
        out.setdefault("serve", {})[sym] = True
    prev_dyn = list(policy.get("_dynamic_symbols") or ())
    out["_dynamic_symbols"] = [*prev_dyn, *[s for s in extras if s not in prev_dyn]]
    return validate(out)


class LiveCollectionPolicy:
    """按採集檔快照擴充基礎政策。來源變更時整份換新，已在推進的建造器仍使用原快照。"""

    def __init__(self, policy, data_dir=None, *, state_file=None, settings=None):
        self.base = policy
        self.paths = _collection_paths(data_dir, state_file, settings)
        self._signature = None
        self._policy = policy
        self._lock = threading.Lock()

    def current(self):
        from ..bridge import collection

        with self._lock:
            signature = None
            try:
                for path in self.paths:
                    sig = collection.stat_sig(path)
                    if sig is not None:
                        signature = (path, sig)
                        break
                if signature != self._signature:
                    enabled = collection.enabled_symbols(signature[0]) if signature else ()
                    self._policy = expand_policy_symbols(self.base, enabled)
                    self._signature = signature
            except (OSError, ValueError):
                pass  # 未能讀取新版時沿用最近有效快照，下輪重試。
            return self._policy


def _collection_paths(data_dir, state_file, settings):
    from ..bridge import collection

    paths = []
    if state_file is not None:
        paths.append(Path(state_file).parent / "live_collection.json")
    if data_dir is None:
        if isinstance(settings, dict) and settings.get("data_dir"):
            data_dir = ROOT / Path(settings["data_dir"])
        else:
            from ..data import config
            try:
                data_dir = config.data_dir()
            except (FileNotFoundError, KeyError):
                pass
    if data_dir is not None:
        paths.append(collection.mac_collection_path(data_dir))
    return tuple(dict.fromkeys(paths))


def apply_live_collection(
    policy: dict,
    data_dir: Path | str | None = None,
    *,
    state_file: Path | str | None = None,
    settings: dict | None = None,
) -> dict:
    """取得當下的採集政策；長駐讀者持有 LiveCollectionPolicy 跟隨後續更動。"""
    return LiveCollectionPolicy(policy, data_dir, state_file=state_file, settings=settings).current()


def policy_sha256(policy: dict, *, symbol: str | None = None) -> str:
    decision = {k: v for k, v in policy.items() if k not in RUNTIME_KEYS}
    if symbol is not None:
        dyn = set(policy.get("_dynamic_symbols") or ())
        drop = dyn - {symbol}
        if drop:
            if isinstance(decision.get("symbols"), list):
                decision["symbols"] = [s for s in decision["symbols"] if s not in drop]
            est = decision.get("ask_estimate")
            if isinstance(est, dict) and isinstance(est.get("fixed_spread_pips"), dict):
                est = dict(est)
                est["fixed_spread_pips"] = {s: v for s, v in est["fixed_spread_pips"].items() if s not in drop}
                decision["ask_estimate"] = est
            xc = decision.get("cross_check")
            if isinstance(xc, dict):
                xc = dict(xc)
                for key in ("max_dev_pips", "max_spread_pips"):
                    if isinstance(xc.get(key), dict):
                        xc[key] = {s: v for s, v in xc[key].items() if s not in drop}
                decision["cross_check"] = xc
            digits = decision.get("source_digits")
            if isinstance(digits, dict):
                decision["source_digits"] = {
                    src: ({s: v for s, v in table.items() if s not in drop} if isinstance(table, dict) else table)
                    for src, table in digits.items()
                }
    text = json.dumps(decision, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def master_dir(settings: dict | None = None) -> Path:
    raw = os.environ.get("FX_MASTER_DIR") or ((settings or {}).get("master") or {}).get("dir") or "data/master"
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path
