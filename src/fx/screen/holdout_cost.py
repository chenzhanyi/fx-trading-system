"""保留段成本模型 holdout_cost_real03_how_v1（方案：docs/保留段成本模型方案-2026-11-22.md）。

只用於兩輪制第二輪的保留段：OANDA M1 取中價，按該根開盤時刻的 UTC 星期×小時桶，
套 FXCM Real03 實測點差（凍結快照裡的逐桶中位數）重寫買賣價，然後照舊以
``CostModel("data")`` 交給引擎。``DEP_FILES``（engine/costs 等）一個位元組都不改。

- 開發段、驗證段、影子一律不經過這裡；區間起點早於保留段起點即拋錯（防誤用）。
- 快照凍結後不再更新，存於 ``data/state/holdout-cost/<profile sha256>/profile.json``；
  換樣本只能另開 v2（且須在任何保留段使用之前）。
- 缺桶一律拒絕：不插值、不借相鄰小時、不回退到 OANDA 點差。
- 只支持以美元報價的品種（方案未涵蓋其他報價貨幣；帳戶貨幣為美元）。

本模組本身不讀任何 OANDA 保留段價格；它只讀 Real03 實時分鐘的點差欄位。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Mapping

import numpy as np
import pandas as pd

from ..data.quality import open_mask

MODEL_ID = "holdout_cost_real03_how_v1"
# 舊結論（沒有 cost_model_id 欄位的第二輪審計事件／使用記錄）一律讀作這個口徑：OANDA 數據自帶點差。
LEGACY_MODEL_ID = "oanda_data_spread"
PROFILE_SCHEMA = 1
SOURCE = "fxcm-usdreal03"
SYMBOLS = ("EURUSD", "XAUUSD")
MIN_UNIQUE_MINUTES = 60
MIN_DISTINCT_WEEKS = 3
STATISTIC = "median_spread_avg_points"
FIELDS = ("open", "high", "low", "close")
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# 必需桶＝交易時段在一整年裡（同時涵蓋紐約夏令與冬令）開市過的所有 UTC 星期×小時；純日曆計算。
_REFERENCE_YEAR = ("2025-01-01T00:00:00Z", "2026-01-01T00:00:00Z")
_CODE_PATH = Path(__file__).resolve()


class HoldoutCostError(RuntimeError):
    """保留段成本模型拒絕：缺快照、缺桶、非美元報價、誤用於非保留段等。"""


# ── 基本工具 ────────────────────────────────────────────
def _utc(value) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def bucket_key(day: int, hour: int) -> str:
    return f"{WEEKDAY_NAMES[int(day)]}/{int(hour):02d}"


def _bucket_index(times: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    idx = pd.DatetimeIndex(times)
    return (np.asarray(idx.day_of_week, dtype=np.int64) * 24 + np.asarray(idx.hour, dtype=np.int64))


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def legacy_or_model_id(record: Mapping | None) -> str:
    """第二輪審計事件／記錄的成本口徑：新事件帶 cost_model_id；沒有的是舊口徑（OANDA 數據自帶點差）。"""
    value = (record or {}).get("cost_model_id") if isinstance(record, Mapping) else None
    return value if isinstance(value, str) and value else LEGACY_MODEL_ID


def check_quote_currency(symbol: str, spec: Mapping) -> None:
    """方案沒有涵蓋非美元報價品種：明確拒絕，不做任何換算。"""
    quote = (spec or {}).get("quote_currency")
    if quote != "USD":
        raise HoldoutCostError(
            f"{symbol} 以 {quote!r} 報價；保留段成本模型 {MODEL_ID} 只支持以美元報價的品種"
            "（方案未定義其他報價貨幣的點差換算），拒絕使用")


def required_buckets(session: Mapping) -> list[tuple[int, int]]:
    """依交易時段算出所有開市的 UTC 星期×小時桶（含週開收市所在的不完整小時；夏令與冬令取聯集）。"""
    brk = session.get("daily_break")
    return list(_required_buckets(session["week_open"], session["week_close"], tuple(brk) if brk else None))


@lru_cache(maxsize=16)
def _required_buckets(week_open: str, week_close: str, daily_break) -> tuple[tuple[int, int], ...]:
    session = {"week_open": week_open, "week_close": week_close,
               "daily_break": list(daily_break) if daily_break else None}
    grid = pd.date_range(_REFERENCE_YEAR[0], _REFERENCE_YEAR[1], freq="min", inclusive="left")
    opened = grid[open_mask(grid, session)]
    keys = np.unique(_bucket_index(opened))
    return tuple((int(k // 24), int(k % 24)) for k in keys)


def model_config(symbol_specs: Mapping[str, Mapping]) -> dict:
    """事前定死的模型參數＋兩個品種的時段與單位（來自 config/symbols.yaml）。"""
    symbols = {}
    for symbol in SYMBOLS:
        if symbol not in symbol_specs:
            raise HoldoutCostError(f"config/symbols.yaml 缺品種 {symbol}")
        spec = symbol_specs[symbol]
        check_quote_currency(symbol, spec)
        symbols[symbol] = {"pip_size": float(spec["pip_size"]), "quote_currency": spec["quote_currency"],
                           "session": {k: spec["session"].get(k) for k in ("week_open", "week_close", "daily_break")}}
    return {"model_id": MODEL_ID, "schema": PROFILE_SCHEMA, "source": SOURCE, "symbols": symbols,
            "bucket": "utc_weekday_hour", "statistic": STATISTIC,
            "minimum_unique_minutes": MIN_UNIQUE_MINUTES, "minimum_distinct_weeks": MIN_DISTINCT_WEEKS,
            "sample_filter": {"backfill": False, "ask_rule": "live_avg", "spread_n": ">=1",
                              "session": "quality.open_mask"},
            "cutoff": "first_top_of_hour_all_required_buckets_qualified"}


def config_sha256(config: Mapping) -> str:
    return hashlib.sha256(_canonical(config)).hexdigest()


def code_sha256() -> str:
    return hashlib.sha256(_CODE_PATH.read_bytes()).hexdigest()


# ── 樣本 ────────────────────────────────────────────────
_SAMPLE_COLUMNS = ("time", "backfill", "spread_avg", "spread_n", "ask_rule", "point", "digits")


def qualifying_minutes(frame: pd.DataFrame, session: Mapping, *, cutoff=None) -> tuple[pd.DataFrame, dict]:
    """Real03 合格分鐘（不重複；只取實時根）。返回 (樣本, 排除計數)。

    只讀點差相關欄位；同一分鐘多行時實時根優先、同類取最晚收到的（與 LiveStore 一致）。"""
    missing = set(_SAMPLE_COLUMNS) - set(frame.columns)
    if missing:
        raise HoldoutCostError(f"Real03 樣本缺欄位：{', '.join(sorted(missing))}")
    cols = list(_SAMPLE_COLUMNS) + (["recv_time"] if "recv_time" in frame.columns else [])
    d = frame.loc[:, cols].copy()
    d["time"] = pd.to_datetime(d["time"], utc=True, errors="coerce")
    d = d[d["time"].notna() & d["time"].eq(d["time"].dt.floor("min"))]
    if cutoff is not None:
        d = d[d["time"] < _utc(cutoff)]
    d["recv_time"] = (pd.to_datetime(d["recv_time"], utc=True, errors="coerce")
                      if "recv_time" in d else d["time"])
    d["_live"] = (~d["backfill"].astype("boolean").fillna(True).astype(bool)).astype(int)
    rows_before = len(d)
    d = (d.sort_values(["time", "_live", "recv_time"], kind="mergesort")
         .drop_duplicates("time", keep="last"))
    counts = {"duplicate_rows_dropped": int(rows_before - len(d)), "unique_minutes": int(len(d)),
              "backfill_excluded": int((d["_live"] == 0).sum())}
    d = d[d["_live"] == 1]
    in_session = open_mask(pd.DatetimeIndex(d["time"]), dict(session)) if len(d) else np.zeros(0, bool)
    counts["out_of_session_excluded"] = int((~in_session).sum())
    d = d[in_session]
    spread_n = pd.to_numeric(d["spread_n"], errors="coerce")
    spread = pd.to_numeric(d["spread_avg"], errors="coerce")
    point = pd.to_numeric(d["point"], errors="coerce")
    digits = pd.to_numeric(d["digits"], errors="coerce")
    rule_ok = d["ask_rule"].astype(str).eq("live_avg")
    n_ok = spread_n.notna() & (spread_n >= 1)
    spread_ok = spread.notna() & np.isfinite(spread.astype(float)) & (spread >= 0)
    unit_ok = (point.notna() & digits.notna() & (point > 0)
               & np.isclose(point.astype(float), np.power(10.0, -digits.astype(float)), rtol=0, atol=1e-12))
    counts.update({"ask_rule_not_live_avg_excluded": int((~rule_ok).sum()),
                   "spread_n_zero_excluded": int((rule_ok & ~n_ok).sum()),
                   "invalid_spread_or_unit_excluded": int((rule_ok & n_ok & ~(spread_ok & unit_ok)).sum())})
    keep = rule_ok & n_ok & spread_ok & unit_ok
    out = pd.DataFrame({"time": d.loc[keep, "time"], "spread_avg": spread[keep].astype(float),
                        "point": point[keep].astype(float), "digits": digits[keep].astype(int)})
    out = out.sort_values("time", kind="mergesort").reset_index(drop=True)
    iso = out["time"].dt.isocalendar()
    out["week"] = (iso["year"].astype(int) * 100 + iso["week"].astype(int)).astype(int)
    out["bucket"] = _bucket_index(out["time"])
    counts["accepted"] = int(len(out))
    return out, counts


def _bucket_qualified_at(rows: pd.DataFrame) -> pd.Timestamp | None:
    """該桶最早滿足「≥60 個分鐘且 ≥3 個不同週」的那一分鐘；未滿足 ⟹ None。"""
    if len(rows) < MIN_UNIQUE_MINUTES:
        return None
    t_count = rows["time"].iloc[MIN_UNIQUE_MINUTES - 1]
    firsts = rows.drop_duplicates("week")["time"]
    if len(firsts) < MIN_DISTINCT_WEEKS:
        return None
    return max(t_count, firsts.iloc[MIN_DISTINCT_WEEKS - 1])


def readiness(frames: Mapping[str, pd.DataFrame], symbol_specs: Mapping[str, Mapping], *,
              cutoff=None) -> dict:
    """純計算、不寫檔：兩個品種所有必需桶是否合格；全部合格時給出凍結截止時刻。"""
    config = model_config(symbol_specs)
    out = {"model_id": MODEL_ID, "source": SOURCE, "symbols": {}}
    latest = None
    ready = True
    for symbol in SYMBOLS:
        session = config["symbols"][symbol]["session"]
        if symbol not in frames:
            out["symbols"][symbol] = {"ready": False, "error": "沒有 Real03 樣本"}
            ready = False
            continue
        samples, counts = qualifying_minutes(frames[symbol], session, cutoff=cutoff)
        missing, buckets = [], {}
        for day, hour in required_buckets(session):
            rows = samples[samples["bucket"] == day * 24 + hour]
            at = _bucket_qualified_at(rows)
            key = bucket_key(day, hour)
            buckets[key] = {"minutes": int(len(rows)), "weeks": int(rows["week"].nunique()),
                            "qualified_at_utc": at.isoformat() if at is not None else None}
            if at is None:
                missing.append(key)
            else:
                latest = at if latest is None or at > latest else latest
        out["symbols"][symbol] = {"ready": not missing, "missing_buckets": missing,
                                  "required_bucket_count": len(buckets), "buckets": buckets,
                                  "excluded": counts}
        ready = ready and not missing
    out["ready"] = ready
    out["cutoff_utc"] = ((latest.floor("h") + pd.Timedelta(hours=1)).isoformat()
                         if ready and latest is not None else None)
    return out


def build_profile(frames: Mapping[str, pd.DataFrame], symbol_specs: Mapping[str, Mapping], *,
                  cutoff) -> dict:
    """在固定截止時刻上計算快照（不含任何牆鐘時間 ⟹ 同一截止時刻重算 SHA 相同）。"""
    cutoff = _utc(cutoff)
    if cutoff != cutoff.floor("h"):
        raise HoldoutCostError("截止時刻必須是整點")
    config = model_config(symbol_specs)
    symbols = {}
    for symbol in SYMBOLS:
        sym_cfg = config["symbols"][symbol]
        if symbol not in frames:
            raise HoldoutCostError(f"{symbol} 沒有 Real03 樣本")
        samples, counts = qualifying_minutes(frames[symbol], sym_cfg["session"], cutoff=cutoff)
        if samples["point"].nunique() > 1 or samples["digits"].nunique() > 1:
            raise HoldoutCostError(f"{symbol} 的 Real03 樣本 point/digits 不一致，拒絕凍結")
        if samples.empty:
            raise HoldoutCostError(f"{symbol} 在截止時刻前沒有合格分鐘")
        point, digits = float(samples["point"].iloc[0]), int(samples["digits"].iloc[0])
        buckets, missing = {}, []
        for day, hour in required_buckets(sym_cfg["session"]):
            rows = samples[samples["bucket"] == day * 24 + hour]
            key = bucket_key(day, hour)
            if _bucket_qualified_at(rows) is None:
                missing.append(key)
                continue
            median_points = float(np.median(rows["spread_avg"].to_numpy(dtype=float)))
            spread_price = median_points * point
            buckets[key] = {"weekday": day, "hour_utc": hour, "minutes": int(len(rows)),
                            "weeks": int(rows["week"].nunique()),
                            "spread_avg_points_median": median_points,
                            "spread_price": spread_price,
                            "spread_pips": spread_price / sym_cfg["pip_size"],
                            "sample_first_utc": rows["time"].iloc[0].isoformat(),
                            "sample_last_utc": rows["time"].iloc[-1].isoformat()}
        if missing:
            raise HoldoutCostError(f"{symbol} 截止 {cutoff.isoformat()} 前仍有不合格的必需桶：{', '.join(missing)}")
        symbols[symbol] = {"point": point, "digits": digits, "pip_size": sym_cfg["pip_size"],
                           "sample_start_utc": samples["time"].iloc[0].isoformat(),
                           "sample_end_utc": samples["time"].iloc[-1].isoformat(),
                           "excluded": counts, "buckets": buckets}
    return {"model_id": MODEL_ID, "schema": PROFILE_SCHEMA, "source": SOURCE,
            "cutoff_utc": cutoff.isoformat(), "config": config, "config_sha256": config_sha256(config),
            "code_sha256": code_sha256(), "symbols": symbols}


def profile_bytes(profile: Mapping) -> bytes:
    return json.dumps(profile, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")


def profile_sha256(profile: Mapping) -> str:
    return hashlib.sha256(profile_bytes(profile)).hexdigest()


# ── 凍結與讀取 ──────────────────────────────────────────
def default_store() -> Path:
    from ..data import config as data_config
    return data_config.data_dir() / "state" / "holdout-cost"


def freeze(profile: Mapping, store: Path) -> tuple[str, Path]:
    """以 profile 內容 SHA 為目錄名一次寫入（不覆蓋）；同一模型已有不同快照 ⟹ 拒絕。"""
    validate_profile(profile)
    sha = profile_sha256(profile)
    store = Path(store)
    existing = [p for p in _profile_paths(store) if p.parent.name != sha]
    if existing:
        raise HoldoutCostError(f"{MODEL_ID} 已有另一份凍結快照（{existing[0].parent.name}）；"
                               "凍結後不再更新，換樣本須另開新版本")
    target = store / sha / "profile.json"
    if target.exists():
        load_profile(target)
        return sha, target
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = profile_bytes(profile)
    fd, tmp = tempfile.mkstemp(prefix=".profile.json.tmp-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp, target, follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        Path(tmp).unlink(missing_ok=True)
    load_profile(target)
    return sha, target


def _profile_paths(store: Path) -> list[Path]:
    store = Path(store)
    if not store.is_dir():
        return []
    return sorted(p for p in store.glob("*/profile.json") if len(p.parent.name) == 64)


def validate_profile(profile: Mapping) -> dict:
    if not isinstance(profile, Mapping) or profile.get("model_id") != MODEL_ID or profile.get("schema") != PROFILE_SCHEMA:
        raise HoldoutCostError(f"保留段成本快照不是 {MODEL_ID}")
    cutoff = _utc(profile.get("cutoff_utc"))
    if cutoff != cutoff.floor("h"):
        raise HoldoutCostError("保留段成本快照的截止時刻不是整點")
    config = profile.get("config")
    if not isinstance(config, Mapping) or config_sha256(config) != profile.get("config_sha256"):
        raise HoldoutCostError("保留段成本快照的配置 SHA 不符")
    symbols = profile.get("symbols")
    if not isinstance(symbols, Mapping) or set(symbols) != set(SYMBOLS):
        raise HoldoutCostError("保留段成本快照的品種範圍不符")
    for symbol, body in symbols.items():
        session = config["symbols"][symbol]["session"]
        buckets = body.get("buckets") or {}
        need = {bucket_key(d, h) for d, h in required_buckets(session)}
        if need - set(buckets):
            raise HoldoutCostError(f"{symbol} 快照缺必需桶：{', '.join(sorted(need - set(buckets)))}")
        for key, bucket in buckets.items():
            value = bucket.get("spread_price")
            if (int(bucket.get("minutes", 0)) < MIN_UNIQUE_MINUTES or int(bucket.get("weeks", 0)) < MIN_DISTINCT_WEEKS
                    or isinstance(value, bool) or not isinstance(value, (int, float))
                    or not np.isfinite(value) or value < 0
                    or not np.isclose(value, float(bucket["spread_avg_points_median"]) * float(body["point"]),
                                      rtol=0, atol=1e-12)):
                raise HoldoutCostError(f"{symbol} 快照桶 {key} 無效")
    return dict(profile)


def load_profile(path: Path) -> dict:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise HoldoutCostError("保留段成本快照必須是普通檔案")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != path.parent.name:
        raise HoldoutCostError("保留段成本快照內容與目錄 SHA 不符")
    profile = json.loads(payload.decode("utf-8"))
    validate_profile(profile)
    if profile_bytes(profile) != payload:
        raise HoldoutCostError("保留段成本快照不是規範序列化")
    return profile


def active_profile(store: Path | None = None) -> tuple[str, dict]:
    """唯一一份 v1 凍結快照；沒有 ⟹ 拒絕（失敗即封閉）。"""
    paths = _profile_paths(default_store() if store is None else store)
    if not paths:
        raise HoldoutCostError(f"保留段成本快照 {MODEL_ID} 尚未凍結（Real03 樣本未達每桶 "
                               f"{MIN_UNIQUE_MINUTES} 分鐘、{MIN_DISTINCT_WEEKS} 週）；拒絕保留段預約")
    if len(paths) > 1:
        raise HoldoutCostError(f"{MODEL_ID} 有多份凍結快照，拒絕使用")
    return paths[0].parent.name, load_profile(paths[0])


def check_symbol(profile: Mapping, symbol: str, spec: Mapping) -> None:
    """預約前：品種須在快照內、以美元報價，且現行交易時段的必需桶全在快照裡。"""
    check_quote_currency(symbol, spec)
    body = (profile.get("symbols") or {}).get(symbol)
    if not isinstance(body, Mapping):
        raise HoldoutCostError(f"保留段成本快照沒有品種 {symbol}")
    need = {bucket_key(d, h) for d, h in required_buckets(spec["session"])}
    missing = sorted(need - set(body.get("buckets") or {}))
    if missing:
        raise HoldoutCostError(f"{symbol} 現行交易時段有快照沒有的桶：{', '.join(missing)}；拒絕保留段預約")


# ── 價格改寫 ────────────────────────────────────────────
def apply(m1: pd.DataFrame, symbol: str, profile: Mapping, *, start, segments: Mapping,
          spec: Mapping) -> pd.DataFrame:
    """保留段（holdout 起點之後）每根 M1：中價不變、買賣價差＝所屬 UTC 星期×小時桶的點差。

    區間起點早於保留段起點（開發段／驗證段運行）⟹ 拋錯。保留段起點之前的暖機根不改。
    任何一根落在快照沒有的桶 ⟹ 整次拒絕，不略過。"""
    from ..backtest.segments import segment_range
    check_quote_currency(symbol, spec)
    h0 = segment_range(dict(segments), "holdout")[0]
    if start is None or _utc(start) < h0:
        raise HoldoutCostError(f"保留段成本模型只用於保留段（{h0.isoformat()} 起）；"
                               f"區間起點 {start} 屬開發段／驗證段，拒絕使用")
    body = (profile.get("symbols") or {}).get(symbol)
    if not isinstance(body, Mapping):
        raise HoldoutCostError(f"保留段成本快照沒有品種 {symbol}")
    table = np.full(7 * 24, np.nan)
    for bucket in (body.get("buckets") or {}).values():
        table[int(bucket["weekday"]) * 24 + int(bucket["hour_utc"])] = float(bucket["spread_price"])
    need = {"time", *(f"{side}_{f}" for side in ("bid", "ask") for f in FIELDS)}
    if need - set(m1.columns):
        raise HoldoutCostError(f"M1 缺欄位：{', '.join(sorted(need - set(m1.columns)))}")
    out = m1.copy()
    times = pd.to_datetime(out["time"], utc=True)
    target = (times >= h0).to_numpy()
    if not target.any():
        return out
    idx = _bucket_index(times[target])
    half = table[idx] / 2
    if np.isnan(half).any():
        bad = sorted({bucket_key(k // 24, k % 24) for k in idx[np.isnan(half)]})
        raise HoldoutCostError(f"{symbol} 保留段 M1 落在快照沒有的桶：{', '.join(bad)}；整次拒絕")
    for f in FIELDS:
        bid, ask = out[f"bid_{f}"].to_numpy(dtype=float), out[f"ask_{f}"].to_numpy(dtype=float)
        mid = (bid[target] + ask[target]) / 2
        bid = bid.copy()
        ask = ask.copy()
        bid[target] = mid - half
        ask[target] = mid + half
        out[f"bid_{f}"] = bid
        out[f"ask_{f}"] = ask
    return out


# ── 讀真 Real03（只供命令行；測試不用） ─────────────────
def read_real03_frames(live_dir: Path, *, end=None) -> dict[str, pd.DataFrame]:
    from ..bridge.livestore import LiveStore
    store = LiveStore(Path(live_dir))
    frames = {}
    for symbol in SYMBOLS:
        frame = store.read(SOURCE, symbol, end=end)
        keep = [c for c in (*_SAMPLE_COLUMNS, "recv_time") if c in frame.columns]
        frames[symbol] = frame.loc[:, keep].copy()
    return frames
