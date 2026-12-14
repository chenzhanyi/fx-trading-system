"""保留段成本模型 holdout_cost_real03_how_v1（方案：docs/保留段成本模型方案-2026-11-22.md）。

只用於兩輪制第二輪的保留段：OANDA M1 取中價，按該根開盤時刻的 UTC 星期×小時桶，
套 FXCM Real03 實測點差（凍結快照裡的逐桶中位數）重寫買賣價，然後照舊以
``CostModel("data")`` 交給引擎。``DEP_FILES``（engine/costs 等）一個位元組都不改。

- 開發段、驗證段、影子一律不經過這裡；區間起點早於保留段起點即拋錯（防誤用）。
- 快照凍結後不再更新，存於 ``data/state/holdout-cost/<profile sha256>/profile.json``；
  換樣本只能另開 v2（且須在任何保留段使用之前）。
- 缺桶回退（2026-12-14 主代理按授權裁定，沿用用戶 11-22 裁定的影子斷檔點差規則 v2 梯子）：
  每桶依序 real03（Real03 實時根中位數，≥60 分鐘、≥3 週）→ demo02_relaxed（Demo02 實時根中位數
  × 放寬係數，門檻相同）→ screen_worst（篩選統一較差點差）。Real03 有值但未達門檻 ⟹ 取
  max(該值, 下一級)。仍不插值、不借相鄰小時、不回退到 OANDA 點差；快照沒有的桶 ⟹ 整次拒絕。
- 只支持以美元報價的品種（方案未涵蓋其他報價貨幣；帳戶貨幣為美元）。

本模組本身不讀任何 OANDA 保留段價格；它只讀 Real03／Demo02 實時分鐘的點差欄位。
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
PROFILE_SCHEMA = 2
SOURCE = "fxcm-usdreal03"
TIERS = ("real03", "demo02_relaxed", "screen_worst")
# 凍結條件：兩個品種每個必需桶都有某一級值；截止時刻＝執行凍結時「現在 − 15 分鐘」所在整點（留給遲到的實時根）。
FREEZE_CONDITION = "every_required_bucket_has_a_tier_value"
CUTOFF_RULE = "floor_hour(freeze_time - 15min)"
CUTOFF_LAG = pd.Timedelta(minutes=15)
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


def load_ladder() -> dict:
    """缺桶回退梯子沿用 config/real03_gap_spread_v2.yaml（用戶 11-22 裁定）：Demo02 來源、放寬係數規則、
    篩選統一較差點差；並核對較差點差與 settings.yaml screen.fixed_spread_pips 一致。"""
    from ..bridge.hourly_spread import PROFILE_CONFIG, load_profile_config
    from ..data import config as data_config
    try:
        cfg, sha = load_profile_config(PROFILE_CONFIG)
    except (OSError, ValueError) as exc:
        raise HoldoutCostError(f"影子斷檔點差規則 v2 配置無法讀取：{exc}") from exc
    if cfg.get("schema_version") != 2:
        raise HoldoutCostError("影子斷檔點差規則配置不是 schema 2")
    pips = {s: float(cfg["fixed_worse"]["pips"][s]) for s in SYMBOLS}
    screen = ((data_config.settings().get("screen") or {}).get("fixed_spread_pips") or {})
    if any(float(screen.get(s, float("nan"))) != pips[s] for s in SYMBOLS):
        raise HoldoutCostError("篩選統一較差點差與影子斷檔規則 v2 的 fixed_worse 不一致")
    factor = cfg["demo02"]["demo_to_real_factor"]
    return {"gap_spread_v2_config_sha256": sha, "demo_source": cfg["demo02"]["source"],
            "factor_rule": factor["rule"], "minimum_factor": float(factor["minimum_factor"]),
            "factor_calibration": "buckets_where_real03_and_demo02_both_meet_minutes_and_weeks",
            "demo_window": "all_live_minutes_before_cutoff",
            "screen_worst_pips": pips, "order": list(TIERS),
            "real03_partial_floor": "max(real03_partial_median, next_tier_value)"}


def model_config(symbol_specs: Mapping[str, Mapping], ladder: Mapping | None = None) -> dict:
    """事前定死的模型參數＋兩個品種的時段與單位（來自 config/symbols.yaml）＋缺桶回退梯子。"""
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
            "fallback": dict(load_ladder() if ladder is None else ladder),
            "freeze_condition": FREEZE_CONDITION, "cutoff": CUTOFF_RULE}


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
        raise HoldoutCostError(f"點差樣本缺欄位：{', '.join(sorted(missing))}")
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


def proposed_cutoff(now=None) -> pd.Timestamp:
    now = pd.Timestamp.now(tz="UTC") if now is None else _utc(now)
    return (now - CUTOFF_LAG).floor("h")


def _median(rows: pd.DataFrame) -> float:
    return float(np.median(rows["spread_avg"].to_numpy(dtype=float)))


def _symbol_estimates(real: pd.DataFrame, demo: pd.DataFrame | None, session: Mapping, *,
                      point: float, digits: int, pip_size: float, worst_pips: float,
                      minimum_factor: float) -> dict:
    """一個品種：每個必需桶的三級取值（純計算）。"""
    keys = required_buckets(session)
    real_by = {bucket_key(d, h): real[real["bucket"] == d * 24 + h] for d, h in keys}
    demo_by = {}
    if demo is not None:
        for d, h in keys:
            rows = demo[demo["bucket"] == d * 24 + h]
            same_unit = (np.isclose(rows["point"].to_numpy(dtype=float), point, rtol=0, atol=1e-12).all()
                         and (rows["digits"].astype(int) == int(digits)).all())
            demo_by[bucket_key(d, h)] = rows if same_unit else rows.iloc[0:0]
    real_ok = {k for k, rows in real_by.items() if _bucket_qualified_at(rows) is not None}
    demo_ok = {k for k, rows in demo_by.items() if _bucket_qualified_at(rows) is not None}
    calibration = {}
    for key in sorted(real_ok & demo_ok):
        dm = _median(demo_by[key])
        if dm > 0:
            calibration[key] = {"real03_median": _median(real_by[key]), "demo02_median": dm,
                                "ratio": _median(real_by[key]) / dm}
    if calibration:
        raw = float(np.median([c["ratio"] for c in calibration.values()]))
        factor = max(minimum_factor, raw)
        factor_info = {"status": "applied", "value": factor, "raw_median_ratio": raw,
                       "calibration_bucket_count": len(calibration), "calibration": calibration}
    else:
        factor = None
        factor_info = {"status": "no_calibration_buckets" if demo is not None else "demo02_unavailable",
                       "value": None, "raw_median_ratio": None, "calibration_bucket_count": 0, "calibration": {}}
    worst_points = worst_pips * pip_size / point
    buckets = {}
    for d, h in keys:
        key = bucket_key(d, h)
        rows = real_by[key]
        drows = demo_by.get(key, real.iloc[0:0])
        entry = {"weekday": d, "hour_utc": h,
                 "real03_minutes": int(len(rows)), "real03_weeks": int(rows["week"].nunique()),
                 "demo02_minutes": int(len(drows)), "demo02_weeks": int(drows["week"].nunique())}
        if key in real_ok:
            value, source = _median(rows), "real03"
        else:
            if factor is not None and key in demo_ok:
                entry["demo02_median_points"] = _median(drows)
                entry["demo_to_real_factor"] = factor
                value, source = entry["demo02_median_points"] * factor, "demo02_relaxed"
            else:
                entry["screen_worst_pips"] = worst_pips
                value, source = worst_points, "screen_worst"
            if len(rows):
                # Real03 有值但未達門檻：不許低於它。
                entry["real03_partial_median_points"] = _median(rows)
                entry["real03_floor_applied"] = bool(entry["real03_partial_median_points"] > value)
                value = max(value, entry["real03_partial_median_points"])
        spread_price = value * point
        entry.update({"source": source, "spread_avg_points_median": float(value),
                      "spread_price": float(spread_price), "spread_pips": float(spread_price / pip_size)})
        if len(rows):
            entry["sample_first_utc"] = rows["time"].iloc[0].isoformat()
            entry["sample_last_utc"] = rows["time"].iloc[-1].isoformat()
        buckets[key] = entry
    counts = {t: sum(b["source"] == t for b in buckets.values()) for t in TIERS}
    return {"buckets": buckets, "tier_counts": counts, "demo_to_real_factor": factor_info,
            "real03_floor_applied_count": sum(bool(b.get("real03_floor_applied")) for b in buckets.values())}


def _unit(samples: pd.DataFrame, symbol: str) -> tuple[float, int]:
    units = sorted({(float(p), int(d)) for p, d in zip(samples["point"], samples["digits"])})
    if len(units) != 1:
        raise HoldoutCostError(f"{symbol} 的 Real03 報價單位無法確定：{units}")
    return units[0]


def _compute(frames, symbol_specs, demo_frames, cutoff, ladder):
    config = model_config(symbol_specs, ladder)
    fb = config["fallback"]
    out = {}
    for symbol in SYMBOLS:
        sym_cfg = config["symbols"][symbol]
        if symbol not in frames:
            raise HoldoutCostError(f"{symbol} 沒有 Real03 樣本")
        real, real_counts = qualifying_minutes(frames[symbol], sym_cfg["session"], cutoff=cutoff)
        if real.empty:
            raise HoldoutCostError(f"{symbol} 在截止時刻前沒有合格的 Real03 實時分鐘，無法確定報價單位")
        point, digits = _unit(real, symbol)
        demo, demo_counts = None, None
        if demo_frames is not None and symbol in demo_frames:
            demo, demo_counts = qualifying_minutes(demo_frames[symbol], sym_cfg["session"], cutoff=cutoff)
        est = _symbol_estimates(real, demo, sym_cfg["session"], point=point, digits=digits,
                                pip_size=sym_cfg["pip_size"], worst_pips=fb["screen_worst_pips"][symbol],
                                minimum_factor=fb["minimum_factor"])
        out[symbol] = {"point": point, "digits": digits, "pip_size": sym_cfg["pip_size"],
                       "sample_start_utc": real["time"].iloc[0].isoformat(),
                       "sample_end_utc": real["time"].iloc[-1].isoformat(),
                       "excluded": real_counts, "demo02_excluded": demo_counts, **est}
    return config, out


def readiness(frames: Mapping[str, pd.DataFrame], symbol_specs: Mapping[str, Mapping], *,
              demo_frames: Mapping[str, pd.DataFrame] | None = None, cutoff=None,
              ladder: Mapping | None = None) -> dict:
    """純計算、不寫檔：各品種三級桶數，以及在這個截止時刻能不能凍結。"""
    cutoff = proposed_cutoff() if cutoff is None else _utc(cutoff)
    report = {"model_id": MODEL_ID, "source": SOURCE, "cutoff_utc": cutoff.isoformat(),
              "freeze_condition": FREEZE_CONDITION, "symbols": {}}
    try:
        _, symbols = _compute(frames, symbol_specs, demo_frames, cutoff, ladder)
    except HoldoutCostError as exc:
        report.update(ready=False, error=str(exc))
        return report
    for symbol, body in symbols.items():
        report["symbols"][symbol] = {
            "required_bucket_count": len(body["buckets"]), "tier_counts": body["tier_counts"],
            "real03_floor_applied_count": body["real03_floor_applied_count"],
            "demo_to_real_factor": body["demo_to_real_factor"]["value"],
            "calibration_bucket_count": body["demo_to_real_factor"]["calibration_bucket_count"],
            "non_real03_buckets": {k: b["source"] for k, b in body["buckets"].items() if b["source"] != "real03"},
            "excluded": body["excluded"], "demo02_excluded": body["demo02_excluded"]}
    report["ready"] = True
    return report


def build_profile(frames: Mapping[str, pd.DataFrame], symbol_specs: Mapping[str, Mapping], *,
                  cutoff, demo_frames: Mapping[str, pd.DataFrame] | None = None,
                  ladder: Mapping | None = None) -> dict:
    """在固定截止時刻上計算快照（不含任何牆鐘時間 ⟹ 同一截止時刻重算 SHA 相同）。"""
    cutoff = _utc(cutoff)
    if cutoff != cutoff.floor("h"):
        raise HoldoutCostError("截止時刻必須是整點")
    config, symbols = _compute(frames, symbol_specs, demo_frames, cutoff, ladder)
    return {"model_id": MODEL_ID, "schema": PROFILE_SCHEMA, "source": SOURCE,
            "cutoff_utc": cutoff.isoformat(), "freeze_condition": FREEZE_CONDITION,
            "tier_counts": {s: b["tier_counts"] for s, b in symbols.items()},
            "config": config, "config_sha256": config_sha256(config),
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
        fb = config.get("fallback") or {}
        worst = float(fb["screen_worst_pips"][symbol]) * float(body["pip_size"]) / float(body["point"])
        for key, bucket in buckets.items():
            value = bucket.get("spread_price")
            points = bucket.get("spread_avg_points_median")
            source = bucket.get("source")
            ok = (source in TIERS and not isinstance(value, bool) and isinstance(value, (int, float))
                  and isinstance(points, (int, float)) and np.isfinite(value) and value >= 0
                  and np.isclose(value, float(points) * float(body["point"]), rtol=0, atol=1e-12))
            if ok and source == "real03":
                ok = int(bucket.get("real03_minutes", 0)) >= MIN_UNIQUE_MINUTES and int(bucket.get("real03_weeks", 0)) >= MIN_DISTINCT_WEEKS
            elif ok:
                floor = float(bucket.get("real03_partial_median_points", 0.0))
                if source == "demo02_relaxed":
                    nxt = float(bucket["demo02_median_points"]) * float(bucket["demo_to_real_factor"])
                    ok = (int(bucket.get("demo02_minutes", 0)) >= MIN_UNIQUE_MINUTES
                          and int(bucket.get("demo02_weeks", 0)) >= MIN_DISTINCT_WEEKS
                          and float(bucket["demo_to_real_factor"]) >= float(fb.get("minimum_factor", 1.0)))
                else:
                    nxt = worst
                ok = ok and np.isclose(float(points), max(nxt, floor), rtol=1e-12, atol=1e-9)
            if not ok:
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
        raise HoldoutCostError(f"保留段成本快照 {MODEL_ID} 尚未凍結（須先執行 fx holdout-cost freeze）；"
                               "拒絕保留段預約")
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


# ── 讀真 Real03／Demo02（只供命令行；測試不用） ─────────
def read_frames(live_dir: Path, *, end=None) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame] | None]:
    """只取點差相關欄位。Demo02 讀不到 ⟹ None（該級整個跳過，與斷檔規則 v2 相同）。"""
    from ..bridge.livestore import LiveStore
    store = LiveStore(Path(live_dir))
    keep_cols = (*_SAMPLE_COLUMNS, "recv_time")

    def read(source):
        out = {}
        for symbol in SYMBOLS:
            frame = store.read(source, symbol, end=end)
            out[symbol] = frame.loc[:, [c for c in keep_cols if c in frame.columns]].copy()
        return out
    real = read(SOURCE)
    try:
        demo = read(load_ladder()["demo_source"])
    except (OSError, ValueError):
        demo = None
    return real, demo
