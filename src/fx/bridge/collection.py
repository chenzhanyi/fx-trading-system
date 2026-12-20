"""動態採集品種目錄、跨平台原子狀態庫與 stat 指紋熱快取。

Windows 與 macOS 共用（嚴禁 import fcntl 與 pandas）：
- 檔案鎖使用 fx.edge.filelock.FileLock；
- 原子寫使用 fx.edge.outbox.atomic_write_json。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..edge.filelock import FileLock, LockHeld
from ..edge.outbox import atomic_write_json
from .protocol import SYM_RE

SCHEMA = "fx-live-collection-v1"

# 與 history_catalog.PACKS / FX_PAIRS 完全對齊的 11 個目錄品種；EURUSD、XAUUSD 固定在前，其餘字母序。
CATALOG_SYMBOLS: tuple[str, ...] = (
    "EURUSD",
    "XAUUSD",
    "AUDUSD",
    "EURGBP",
    "EURJPY",
    "GBPJPY",
    "GBPUSD",
    "NZDUSD",
    "USDCAD",
    "USDCHF",
    "USDJPY",
)

DEFAULT_BASE_SYMBOL_MAP: dict[str, str] = {
    "EURUSD": "EURUSD",
    "XAUUSD": "XAUUSD",
}

_FX_SESSION: dict = {
    "week_open": "Sun 17:00",
    "week_close": "Fri 17:00",
    "daily_break": None,
}
_XAU_SESSION: dict = {
    "week_open": "Sun 18:00",
    "week_close": "Fri 17:00",
    "daily_break": ["17:00", "18:00"],
}


def _build_catalog_specs() -> dict[str, dict]:
    specs: dict[str, dict] = {
        "EURUSD": {
            "digits": 5,
            "pip_size": 0.0001,
            "source_digits_allow": [4, 5],
            "fixed_spread_pips": 1.6,
            "max_dev_pips": 5.0,
            "max_spread_pips": 30.0,
            "oanda_instrument": "EUR_USD",
            "quote_currency": "USD",
            "backtest_usd_ready": True,
            "session": copy.deepcopy(_FX_SESSION),
        },
        "XAUUSD": {
            "digits": 3,
            "pip_size": 0.01,
            "source_digits_allow": [2, 3],
            "fixed_spread_pips": 53.0,
            "max_dev_pips": 150.0,
            "max_spread_pips": 600.0,
            "oanda_instrument": "XAU_USD",
            "quote_currency": "USD",
            "backtest_usd_ready": True,
            "session": copy.deepcopy(_XAU_SESSION),
        },
    }
    for sym in CATALOG_SYMBOLS:
        if sym in specs:
            continue
        yen = sym.endswith("JPY")
        quote = sym[3:]
        specs[sym] = {
            "digits": 3 if yen else 5,
            "pip_size": 0.01 if yen else 0.0001,
            "source_digits_allow": [2, 3] if yen else [4, 5],
            "fixed_spread_pips": 2.0 if yen else 1.8,
            "max_dev_pips": 8.0 if yen else 6.0,
            "max_spread_pips": 40.0 if yen else 35.0,
            "oanda_instrument": f"{sym[:3]}_{sym[3:]}",
            "quote_currency": quote,
            "backtest_usd_ready": quote == "USD",
            "session": copy.deepcopy(_FX_SESSION),
        }
    return specs


CATALOG_SPECS: dict[str, dict] = _build_catalog_specs()
_CATALOG_ORDER = {sym: idx for idx, sym in enumerate(CATALOG_SYMBOLS)}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def mac_collection_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "history_updates" / "live_collection.json"


def lock_path_for(path: Path | str) -> Path:
    p = Path(path)
    return p.with_name(".live_collection.lock")


@contextmanager
def _acquire_lock(path: Path, timeout_s: float = 2.0):
    lock = FileLock(path)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            lock.acquire(note=str(os.getpid()))
            break
        except LockHeld:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    try:
        yield lock
    finally:
        lock.release()


def stat_sig(path: Path | str) -> tuple[int, int, int, int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def merged_symbols(base_symbols: dict | None = None) -> dict[str, dict]:
    """合併內建 11 品種採集規格與 config.symbols()（既有品種以 base_symbols 優先）。"""
    out: dict[str, dict] = {sym: copy.deepcopy(spec) for sym, spec in CATALOG_SPECS.items()}
    for sym, spec in (base_symbols or {}).items():
        if not isinstance(spec, dict):
            continue
        if sym in out:
            merged = copy.deepcopy(out[sym])
            merged.update(copy.deepcopy(spec))
            out[sym] = merged
        else:
            out[sym] = copy.deepcopy(spec)
    return out


def symbols_rev(wanted_symbols: list[str]) -> str:
    raw = json.dumps(list(wanted_symbols), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def reported_symbol_rows(source: dict, symbol_map: dict[str, str] | None) -> dict[str, dict]:
    """把該終端最近一次完整回報與現有對照相交。None 供沒有採集設定的舊診斷檔使用。"""
    history = source.get("symbols") or {}
    if symbol_map is None and "reported_symbols" not in source:
        return {sym: row for sym, row in history.items() if isinstance(row, dict)}
    reported = source.get("reported_symbols")
    if not isinstance(reported, dict) or not source.get("symbols_reported_at"):
        return {}
    rows = {}
    for broker, sym in reported.items():
        if symbol_map is not None and symbol_map.get(broker) != sym:
            continue
        row = history.get(sym)
        if isinstance(row, dict):
            rows[sym] = {**row, "broker_symbol": broker}
    return rows


def _check_broker_symbol(brk: object, label: str = "broker_symbol") -> str:
    if not isinstance(brk, str) or not SYM_RE.fullmatch(brk):
        raise ValueError(f"{label} 不合法：{brk!r}")
    return brk


def default_payload(base_symbol_map: dict[str, str] | None = None) -> dict:
    """檔案不存在時的預設狀態：由 base_symbol_map（預設 EURUSD/XAUUSD）決定啟用品種與券商名。"""
    smap = dict(base_symbol_map) if base_symbol_map else dict(DEFAULT_BASE_SYMBOL_MAP)
    by_sym: dict[str, list[str]] = {}
    for brk, sym in smap.items():
        if sym in CATALOG_SPECS and isinstance(brk, str) and SYM_RE.fullmatch(brk):
            by_sym.setdefault(sym, []).append(brk)
    if not by_sym:
        for brk, sym in DEFAULT_BASE_SYMBOL_MAP.items():
            by_sym.setdefault(sym, []).append(brk)

    entries: dict[str, dict] = {}
    for sym in CATALOG_SYMBOLS:
        brks = by_sym.get(sym)
        if brks:
            primary = sym if sym in brks else brks[0]
            aliases = [b for b in brks if b != primary]
            row: dict = {"enabled": True, "broker_symbol": primary}
            if aliases:
                row["aliases"] = aliases
            entries[sym] = row
        else:
            entries[sym] = {"enabled": False, "broker_symbol": sym}
    return {"schema": SCHEMA, "updated_at": None, "symbols": entries}


def validate_payload(obj: object) -> dict:
    """嚴格校驗 live_collection.json 內容；拒絕未知鍵、非目錄品種、非法字元、空清單或別名衝突。"""
    if not isinstance(obj, dict):
        raise ValueError("採集設定須為 JSON 物件")
    extra_top = set(obj) - {"schema", "updated_at", "symbols"}
    if extra_top:
        raise ValueError(f"採集設定包含未知欄位：{', '.join(sorted(map(str, extra_top)))}")
    if obj.get("schema") != SCHEMA:
        raise ValueError(f"採集設定 schema 須為 {SCHEMA}")
    updated_at = obj.get("updated_at")
    if updated_at is not None and (not isinstance(updated_at, str) or len(updated_at) > 64):
        raise ValueError("採集設定 updated_at 格式不合法")
    raw_syms = obj.get("symbols")
    if not isinstance(raw_syms, dict):
        raise ValueError("採集設定 symbols 須為物件")

    normalized_syms: dict[str, dict] = {}
    enabled_broker_owner: dict[str, str] = {}
    enabled_count = 0

    for sym, row in raw_syms.items():
        if not isinstance(sym, str) or sym not in CATALOG_SPECS:
            raise ValueError(f"不支援的採集品種：{sym!r}")
        if not isinstance(row, dict):
            raise ValueError(f"品種 {sym} 設定須為物件")
        extra_row = set(row) - {"enabled", "broker_symbol", "aliases"}
        if extra_row:
            raise ValueError(f"品種 {sym} 包含未知欄位：{', '.join(sorted(map(str, extra_row)))}")
        if "enabled" not in row or type(row["enabled"]) is not bool:
            raise ValueError(f"品種 {sym} 的 enabled 須為布林值")
        enabled = row["enabled"]
        raw_brk = row.get("broker_symbol", sym)
        brk = _check_broker_symbol(raw_brk, f"{sym}.broker_symbol")

        aliases_out: list[str] = []
        if "aliases" in row and row["aliases"] is not None:
            raw_aliases = row["aliases"]
            if not isinstance(raw_aliases, list) or len(raw_aliases) > 16:
                raise ValueError(f"品種 {sym} 的 aliases 格式不合法")
            seen_a = {brk}
            for a in raw_aliases:
                checked = _check_broker_symbol(a, f"{sym}.aliases")
                if checked not in seen_a:
                    seen_a.add(checked)
                    aliases_out.append(checked)

        if enabled:
            enabled_count += 1
            for name in (brk, *aliases_out):
                owner = enabled_broker_owner.get(name)
                if owner is not None and owner != sym:
                    raise ValueError(f"券商品種名 {name!r} 在 {owner} 與 {sym} 衝突")
                enabled_broker_owner[name] = sym

        entry: dict = {"enabled": enabled, "broker_symbol": brk}
        if aliases_out:
            entry["aliases"] = aliases_out
        normalized_syms[sym] = entry

    if enabled_count < 1:
        raise ValueError("至少須保留一個啟用的實時採集品種")

    # 補齊缺省目錄品種（預設關閉），維持穩定 11 品種結構
    ordered_syms: dict[str, dict] = {}
    for sym in CATALOG_SYMBOLS:
        ordered_syms[sym] = normalized_syms.get(sym, {"enabled": False, "broker_symbol": sym})

    out: dict = {"schema": SCHEMA, "symbols": ordered_syms}
    if updated_at is not None:
        out["updated_at"] = updated_at
    return out


def derive_from_payload(payload: dict, *, base_symbol_map: dict[str, str] | None = None,
                        base_symbols: dict | None = None) -> tuple[dict[str, str], dict[str, dict], list[str], str]:
    """從已校驗 payload 計算 (active_symbol_map, active_symbols, wanted_symbols, symbols_rev)。"""
    syms_cfg = payload["symbols"]
    enabled_syms: set[str] = {sym for sym, row in syms_cfg.items() if row.get("enabled")}

    wanted: list[str] = []
    active_map: dict[str, str] = {}
    for sym in CATALOG_SYMBOLS:
        row = syms_cfg.get(sym)
        if not row or not row.get("enabled"):
            continue
        brk = row["broker_symbol"]
        wanted.append(brk)
        active_map[brk] = sym
        for alias in row.get("aliases") or ():
            active_map.setdefault(alias, sym)

    # 保留 base_symbol_map 中指向目前仍啟用品種的額外別名（不覆蓋已明確指派給別的啟用品種的券商名）
    for brk, sym in (base_symbol_map or {}).items():
        if sym in enabled_syms and brk not in active_map:
            active_map[brk] = sym

    active_specs = merged_symbols(base_symbols)
    return active_map, active_specs, wanted, symbols_rev(wanted)


def derive_from_base(base_symbol_map: dict[str, str], base_symbols: dict) -> tuple[dict[str, str], dict[str, dict], list[str], str]:
    """live_collection.json 不存在時，100% 沿用 base_symbol_map 與 base_symbols 並計算 wanted_symbols/rev。"""
    smap = dict(base_symbol_map)
    specs = dict(base_symbols)
    # 收集每個有效系統品種的主要 broker_symbol（固定 EURUSD, XAUUSD 在前，其餘目錄序／字母序）
    by_sym: dict[str, list[str]] = {}
    for brk, sym in smap.items():
        if sym in specs:
            by_sym.setdefault(sym, []).append(brk)
    ordered_syms = sorted(by_sym.keys(), key=lambda s: (_CATALOG_ORDER.get(s, 999), s))
    wanted: list[str] = []
    for sym in ordered_syms:
        brks = by_sym[sym]
        wanted.append(sym if sym in brks else brks[0])
    return smap, specs, wanted, symbols_rev(wanted)


def load_payload(path: Path | str) -> dict:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return validate_payload(raw)


def load_active(path: Path | str, *, base_symbol_map: dict[str, str] | None = None,
                base_symbols: dict | None = None) -> tuple[dict[str, str], dict[str, dict], list[str], str]:
    payload = load_payload(path)
    return derive_from_payload(payload, base_symbol_map=base_symbol_map, base_symbols=base_symbols)


def enabled_symbols(path: Path | str) -> list[str]:
    """讀取 live_collection.json 中所有已啟用的系統品種清單（目錄順序）。"""
    payload = load_payload(path)
    return [sym for sym in CATALOG_SYMBOLS if payload["symbols"][sym]["enabled"]]


def set_symbol(data_dir: Path | str, symbol: str, *, enabled: bool | None = None,
               broker_symbol: str | None = None, base_symbol_map: dict[str, str] | None = None,
               path: Path | str | None = None) -> dict:
    """在 FileLock 下原子更新單一品種的採集開關與／或券商品種名。"""
    if not isinstance(symbol, str) or symbol not in CATALOG_SPECS:
        raise ValueError(f"不支援的採集品種：{symbol!r}")
    if enabled is None and broker_symbol is None:
        raise ValueError("請指定 enabled 或 broker_symbol")
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("enabled 須為布林值")
    if broker_symbol is not None:
        broker_symbol = _check_broker_symbol(broker_symbol, "broker_symbol")

    target = Path(path) if path is not None else mac_collection_path(data_dir)
    with _acquire_lock(lock_path_for(target)):
        if target.is_file():
            payload = load_payload(target)
        else:
            payload = default_payload(base_symbol_map)
        row = dict(payload["symbols"].get(symbol) or {"enabled": False, "broker_symbol": symbol})
        if enabled is not None:
            row["enabled"] = enabled
        if broker_symbol is not None:
            row["broker_symbol"] = broker_symbol
            if "aliases" in row:
                aliases = [a for a in row["aliases"] if a != broker_symbol]
                if aliases:
                    row["aliases"] = aliases
                else:
                    row.pop("aliases", None)
        payload["symbols"][symbol] = row
        payload["updated_at"] = _iso_now()
        validated = validate_payload(payload)
        atomic_write_json(target, validated)

    active_map, _, wanted, rev = derive_from_payload(validated, base_symbol_map=base_symbol_map)
    return {
        "schema": SCHEMA,
        "updated_at": validated.get("updated_at"),
        "symbol": symbol,
        "enabled": validated["symbols"][symbol]["enabled"],
        "broker_symbol": validated["symbols"][symbol]["broker_symbol"],
        "wanted_symbols": wanted,
        "symbols_rev": rev,
        "active_symbol_map": active_map,
        "payload": validated,
    }


def snapshot(data_dir: Path | str, *, base_symbol_map: dict[str, str] | None = None,
             history_selection: dict | None = None, path: Path | str | None = None) -> dict:
    """回傳完整 11 品種狀態快照、歷史聯動開關、wanted_symbols 與 symbols_rev。"""
    target = Path(path) if path is not None else mac_collection_path(data_dir)
    exists = target.is_file()
    payload = load_payload(target) if exists else default_payload(base_symbol_map)
    active_map, _, wanted, rev = derive_from_payload(payload, base_symbol_map=base_symbol_map)
    hsel = history_selection or {}
    items = []
    for sym in CATALOG_SYMBOLS:
        row = payload["symbols"][sym]
        spec = CATALOG_SPECS[sym]
        hrow = hsel.get(sym)
        hist_enabled = bool(hrow.get("enabled")) if isinstance(hrow, dict) and "enabled" in hrow else None
        items.append({
            "symbol": sym,
            "enabled": bool(row["enabled"]),
            "broker_symbol": row["broker_symbol"],
            "digits": spec["digits"],
            "pip_size": spec["pip_size"],
            "quote_currency": spec["quote_currency"],
            "backtest_usd_ready": bool(spec["backtest_usd_ready"]),
            "oanda_instrument": spec["oanda_instrument"],
            "history_enabled": hist_enabled,
        })
    return {
        "schema": SCHEMA,
        "exists": exists,
        "updated_at": payload.get("updated_at"),
        "wanted_symbols": wanted,
        "symbols_rev": rev,
        "active_symbol_map": active_map,
        "symbols": items,
        "by_symbol": {it["symbol"]: it for it in items},
    }


class CollectionCache:
    """基於 (st_dev, st_ino, st_size, st_mtime_ns) 的零磁碟讀取熱快取。"""

    def __init__(self, path: Path | str, *, base_symbol_map: dict[str, str], base_symbols: dict):
        self.path = Path(path)
        self.base_symbol_map = dict(base_symbol_map)
        self.base_symbols = dict(base_symbols)
        self._sig: object = object()
        self._value: tuple[dict[str, str], dict[str, dict], list[str], str] | None = None
        self.reads: int = 0

    def get(self) -> tuple[dict[str, str], dict[str, dict], list[str], str]:
        sig = stat_sig(self.path)
        if sig == self._sig and self._value is not None:
            return self._value
        if sig is None:
            val = derive_from_base(self.base_symbol_map, self.base_symbols)
            self._sig = None
            self._value = val
            return val
        try:
            self.reads += 1
            val = load_active(self.path, base_symbol_map=self.base_symbol_map, base_symbols=self.base_symbols)
        except (OSError, ValueError):
            if self._value is not None:
                return self._value
            val = derive_from_base(self.base_symbol_map, self.base_symbols)
            self._value = val
            return val
        self._sig = sig
        self._value = val
        return val
